"""工作流自然语言编排：节点 Spec 校验、解析与落库。

职责边界：
- AI 工具只把用户/模型给出的节点清单整理成 Spec，本模块负责可执行性校验；
- 节点引用统一用「名称」表达（数据源名、同步任务名、上游节点名），
  落库前解析为 id，运行时（task_runner）只认 id；
- SQL 节点只做白名单与语法校验，不执行 EXPLAIN：多节点工作流的上游表
  在创建时可能尚不存在，EXPLAIN 会误报；
- create 先落禁用草稿，用户确认后才启用；update 的完整目标 Spec 存在
  对话消息 meta.pending，确认时才真正替换节点（HITL）。
"""
from __future__ import annotations

import math
from typing import Optional

from sqlalchemy.orm import Session

from ..deps import can_manage
from ..models import (DataSource, LineageEdge, NodeRun, SyncJob, TaskInstance,
                      Workflow, WorkflowNode)
from . import sched_service, sqlguard

NODE_TYPES = ("sql", "datax", "python")
MAX_NODES = 50
MAX_SQL_CHARS = 200_000
MAX_TOTAL_SQL_CHARS = 800_000


def _issue(level: str, message: str, node: str = "") -> dict:
    out = {"level": level, "message": message}
    if node:
        out["node"] = node
    return out


def _clamp_position(raw) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    x, y = raw.get("x"), raw.get("y")
    if isinstance(x, bool) or isinstance(y, bool):
        return None
    if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
        return None
    try:
        fx, fy = float(x), float(y)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(fx) and math.isfinite(fy)):
        return None
    clamp = lambda v: max(-1_000_000, min(1_000_000, int(round(v))))
    return {"x": clamp(fx), "y": clamp(fy)}


def find_datasource(db: Session, value) -> Optional[DataSource]:
    if value is None or isinstance(value, bool) or value == "":
        return None
    if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
        ds = db.get(DataSource, int(value))
        if ds:
            return ds
    if isinstance(value, str):
        return db.query(DataSource).filter(DataSource.name == value).first()
    return None


def find_sync_job(db: Session, value) -> Optional[SyncJob]:
    if value is None or isinstance(value, bool) or value == "":
        return None
    if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
        job = db.get(SyncJob, int(value))
        if job:
            return job
    if isinstance(value, str):
        return db.query(SyncJob).filter(SyncJob.name == value).first()
    return None


def can_manage_workflow(db: Session, user, wf: Workflow) -> bool:
    if can_manage(user, wf.owner_id):
        return True
    # 早期同步工作流 owner_id=0，按所属同步任务属主兜底
    if wf.job_type == "sync" and wf.sync_job_id:
        job = db.get(SyncJob, wf.sync_job_id)
        return bool(job and can_manage(user, job.owner_id))
    return False


def _node_origin(raw: dict, cfg: dict) -> str:
    origin = str(raw.get("sql_origin") or cfg.get("sql_origin")
                 or cfg.get("script_origin") or "").strip().lower()
    return origin if origin in ("user", "ai") else ""


def _cycle_path(nodes: list) -> list:
    """返回节点依赖环（含首尾重复），无环返回 []。"""
    names = {n["name"] for n in nodes}
    graph = {n["name"]: [u for u in (n.get("upstream") or []) if u in names]
             for n in nodes}
    state, stack = {}, []

    def dfs(v):
        state[v] = 1
        stack.append(v)
        for u in graph.get(v, []):
            if state.get(u) == 1:
                return stack[stack.index(u):] + [u]
            if state.get(u, 0) == 0:
                found = dfs(u)
                if found:
                    return found
        stack.pop()
        state[v] = 2
        return []

    for name in graph:
        if state.get(name, 0) == 0:
            found = dfs(name)
            if found:
                return found
    return []


def resolve_nodes(db: Session, raw_nodes: list,
                  allow_incomplete: bool = False) -> tuple[list, list, list]:
    """把 AI/用户提供的节点清单解析成落库结构。

    返回 (resolved_nodes, issues, warnings)；issues 含 error 项时不可创建。
    """
    issues, warnings, resolved = [], [], []
    if not isinstance(raw_nodes, list) or not raw_nodes:
        return [], [_issue("error", "至少需要一个节点")], []
    if len(raw_nodes) > MAX_NODES:
        return [], [_issue("error", f"单次最多编排 {MAX_NODES} 个节点")], []

    seen = set()
    total_sql = 0
    for i, raw in enumerate(raw_nodes, 1):
        if not isinstance(raw, dict):
            issues.append(_issue("error", f"第 {i} 个节点格式无效，应为对象"))
            continue
        name = str(raw.get("name") or "").strip()
        if not name:
            name = f"node_{i}"
            issues.append(_issue("error", f"第 {i} 个节点缺少名称", name))
        name = name[:128]
        if name in seen:
            issues.append(_issue("error", f"节点名重复：{name}（节点名必须唯一）", name))
            continue
        seen.add(name)

        cfg = raw.get("config") if isinstance(raw.get("config"), dict) else {}
        node_type = str(raw.get("node_type") or cfg.get("node_type") or "sql").strip().lower()
        if node_type not in NODE_TYPES:
            issues.append(_issue("error", f"节点 {name}: 不支持的类型 {node_type}"
                                          f"（仅支持 {'/'.join(NODE_TYPES)}）", name))
            continue
        position = _clamp_position(raw.get("position"))
        origin = _node_origin(raw, cfg)
        upstream = raw.get("upstream")
        if upstream is None:
            upstream = []
        if not isinstance(upstream, list):
            issues.append(_issue("error", f"节点 {name}: upstream 必须是节点名数组", name))
            upstream = []
        upstream = [str(u).strip() for u in upstream
                    if isinstance(u, (str, int)) and not isinstance(u, bool) and str(u).strip()]
        upstream = list(dict.fromkeys(upstream))
        # 仅对「从现有工作流还原」的骨架节点放行空内容；新建/整体替换仍必须
        # 显式 allow_incomplete=true，避免模型用 incomplete 字段绕过追问。
        preserved_incomplete = bool(raw.get("_existing") and raw.get("incomplete"))
        incomplete = False

        if node_type == "sql":
            ds_ref = raw.get("datasource", cfg.get("datasource", cfg.get("datasource_id")))
            ds = find_datasource(db, ds_ref)
            sql = str(raw.get("sql", cfg.get("sql", "")) or "")
            target = str(raw.get("target_table", cfg.get("target_table", "")) or "").strip()
            if not ds:
                existing = "、".join(d.name for d in db.query(DataSource).all()[:12])
                issues.append(_issue(
                    "error", f"节点 {name}: 数据源不存在: {ds_ref or '未指定'}。现有: {existing or '（无）'}",
                    name))
                continue
            if not sql.strip():
                if allow_incomplete or preserved_incomplete:
                    incomplete = True
                    warnings.append(_issue(
                        "warning", f"节点 {name}: 未提供 SQL，将创建空节点骨架，补全后才能运行", name))
                else:
                    issues.append(_issue(
                        "error",
                        f"节点 {name}: 缺少 SQL。请一次性给出所有缺失节点的 SQL；"
                        "只有明确要求「只建骨架」时才允许留空（allow_incomplete=true）", name))
                    continue
            if sql.strip():
                if len(sql) > MAX_SQL_CHARS:
                    issues.append(_issue("error", f"节点 {name}: SQL 超过 {MAX_SQL_CHARS} 字符", name))
                    continue
                if not target:
                    issues.append(_issue("error", f"节点 {name}: 提供 SQL 时必须同时指定 target_table", name))
                    continue
                ok, msg = sqlguard.check_etl_sql(sql, target, sqlguard.dialect_of(ds.type))
                if not ok:
                    issues.append(_issue("error", f"节点 {name}: {msg}", name))
                    continue
                total_sql += len(sql)
                # 未标注来源的 SQL 默认视为 AI 生成：宁可提示用户复核，也不把
                # 模型生成的 SQL 误标成「用户提供」。用户原文应由模型显式标 user。
                if not origin:
                    origin = "ai"
            else:
                origin = ""  # 空骨架不标注来源
            node_cfg = {"datasource_id": ds.id, "sql": sql, "target_table": target}
            if origin:
                node_cfg["sql_origin"] = origin
            resolved.append({
                "name": name, "node_type": "sql", "config": node_cfg,
                "datasource": ds.name, "target_table": target, "sync_job": "",
                "upstream": upstream, "position": position, "incomplete": incomplete,
                "origin": origin,
            })
        elif node_type == "datax":
            job_ref = raw.get("sync_job", cfg.get("sync_job", cfg.get("sync_job_id")))
            job = find_sync_job(db, job_ref)
            if not job:
                existing = "、".join(j.name for j in db.query(SyncJob).all()[:12])
                issues.append(_issue(
                    "error", f"节点 {name}: 同步任务不存在: {job_ref or '未指定'}。现有: {existing or '（无）'}",
                    name))
                continue
            if job.status != "published":
                warnings.append(_issue(
                    "warning", f"节点 {name}: 同步任务 [{job.name}] 尚未发布，运行时会失败；请先发布该同步任务",
                    name))
            resolved.append({
                "name": name, "node_type": "datax",
                "config": {"sync_job_id": job.id},
                "datasource": "", "target_table": "", "sync_job": job.name,
                "upstream": upstream, "position": position, "incomplete": False,
                "origin": "",
            })
        else:  # python
            script = str(raw.get("script", cfg.get("script", "")) or "")
            if not script.strip():
                if allow_incomplete or preserved_incomplete:
                    incomplete = True
                    warnings.append(_issue(
                        "warning", f"节点 {name}: 未提供 Python 脚本，将创建空节点骨架，补全后才能运行", name))
                else:
                    issues.append(_issue(
                        "error", f"节点 {name}: 缺少 Python 脚本（allow_incomplete=true 才允许空骨架）",
                        name))
                    continue
            if len(script) > MAX_SQL_CHARS:
                issues.append(_issue("error", f"节点 {name}: 脚本超过 {MAX_SQL_CHARS} 字符", name))
                continue
            if script.strip():
                if not origin:
                    origin = "ai"
            else:
                origin = ""  # 空骨架不标注来源
            node_cfg = {"script": script}
            if origin:
                node_cfg["script_origin"] = origin
            resolved.append({
                "name": name, "node_type": "python", "config": node_cfg,
                "datasource": "", "target_table": "", "sync_job": "",
                "upstream": upstream, "position": position, "incomplete": incomplete,
                "origin": origin,
            })

    if total_sql > MAX_TOTAL_SQL_CHARS:
        issues.append(_issue(
            "error", f"节点 SQL 总量超过 {MAX_TOTAL_SQL_CHARS} 字符，请拆分工作流或缩短 SQL"))

    names = {n["name"] for n in resolved}
    for node in resolved:
        for up in node["upstream"]:
            if up == node["name"]:
                issues.append(_issue("error", f"节点 {node['name']}: 不能依赖自己", node["name"]))
            elif up not in names:
                issues.append(_issue(
                    "error", f"节点 {node['name']}: 上游节点 {up} 不存在（先定义该节点）", node["name"]))
    cycle = _cycle_path(resolved)
    if cycle:
        issues.append(_issue("error", "节点存在循环依赖：" + " → ".join(cycle)))
    return resolved, issues, warnings


def _dep_reaches(db: Session, start_id: int, target_id: int) -> bool:
    seen, stack = set(), [int(start_id)]
    while stack:
        cur = stack.pop()
        if cur == target_id:
            return True
        if cur in seen:
            continue
        seen.add(cur)
        wf = db.get(Workflow, cur)
        if not wf:
            continue
        for dep in wf.depends_on or []:
            try:
                stack.append(int(dep))
            except (TypeError, ValueError):
                continue
    return False


def resolve_depends_on(db: Session, raw, self_id: int = 0) -> tuple[list, list, list]:
    """工作流级依赖（名称/ID）解析为 id，并拦截未知/自依赖/间接环。"""
    issues = []
    if raw is None:
        return [], [], issues
    if not isinstance(raw, list):
        return [], [], [_issue("error", "depends_on 必须是工作流名称或 id 数组")]
    ids, names, seen = [], [], set()
    for item in raw:
        if isinstance(item, bool) or item is None or item == "":
            continue
        wf = None
        if isinstance(item, int) or (isinstance(item, str) and item.isdigit()):
            wf = db.get(Workflow, int(item))
        if wf is None and isinstance(item, str):
            wf = db.query(Workflow).filter(Workflow.name == item).first()
        if not wf:
            issues.append(_issue("error", f"上游工作流不存在: {item}"))
            continue
        if self_id and wf.id == self_id:
            issues.append(_issue("error", "工作流不能依赖自己"))
            continue
        if wf.id in seen:
            continue
        seen.add(wf.id)
        ids.append(wf.id)
        names.append(wf.name)
        if self_id and _dep_reaches(db, wf.id, self_id):
            issues.append(_issue("error", f"依赖 {wf.name} 会形成跨工作流循环依赖"))
    return ids, names, issues


def validate_spec(db: Session, *, name: str, description: str = "",
                  schedule_cron: str = "", depends_on=None, nodes: Optional[list],
                  allow_incomplete: bool = False, self_id: int = 0) -> dict:
    """校验并解析完整工作流 Spec。nodes=None 表示「仅改元数据，不动节点」。"""
    issues, warnings = [], []
    name = (name or "").strip()
    if not name:
        issues.append(_issue("error", "工作流名称不能为空"))
    elif len(name) > 128:
        issues.append(_issue("error", "工作流名称不能超过 128 字符"))
    if name:
        q = db.query(Workflow).filter(Workflow.name == name)
        if self_id:
            q = q.filter(Workflow.id != self_id)
        if q.first():
            issues.append(_issue("error", f"工作流名已存在: {name}"))
    cron = (schedule_cron or "").strip()
    if cron:
        ok, msg = sched_service.validate_cron(cron)
        if not ok:
            issues.append(_issue("error", msg))
    dep_ids, dep_names, dep_issues = resolve_depends_on(db, depends_on, self_id=self_id)
    issues.extend(dep_issues)
    resolved_nodes = None
    if nodes is not None:
        resolved_nodes, node_issues, node_warnings = resolve_nodes(
            db, nodes, allow_incomplete=allow_incomplete)
        issues.extend(node_issues)
        warnings.extend(node_warnings)
    return {"name": name, "description": (description or "")[:256],
            "schedule_cron": cron, "depends_on_ids": dep_ids,
            "depends_on_names": dep_names, "nodes": resolved_nodes,
            "issues": issues, "warnings": warnings}


def preview_nodes(nodes: Optional[list], max_content: int = 4000) -> list:
    """确认卡/查询卡使用：SQL/脚本截断，避免一次 SSE 推送过大。"""
    out = []
    for n in nodes or []:
        cfg = n.get("config") or {}
        content = str(cfg.get("sql") or cfg.get("script") or "")
        item = {
            "name": n.get("name", ""), "node_type": n.get("node_type", "sql"),
            "datasource": n.get("datasource", ""),
            "target_table": n.get("target_table", ""),
            "sync_job": n.get("sync_job", ""),
            "upstream": list(n.get("upstream") or []),
            "position": n.get("position"),
            "sql_origin": (n.get("origin") or cfg.get("sql_origin")
                           or cfg.get("script_origin") or ""),
            "incomplete": bool(n.get("incomplete")),
            "content_chars": n.get("content_chars") or len(content),
            "content_truncated": bool(n.get("content_truncated")) or len(content) > max_content,
        }
        if n.get("node_type") == "python":
            item["script"] = content[:max_content]
        else:
            item["sql"] = content[:max_content]
        out.append(item)
    return out


def _insert_nodes(db: Session, wf: Workflow, nodes: list) -> None:
    name_to_id = {}
    for i, node in enumerate(nodes):
        pos = node.get("position") or {}
        row = WorkflowNode(
            workflow_id=wf.id, name=node["name"], node_type=node["node_type"],
            config=dict(node.get("config") or {}), upstream=[], ordinal=i,
            pos_x=pos.get("x"), pos_y=pos.get("y"))
        db.add(row)
        db.flush()
        name_to_id[node["name"]] = row.id
    for node in nodes:
        ups = [name_to_id[u] for u in node.get("upstream") or [] if u in name_to_id]
        if not ups:
            continue
        row = db.get(WorkflowNode, name_to_id[node["name"]])
        if row:
            row.upstream = ups
    db.flush()


def create_draft(db: Session, user, spec: dict) -> Workflow:
    wf = Workflow(name=spec["name"], description=spec.get("description") or "",
                  schedule_cron="", depends_on=list(spec.get("depends_on_ids") or []),
                  enabled=False, job_type="etl", owner_id=user.id)
    db.add(wf)
    db.flush()
    _insert_nodes(db, wf, spec.get("nodes") or [])
    db.commit()
    try:
        # 与页面创建一致：Airflow 模式下禁用工作流也要有 paused DAG
        sched_service.apply_schedule(db, wf)
    except Exception:
        pass
    return wf


def snapshot_workflow(db: Session, wf: Workflow, sql_limit: int = 2000) -> dict:
    nodes = (db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf.id)
               .order_by(WorkflowNode.ordinal).all())
    id_name = {n.id: n.name for n in nodes}
    ds_map = {d.id: d.name for d in db.query(DataSource).all()}
    job_map = {j.id: j.name for j in db.query(SyncJob).all()}
    wf_map = {w.id: w.name for w in db.query(Workflow).all()}
    node_out = []
    for n in nodes:
        cfg = n.config or {}
        raw = str(cfg.get("sql") or cfg.get("script") or "")
        cfg_out = dict(cfg)
        for key in ("sql", "script"):
            if key in cfg_out:
                cfg_out[key] = str(cfg_out[key] or "")[:sql_limit]
        item = {
            "id": n.id, "name": n.name, "node_type": n.node_type,
            "upstream": [id_name.get(u, str(u)) for u in (n.upstream or [])],
            "position": ({"x": n.pos_x, "y": n.pos_y}
                         if n.pos_x is not None and n.pos_y is not None else None),
            "config": cfg_out,
            "sql_origin": cfg.get("sql_origin") or cfg.get("script_origin") or "",
            "content_chars": len(raw),
            "content_truncated": len(raw) > sql_limit,
        }
        if n.node_type == "sql":
            item["datasource"] = ds_map.get(cfg.get("datasource_id"), "")
            item["target_table"] = cfg.get("target_table", "")
            item["sql"] = str(cfg.get("sql") or "")[:sql_limit]
        elif n.node_type == "datax":
            item["sync_job"] = job_map.get(cfg.get("sync_job_id"), "")
        elif n.node_type == "python":
            item["script"] = str(cfg.get("script") or "")[:sql_limit]
        node_out.append(item)
    last_instances = (db.query(TaskInstance)
                        .filter(TaskInstance.workflow_id == wf.id)
                        .order_by(TaskInstance.id.desc()).limit(5).all())
    return {
        "id": wf.id, "name": wf.name, "description": wf.description,
        "schedule_cron": wf.schedule_cron, "enabled": wf.enabled,
        "job_type": wf.job_type, "owner_id": wf.owner_id,
        "depends_on_ids": list(wf.depends_on or []),
        "depends_on": [wf_map.get(d, str(d)) for d in (wf.depends_on or [])],
        "node_count": len(nodes), "nodes": node_out,
        "last_instances": [{"id": i.id, "status": i.status,
                            "logical_date": str(i.logical_date),
                            "started_at": str(i.started_at or ""),
                            "finished_at": str(i.finished_at or "")}
                           for i in last_instances],
    }


def publish_draft(db: Session, user, wf: Workflow, cron: str = "") -> Workflow:
    if wf.job_type == "sync":
        raise ValueError("同步任务请通过同步任务发布/下线管理")
    if not can_manage_workflow(db, user, wf):
        raise ValueError("无权管理该工作流（仅 Owner 或管理员）")
    cron = (cron or "").strip()
    if cron:
        ok, msg = sched_service.validate_cron(cron)
        if not ok:
            raise ValueError(msg)
    wf.enabled = True
    wf.schedule_cron = cron
    db.commit()
    sched_service.apply_schedule(db, wf)
    return wf


def apply_update(db: Session, user, wf: Workflow, spec: dict) -> dict:
    """确认后真正修改工作流；spec 来自对话 meta.pending（已解析为 id）。"""
    if wf.job_type == "sync":
        raise ValueError("同步任务工作流不可用 update_workflow 修改，请调整同步任务后重新发布")
    if not can_manage_workflow(db, user, wf):
        raise ValueError("无权管理该工作流（仅 Owner 或管理员）")
    name = (spec.get("name") or wf.name or "").strip()
    if name != wf.name and db.query(Workflow).filter(
            Workflow.name == name, Workflow.id != wf.id).first():
        raise ValueError(f"工作流名已存在: {name}")
    cron = (spec.get("schedule_cron") if spec.get("schedule_cron") is not None
            else wf.schedule_cron) or ""
    cron = cron.strip()
    if cron:
        ok, msg = sched_service.validate_cron(cron)
        if not ok:
            raise ValueError(msg)
    nodes = spec.get("nodes")
    if nodes is not None:
        # 确认前二次校验：预览后数据源/同步任务可能已变化
        clean_nodes = []
        for n in nodes:
            cfg = dict(n.get("config") or {})
            node_type = n.get("node_type")
            if node_type == "sql":
                ds = db.get(DataSource, cfg.get("datasource_id"))
                if not ds:
                    raise ValueError(f"节点 {n.get('name')}: 数据源已不存在，请重新生成")
                sql = str(cfg.get("sql") or "")
                target = str(cfg.get("target_table") or "")
                if sql.strip():
                    ok, msg = sqlguard.check_etl_sql(sql, target, sqlguard.dialect_of(ds.type))
                    if not ok:
                        raise ValueError(f"节点 {n.get('name')}: {msg}")
                elif not n.get("incomplete"):
                    raise ValueError(f"节点 {n.get('name')}: 缺少 SQL，请重新生成")
            elif node_type == "datax":
                job = db.get(SyncJob, cfg.get("sync_job_id"))
                if not job:
                    raise ValueError(f"节点 {n.get('name')}: 绑定同步任务已不存在，请重新生成")
            elif node_type == "python":
                if not str(cfg.get("script") or "").strip() and not n.get("incomplete"):
                    raise ValueError(f"节点 {n.get('name')}: 缺少 Python 脚本，请重新生成")
            else:
                raise ValueError(f"节点 {n.get('name')}: 不支持的类型 {node_type}")
            clean_nodes.append(n)
        names = {n.get("name") for n in clean_nodes}
        if len(names) != len(clean_nodes):
            raise ValueError("节点名重复，请重新生成")
        for n in clean_nodes:
            for up in n.get("upstream") or []:
                if up == n.get("name"):
                    raise ValueError(f"节点 {n.get('name')} 不能依赖自己")
                if up not in names:
                    raise ValueError(f"节点 {n.get('name')} 的上游 {up} 不存在")
        cycle = _cycle_path(clean_nodes)
        if cycle:
            raise ValueError("节点存在循环依赖：" + " → ".join(cycle))
        nodes = clean_nodes
    dep_ids = spec.get("depends_on_ids")
    if dep_ids is not None:
        for dep in dep_ids:
            if int(dep) == wf.id:
                raise ValueError("工作流不能依赖自己")
            if not db.get(Workflow, int(dep)):
                raise ValueError(f"上游工作流 #{dep} 已不存在，请重新生成")
            if _dep_reaches(db, int(dep), wf.id):
                raise ValueError("依赖会形成跨工作流循环，请重新生成")

    wf.name = name
    if spec.get("description") is not None:
        wf.description = spec.get("description") or ""
    wf.schedule_cron = cron
    if dep_ids is not None:
        wf.depends_on = [int(x) for x in dep_ids]
    if nodes is not None:
        db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf.id).delete()
        db.flush()
        _insert_nodes(db, wf, nodes)
    db.commit()
    try:
        sched_service.apply_schedule(db, wf)
    except Exception:
        pass
    return {"workflow_id": wf.id, "name": wf.name,
            "node_count": len(nodes) if nodes is not None else
            db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf.id).count()}


def delete_workflow_impl(db: Session, user, wf: Workflow, force: bool = False) -> dict:
    if wf.job_type == "sync":
        raise ValueError("同步任务工作流请通过下线/删除同步任务管理")
    if not can_manage_workflow(db, user, wf):
        raise ValueError("无权管理该工作流（仅 Owner 或管理员）")
    inst_count = db.query(TaskInstance).filter(TaskInstance.workflow_id == wf.id).count()
    if wf.enabled and not force:
        raise ValueError("工作流启用中，请先暂停或传 force=true 强制删除")
    if inst_count and not force:
        raise ValueError(f"工作流有 {inst_count} 条运行实例，force=true 才能连同实例删除")
    db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf.id).delete()
    run_ids = db.query(TaskInstance.id).filter(TaskInstance.workflow_id == wf.id)
    db.query(NodeRun).filter(NodeRun.instance_id.in_(run_ids)).delete(synchronize_session=False)
    db.query(TaskInstance).filter(TaskInstance.workflow_id == wf.id).delete()
    db.query(LineageEdge).filter(LineageEdge.workflow_id == wf.id).delete()
    try:
        # 先停用并让调度器移除 job，再删记录（local 模式 remove_job 依赖 wf.id）
        wf.enabled = False
        db.flush()
        sched_service.apply_schedule(db, wf)
        sched_service.remove_airflow_config(wf.id)
    except Exception:
        pass
    db.delete(wf)
    db.commit()
    return {"deleted_instances": inst_count}


def existing_nodes_as_spec(db: Session, wf: Workflow) -> list:
    """把现有节点还原成 AI 可编辑的 Spec（数据源/同步任务/上游均用名称）。"""
    nodes = (db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf.id)
               .order_by(WorkflowNode.ordinal).all())
    id_name = {n.id: n.name for n in nodes}
    ds_map = {d.id: d.name for d in db.query(DataSource).all()}
    job_map = {j.id: j.name for j in db.query(SyncJob).all()}
    out = []
    for n in nodes:
        cfg = n.config or {}
        raw = {"name": n.name, "node_type": n.node_type,
               # 内部标记：用于更新时保留历史骨架，不对外开放
               "_existing": True,
               "upstream": [id_name.get(u, str(u)) for u in (n.upstream or [])],
               "position": ({"x": n.pos_x, "y": n.pos_y}
                            if n.pos_x is not None and n.pos_y is not None else None)}
        if n.node_type == "sql":
            sql = str(cfg.get("sql") or "")
            raw.update({"datasource": ds_map.get(cfg.get("datasource_id"), ""),
                        "target_table": cfg.get("target_table", ""),
                        "sql": sql, "incomplete": not sql.strip(),
                        "sql_origin": cfg.get("sql_origin", "")})
        elif n.node_type == "datax":
            raw["sync_job"] = job_map.get(cfg.get("sync_job_id"), "")
        elif n.node_type == "python":
            script = str(cfg.get("script") or "")
            raw.update({"script": script, "incomplete": not script.strip(),
                        "sql_origin": cfg.get("script_origin", "")})
        out.append(raw)
    return out
