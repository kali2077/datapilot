"""AI Agent：Function Calling 工具注册、Agent Loop、RAG 注入、HITL 确认流。

原则（与 06 文档一致）：
- 工具 = service 层方法 + JSON Schema；AI 以登录用户身份执行（权限在代码层）
- create 类工具只产草稿 + 返回确认卡片，用户确认后才上线（HITL 红线）
- 只读工具免确认直接执行
"""
import base64
import datetime
import json
import re
import secrets as _secrets
import time
from typing import List, Optional

from sqlalchemy.orm import Session

from ..models import (DataSource, MetaTable, MetaColumn, GlossaryTerm, FewShot,
                      SyncJob, SyncJobVersion, Workflow, WorkflowNode, TaskInstance, NodeRun,
                      ApiDef, ChatMessage, AuditLog, MonitorRule, MonitorCheck)
from .. import config
from . import sqlguard, meta_service, integ_service, sched_service, llm as llm_mod
from . import embedder as emb_mod, meta_vec_service
from . import chat_intent, chat_plan, workflow_authoring
from .attach_parse import kind_of
from .engine_registry import run_query

MAX_ROUNDS = 8

_ROLE_LEVEL = {"viewer": 1, "analyst": 2, "engineer": 3, "admin": 4}

# 工作流节点 Schema：create_workflow / update_workflow 共用。
# SQL/脚本由用户或模型提供；user 表示逐字采用用户原文，ai 表示模型生成。
_NODE_PROPS = {
    "name": {"type": "string", "description": "节点名（工作流内唯一）"},
    "node_type": {"type": "string", "enum": ["sql", "datax", "python"],
                  "description": "sql=SQL 加工；datax=绑定已发布同步任务；python=脚本"},
    "datasource": {"type": "string", "description": "SQL 节点数据源名称或 id"},
    "target_table": {"type": "string", "description": "SQL 节点的写入目标表"},
    "sql": {"type": "string", "description": "SQL 节点：INSERT INTO 目标表 SELECT ...；用户给出的 SQL 必须原样传入"},
    "sync_job": {"type": "string", "description": "datax 节点绑定的同步任务名称或 id"},
    "script": {"type": "string", "description": "python 节点脚本"},
    "upstream": {"type": "array", "items": {"type": "string"},
                 "description": "上游节点名列表（留空=根节点）"},
    "position": {"type": "object", "properties": {
        "x": {"type": "number"}, "y": {"type": "number"}},
        "description": "画布坐标（可选；不传由前端自动布局）"},
    "sql_origin": {"type": "string", "enum": ["user", "ai"],
                   "description": "user=用户原文；ai=模型生成。用户贴出的 SQL 必须标 user"},
    "config": {"type": "object", "description": "高级：节点配置对象（与上面字段等价）"},
}

_NODE_TYPE_LABEL = {"sql": "SQL", "datax": "DataX", "python": "Python"}


def _tool_allowed(user, min_role: str) -> bool:
    return _ROLE_LEVEL.get(user.role, 0) >= _ROLE_LEVEL.get(min_role, 99)


# ---------------------------------------------------------------- 工具注册

TOOLS: List[dict] = []


def tool(name: str, description: str, parameters: dict, confirm: bool = False, min_role: str = "viewer"):
    def deco(fn):
        TOOLS.append({"name": name, "description": description, "parameters": parameters,
                      "handler": fn, "confirm": confirm, "min_role": min_role})
        return fn
    return deco


def _get_ds(db: Session, name_or_id):
    ds = None
    if isinstance(name_or_id, int) or (isinstance(name_or_id, str) and name_or_id.isdigit()):
        ds = db.get(DataSource, int(name_or_id))
    if ds is None and name_or_id:
        ds = db.query(DataSource).filter(DataSource.name == name_or_id).first()
    if ds is None:  # 唯一数据源时自动兜底
        all_ds = db.query(DataSource).all()
        if len(all_ds) == 1:
            ds = all_ds[0]
    return ds


def _json_safe(v):
    """JSON 列安全化：Decimal/datetime 等转为可序列化类型。"""
    import decimal
    if v is None or isinstance(v, (str, int, float, bool)):
        return v
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, (datetime.datetime, datetime.date)):
        return str(v)
    if isinstance(v, bytes):
        try:
            return v.decode("utf-8", "replace")
        except Exception:
            return str(v)
    return str(v)


@tool("query_data", "在指定数据源上执行只读 SQL 查询并返回结果。仅允许 SELECT/WITH。",
      {"type": "object", "properties": {
          "datasource": {"type": "string", "description": "数据源名称"},
          "sql": {"type": "string", "description": "只读 SQL"},
          "limit": {"type": "integer", "description": "行数上限，默认200"}},
       "required": ["datasource", "sql"]})
def t_query_data(db: Session, user, session_id: int, datasource="", sql="", limit=None):
    ds = _get_ds(db, datasource)
    if not ds:
        return {"summary": f"数据源不存在: {datasource}", "error": True}
    dialect = sqlguard.dialect_of(ds.type)
    ok, msg = sqlguard.check_readonly(sql, dialect)
    if not ok:
        return {"summary": f"SQL 校验失败: {msg}", "error": True}
    try:
        limit = int(limit or config.CHAT_MAX_ROWS)
        limit = min(limit, config.QUERY_MAX_ROWS)
        wrapped = sqlguard.ensure_limit(sql, limit, dialect)
        cols, rows, truncated = run_query(ds, wrapped, max_rows=limit,
                                          timeout_s=config.QUERY_TIMEOUT_S)
        rows = [[_json_safe(v) for v in r] for r in rows]
        from . import mask_service
        cols, rows, masked = mask_service.apply(db, ds, cols, rows)
        chart = _chart_hint(cols, rows)
        note = f"（敏感列已脱敏: {', '.join(masked)}）" if masked else ""
        return {"summary": f"查询成功，返回 {len(rows)} 行{'（已截断）' if truncated else ''}{note}。",
                "card": {"type": "table", "columns": cols, "rows": rows[:config.CHAT_MAX_ROWS],
                         "sql": wrapped, "chart": chart, "datasource": ds.name,
                         "masked": masked},
                "last_sql": wrapped}
    except Exception as e:
        return {"summary": f"查询执行失败: {e}", "error": True}


def _chart_hint(cols, rows) -> Optional[dict]:
    """简单图表推断：1 个字符串列 + >=1 个数值列 -> bar。"""
    if not rows or len(cols) < 2:
        return None
    num_idx, str_idx = [], []
    for i, v in enumerate(rows[0]):
        if isinstance(v, (int, float)):
            num_idx.append(i)
        elif isinstance(v, str) and re.fullmatch(r"-?\d+(\.\d+)?", v or ""):
            num_idx.append(i)
        else:
            str_idx.append(i)
    if str_idx and num_idx:
        return {"type": "bar", "x": cols[str_idx[0]], "y": [cols[i] for i in num_idx]}
    return None


@tool("search_metadata", "按关键词搜索平台元数据（表名/注释/标签）。",
      {"type": "object", "properties": {
          "keyword": {"type": "string"}, "limit": {"type": "integer"}},
       "required": ["keyword"]})
def t_search_metadata(db: Session, user, session_id: int, keyword="", limit=10):
    kw = (keyword or "").strip()
    limit_n = max(1, min(int(limit or 10), 50))
    if kw:
        tables = meta_service.meta_index.search(db, kw, limit=limit_n)
    else:
        # 空关键词 = 「平台里有哪些表」：直接列出全部已采集表（排除已删除）
        tables = (db.query(MetaTable)
                    .filter(MetaTable.dropped == False)  # noqa: E712
                    .order_by(MetaTable.name).limit(limit_n).all())
    out = [{"datasource_id": t.datasource_id, "table": t.name,
            "comment": t.comment or t.manual_desc, "rows": t.row_count} for t in tables]
    if not out:
        if kw:
            return {"summary": f"未找到与「{kw}」相关的表。", "card": {"type": "text"}}
        return {"summary": "平台暂未采集到数据表，请先在数据源页面执行采集。",
                "card": {"type": "text"}}
    head = f"找到 {len(out)} 张相关表：" if kw else f"平台共 {len(out)} 张表："
    return {"summary": head + "、".join(x["table"] for x in out),
            "card": {"type": "tables", "tables": out}}


@tool("get_table_schema", "查看表结构（字段/类型/注释/样例值）。",
      {"type": "object", "properties": {
          "datasource": {"type": "string"}, "table": {"type": "string"}},
       "required": ["datasource", "table"]})
def t_get_schema(db: Session, user, session_id: int, datasource="", table=""):
    ds = _get_ds(db, datasource)
    if not ds:
        return {"summary": f"数据源不存在: {datasource}", "error": True}
    mt = (db.query(MetaTable)
            .filter(MetaTable.datasource_id == ds.id, MetaTable.name == table).first())
    if not mt:
        return {"summary": f"元数据中未收录表 {table}，请先在数据源页面执行采集。", "error": True}
    cols = (db.query(MetaColumn).filter(MetaColumn.table_id == mt.id)
              .order_by(MetaColumn.ordinal).all())
    col_list = [{"name": c.name, "type": c.data_type,
                 "comment": c.comment or c.manual_desc,
                 "samples": (c.sample_values or {}).get("values", [])[:3]} for c in cols]
    return {"summary": f"表 {table} 共 {len(col_list)} 个字段。",
            "card": {"type": "schema", "table": table, "datasource": ds.name, "columns": col_list}}


@tool("create_sync_job", "创建数据同步任务（草稿）：源表 -> 目标表，含调度/增量/合并键策略。返回试跑结果与确认卡片，需用户确认后才上线。",
      {"type": "object", "properties": {
          "source_datasource": {"type": "string"}, "source_table": {"type": "string"},
          "target_datasource": {"type": "string"}, "target_table": {"type": "string"},
          "schedule_cron": {"type": "string", "description": "5段cron，如 0 2 * * *；空=手动"},
          "write_mode": {"type": "string", "enum": ["append", "truncate_insert", "replace"]},
          "increment_enabled": {"type": "boolean"},
          "increment_column": {"type": "string"},
          "increment_mode": {"type": "string", "enum": ["max_value", "time_range"],
                             "description": "max_value=断点续传（首次自动全量）；time_range=按表达式如 ${bizdate}"},
          "increment_expr": {"type": "string", "description": "time_range 模式的时间表达式"},
          "upsert_keys": {"type": "array", "items": {"type": "string"},
                          "description": "合并键（目标列名）：同键数据合并不追加，更新型表用"},
          "retries": {"type": "integer", "description": "失败重试次数（0-5，Airflow 模式下发）"},
          "retry_delay_minutes": {"type": "integer"},
          "pre_sql": {"type": "string"}, "post_sql": {"type": "string"},
          "partition_col": {"type": "string"}},
       "required": ["source_table", "target_table"]},
      confirm=True, min_role="engineer")
def t_create_sync_job(db: Session, user, session_id: int, source_datasource="",
                      source_table="", target_datasource="", target_table="",
                      schedule_cron="", write_mode="append", increment_enabled=False,
                      increment_column="", increment_mode="max_value", increment_expr="",
                      upsert_keys=None, retries=0, retry_delay_minutes=5,
                      pre_sql="", post_sql="", partition_col=""):
    src = _get_ds(db, source_datasource)
    dst = _get_ds(db, target_datasource)
    if not src:
        return {"summary": f"源数据源不存在: {source_datasource}。现有: " +
                           "、".join(d.name for d in db.query(DataSource).all()), "error": True}
    if not dst:
        return {"summary": f"目标数据源不存在: {target_datasource}。现有: " +
                           "、".join(d.name for d in db.query(DataSource).all()), "error": True}
    name = f"sync_{source_table}_to_{target_table}"
    existed = db.query(SyncJob).filter(SyncJob.name == name).first()
    if existed:
        from ..deps import ensure_can_manage
        ensure_can_manage(user, existed.owner_id, "该任务")  # 同名覆盖 = 修改他人配置，按属主拦
        # P0：已发布任务不允许在确认前被 AI 静默改成草稿。UI 侧有同样的保护，
        # AI 侧此前绕过；这里先拦下，避免取消后线上工作流仍读到被改写的配置。
        if existed.status == "published":
            return {"summary": (f"同步任务 [{name}] 已发布，不能直接修改。"
                                "请先下线（offline_sync_job）后再修改；如需恢复历史配置，"
                                "下线后可用 rollback_sync_job 回滚版本。"
                                "已上线的调度与运行实例不受本次请求影响。"),
                    "error": True, "job_id": existed.id}
    job = existed or SyncJob(name=name)
    job.source_datasource_id = src.id
    job.source_table = source_table
    job.target_datasource_id = dst.id
    job.target_table = target_table
    job.status = "draft"
    if not existed:
        job.owner_id = user.id
    cfg = {"write_mode": write_mode or "append",
           "columns": [],
           "upsert_keys": list(upsert_keys or []),
           "retries": max(0, min(int(retries or 0), 5)),
           "retry_delay_minutes": max(1, int(retry_delay_minutes or 5)),
           "increment": {"enabled": bool(increment_enabled), "column": increment_column or "",
                         "mode": increment_mode if increment_mode in ("max_value", "time_range") else "max_value",
                         "expr": (increment_expr or "") if increment_mode == "time_range" else ""},
           "partition_col": partition_col or "",
           "pre_sql": pre_sql or "", "post_sql": post_sql or ""}
    if existed:
        cfg["columns"] = existed.config.get("columns", []) if existed.config else []
        job.config = cfg
    else:
        job.config = cfg
        db.add(job)
    db.commit()
    # 校验链
    issues = integ_service.validate_job(db, job)
    errors = [i for i in issues if i["level"] == "error"]
    if errors:
        return {"summary": "任务配置存在问题，未生成草稿：" + "；".join(i["message"] for i in errors),
                "card": {"type": "issues", "issues": issues}, "error": True}
    # 试跑 100 行
    log_lines = []
    try:
        trial = integ_service.trial_run(db, job, limit=100, log=log_lines.append)
    except Exception as e:
        return {"summary": f"试跑失败: {e}", "card": {"type": "issues", "issues": issues}, "error": True}
    ddl = integ_service.suggest_target_ddl(db, job)
    cron = (schedule_cron or "").strip()
    if cron:
        ok, msg = sched_service.validate_cron(cron)
        if not ok:
            return {"summary": msg, "error": True}
    token = _secrets.token_hex(16)
    st = trial["stats"]
    desc = (f"已创建草稿任务 [{name}] 并试跑校验成功（读取 {st.get('read_rows', 0)} 行，"
            f"{st.get('duration_ms', 0)}ms，校验模式未写目标表）。"
            f"目标表{'已自动建表' if st.get('auto_created') else '已存在'}。")
    if cron:
        desc += f"确认后将注册调度：{cron}。"
    else:
        desc += "未配置调度，确认后仅上线任务（可手动触发）。"
    return {"summary": desc,
            "card": {"type": "confirm", "action": "publish_sync_job",
                     "title": f"同步任务 {name}",
                     "display": {
                         "源": f"{src.name}.{source_table}",
                         "目标": f"{dst.name}.{target_table}",
                         "写入模式": cfg["write_mode"] + (f"（合并键: {', '.join(cfg['upsert_keys'])}）"
                                                          if cfg["upsert_keys"] else ""),
                         "增量": ("开 · " + ("按表达式 " + cfg["increment"]["expr"]
                                             if cfg["increment"]["mode"] == "time_range"
                                             else "断点续传"))
                                if increment_enabled else "关",
                         "重试": f"{cfg['retries']} 次 / {cfg['retry_delay_minutes']} 分钟",
                         "调度": cron or "手动"},
                     "payload": {"job_id": job.id, "cron": cron},
                     "trial": trial, "issues": issues, "ddl": ddl},
            "confirm_token": token, "job_id": job.id}


@tool("create_etl_job", "创建 ETL/SQL 加工任务（草稿）：校验 SQL -> EXPLAIN -> 依赖推荐 -> 确认卡片，需用户确认后才上线。",
      {"type": "object", "properties": {
          "name": {"type": "string"},
          "datasource": {"type": "string"},
          "target_table": {"type": "string"},
          "sql": {"type": "string", "description": "INSERT INTO target SELECT ..."},
          "schedule_cron": {"type": "string"},
          "depends_on": {"type": "array", "items": {"type": "string"},
                          "description": "上游工作流名称列表，留空则按血缘自动推荐"}},
       "required": ["name", "datasource", "target_table", "sql"]},
      confirm=True, min_role="engineer")
def t_create_etl_job(db: Session, user, session_id: int, name="", datasource="",
                     target_table="", sql="", schedule_cron="0 3 * * *", depends_on=None,
                     source_table=""):
    ds = _get_ds(db, datasource)
    if not ds:
        return {"summary": f"数据源不存在: {datasource}", "error": True}
    dialect = sqlguard.dialect_of(ds.type)
    ok, msg = sqlguard.check_etl_sql(sql or "", target_table or "", dialect)
    if not ok:
        return {"summary": f"SQL 校验失败: {msg}", "error": True}
    try:
        import sqlglot as _sg
        from sqlglot import expressions as _exp
        st = _sg.parse_one(sql, read=dialect)
        select_part = st.expression.sql(dialect=dialect) if isinstance(st, _exp.Insert) else sql
        plan = sqlguard.explain_sql(ds, select_part)
    except Exception as e:
        return {"summary": f"EXPLAIN 失败: {e}", "error": True}
    if db.query(Workflow).filter(Workflow.name == name).first():
        return {"summary": f"工作流 {name} 已存在，请换一个名字。", "error": True}
    wf = Workflow(name=name, description=f"ETL: {target_table}", schedule_cron="",
                  enabled=False, job_type="etl", owner_id=user.id)
    db.add(wf)
    db.flush()
    node = WorkflowNode(workflow_id=wf.id, name=f"{target_table}_sql", node_type="sql",
                        config={"datasource_id": ds.id, "sql": sql, "target_table": target_table},
                        ordinal=0)
    db.add(node)
    db.commit()
    # 血缘依赖推荐
    auto_deps = []
    if not depends_on:
        from ..models import LineageEdge
        srcs, _tgt = sqlguard.extract_sql_lineage(sql, dialect)
        for s in srcs:
            edges = (db.query(LineageEdge)
                       .filter(LineageEdge.target_table == s).all())
            for e in edges:
                w = db.get(Workflow, e.workflow_id)
                if w and w.enabled and w.id != wf.id and w.name not in auto_deps:
                    auto_deps.append(w.name)
    dep_refs = [d for d in (depends_on or auto_deps)]
    dep_ids, dep_names, dep_issues = workflow_authoring.resolve_depends_on(db, dep_refs)
    if any(i["level"] == "error" for i in dep_issues):
        db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf.id).delete()
        db.delete(wf)
        db.commit()
        return {"summary": "上游依赖无效：" + "；".join(
            i["message"] for i in dep_issues if i["level"] == "error"),
            "card": {"type": "issues", "issues": dep_issues}, "error": True}
    wf.depends_on = dep_ids
    cron = (schedule_cron or "").strip()
    if cron:
        okc, msgc = sched_service.validate_cron(cron)
        if not okc:
            db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf.id).delete()
            db.delete(wf)
            db.commit()
            return {"summary": msgc, "error": True}
    db.commit()
    token = _secrets.token_hex(16)
    desc = (f"SQL 校验通过、EXPLAIN 正常。已创建草稿工作流 [{name}]。"
            + (f"检测到上游 [{']、['.join(dep_names)}]，已挂依赖。" if dep_names else "")
            + (f"确认后启用调度 {cron}。" if cron else "未配置调度，确认后手动触发。"))
    return {"summary": desc,
            "card": {"type": "confirm", "action": "publish_etl_job",
                     "title": f"ETL 工作流 {name}",
                     "display": {"目标表": target_table, "数据源": ds.name,
                                 "调度": cron or "手动", "上游依赖": "、".join(dep_names) or "无"},
                     "payload": {"workflow_id": wf.id, "cron": cron},
                     "sql": sql, "plan": plan.get("plan", [])[:5]},
            "confirm_token": token, "workflow_id": wf.id}


# ------------------------------------------------------------ 工作流编排/发现

def _wf_manage_error(db: Session, user, wf: Workflow) -> Optional[dict]:
    if not workflow_authoring.can_manage_workflow(db, user, wf):
        return {"summary": "无权管理该工作流（仅 Owner 或管理员）", "error": True}
    return None


@tool("list_resources", "列出平台资源：工作流 / 同步任务 / 调度实例，支持状态过滤。",
      {"type": "object", "properties": {
          "kind": {"type": "string", "enum": ["workflow", "sync_job", "instance"]},
          "workflow": {"type": "string", "description": "instance 过滤：工作流名称或 id"},
          "status": {"type": "string",
                     "description": "workflow: enabled/paused；sync_job: draft/published/offline；"
                                    "instance: running/success/failed/waiting"},
          "limit": {"type": "integer", "description": "最多返回条数，默认 20"}}},
      min_role="viewer")
def t_list_resources(db: Session, user, session_id: int, kind="workflow", workflow="",
                     status="", limit=20):
    kind = kind or "workflow"
    limit = max(1, min(int(limit or 20), 50))
    items, title = [], ""
    if kind == "workflow":
        title = "工作流"
        q = db.query(Workflow)
        if status == "enabled":
            q = q.filter(Workflow.enabled == True)  # noqa: E712
        elif status == "paused":
            q = q.filter(Workflow.enabled == False)  # noqa: E712
        elif status:
            return {"summary": f"不支持的工作流状态: {status}（可用 enabled/paused）", "error": True}
        for wf in q.order_by(Workflow.id.desc()).limit(limit).all():
            node_count = db.query(WorkflowNode).filter(
                WorkflowNode.workflow_id == wf.id).count()
            items.append({
                "title": wf.name,
                "tags": [{"text": "启用" if wf.enabled else "暂停",
                          "type": "success" if wf.enabled else "info"},
                         {"text": wf.job_type, "type": "info"}],
                "desc": (f"#{wf.id} · {node_count} 节点 · "
                         f"{wf.schedule_cron or '手动'} · 上游 {len(wf.depends_on or [])}"),
            })
    elif kind == "sync_job":
        title = "同步任务"
        q = db.query(SyncJob).order_by(SyncJob.id.desc())
        if status:
            q = q.filter(SyncJob.status == status)
        ds_map = {d.id: d.name for d in db.query(DataSource).all()}
        for job in q.limit(limit).all():
            wf = db.query(Workflow).filter(Workflow.sync_job_id == job.id).first()
            items.append({
                "title": job.name,
                "tags": [{"text": job.status,
                          "type": {"published": "success", "draft": "warning",
                                   "offline": "info"}.get(job.status, "info")}],
                "desc": (f"#{job.id} · {ds_map.get(job.source_datasource_id, '?')}."
                         f"{job.source_table} → {ds_map.get(job.target_datasource_id, '?')}."
                         f"{job.target_table}" + (f" · 工作流 #{wf.id}" if wf else "")),
            })
    elif kind == "instance":
        title = "调度实例"
        q = db.query(TaskInstance)
        if workflow:
            wf = _find_wf(db, workflow)
            if not wf:
                return {"summary": f"工作流不存在: {workflow}", "error": True}
            q = q.filter(TaskInstance.workflow_id == wf.id)
        if status:
            q = q.filter(TaskInstance.status == status)
        for inst in q.order_by(TaskInstance.id.desc()).limit(limit).all():
            items.append({
                "title": f"#{inst.id} {inst.workflow_name}",
                "tags": [{"text": inst.status,
                          "type": {"success": "success", "failed": "danger",
                                   "running": "warning"}.get(inst.status, "info")}],
                "desc": (f"{inst.trigger_type} · {inst.logical_date} · "
                         f"{inst.triggered_by}" + (f" · {inst.error[:80]}" if inst.error else "")),
            })
    else:
        return {"summary": f"不支持的资源类型: {kind}（workflow/sync_job/instance）", "error": True}
    if not items:
        return {"summary": f"暂无{title}记录。", "card": {"type": "text"}}
    return {"summary": f"共 {len(items)} 个{title}：" +
                       "、".join(i["title"] for i in items[:10]),
            "card": {"type": "list", "title": title, "items": items}}


@tool("get_workflow", "查看工作流详情：节点、依赖、调度与最近实例。用于修改前读取当前定义。",
      {"type": "object", "properties": {"workflow": {"type": "string", "description": "工作流名称或 id"}},
       "required": ["workflow"]}, min_role="viewer")
def t_get_workflow(db: Session, user, session_id: int, workflow=""):
    wf = _find_wf(db, workflow)
    if not wf:
        names = "、".join(w.name for w in db.query(Workflow).limit(10))
        return {"summary": f"工作流不存在: {workflow}。现有: {names or '（无）'}", "error": True}
    snap = workflow_authoring.snapshot_workflow(db, wf)
    card_wf = dict(snap)
    card_wf["nodes"] = workflow_authoring.preview_nodes(snap["nodes"])
    summary = (f"工作流 [{wf.name}] #{wf.id}：{snap['node_count']} 个节点，"
               f"{'启用' if wf.enabled else '暂停'}，调度 {wf.schedule_cron or '手动'}，"
               f"上游依赖 {('、'.join(snap['depends_on']) or '无')}。")
    if any(n.get("content_truncated") for n in snap["nodes"]):
        summary += "（节点 SQL 较长，详情中已截断展示）"
    return {"summary": summary,
            "card": {"type": "workflow", "workflow": card_wf},
            "workflow": snap}


@tool("create_workflow", "创建工作流草稿（多节点 DAG）：支持 SQL/DataX/Python 节点、自定义 SQL、上游依赖、调度与跨工作流依赖。全部节点校验通过后生成一张确认卡，用户确认才启用。用户给出的 SQL 必须逐字使用。",
      {"type": "object", "properties": {
          "name": {"type": "string"}, "description": {"type": "string"},
          "schedule_cron": {"type": "string", "description": "5段 cron；空=手动"},
          "depends_on": {"type": "array", "items": {"type": "string"},
                         "description": "上游工作流名称或 id"},
          "nodes": {"type": "array", "items": {"type": "object", "properties": _NODE_PROPS}},
          "allow_incomplete": {"type": "boolean",
                               "description": "仅当用户明确要求「只建骨架」时传 true；否则缺 SQL 应追问"}},
       "required": ["name", "nodes"]},
      confirm=True, min_role="engineer")
def t_create_workflow(db: Session, user, session_id: int, name="", description="",
                      schedule_cron="", depends_on=None, nodes=None,
                      allow_incomplete=False):
    spec = workflow_authoring.validate_spec(
        db, name=name, description=description, schedule_cron=schedule_cron,
        depends_on=depends_on or [], nodes=nodes or [],
        allow_incomplete=bool(allow_incomplete))
    errors = [i for i in spec["issues"] if i["level"] == "error"]
    if errors:
        return {"summary": "工作流未创建：" + "；".join(i["message"] for i in errors),
                "card": {"type": "issues", "issues": spec["issues"]}, "error": True}
    wf = workflow_authoring.create_draft(db, user, spec)
    token = _secrets.token_hex(16)
    preview = workflow_authoring.preview_nodes(spec["nodes"])
    warnings = spec["warnings"]
    desc = (f"已创建草稿工作流 [{wf.name}]，共 {len(preview)} 个节点。"
            "节点 SQL 已通过格式/白名单校验（未对上游未产出表做 EXPLAIN）。")
    if warnings:
        desc += f"有 {len(warnings)} 条提醒。"
    desc += (f"确认后启用调度 {spec['schedule_cron']}。" if spec["schedule_cron"]
             else "未配置调度，确认后可手动触发。")
    return {"summary": desc,
            "card": {"type": "confirm", "action": "publish_workflow",
                     "title": f"工作流 {wf.name}（{len(preview)} 节点）",
                     "display": {
                         "节点": "、".join(n["name"] for n in preview),
                         "调度": spec["schedule_cron"] or "手动",
                         "上游依赖": "、".join(spec["depends_on_names"]) or "无",
                     },
                     "payload": {"workflow_id": wf.id, "cron": spec["schedule_cron"]},
                     "nodes": preview, "issues": warnings, "warnings": warnings,
                     "changes": [f"新增节点 {n['name']}（{_NODE_TYPE_LABEL.get(n['node_type'], n['node_type'])}）"
                                 for n in preview]},
            "confirm_token": token, "workflow_id": wf.id}


def _normalize_node_patch(patch: dict) -> dict:
    """把高级 config 写法归一成顶层字段，避免 node_updates 静默忽略 config。"""
    cfg = patch.get("config")
    if not isinstance(cfg, dict):
        return patch
    out = dict(patch)
    for src, dst in (("datasource", "datasource"), ("datasource_id", "datasource"),
                     ("target_table", "target_table"), ("sql", "sql"),
                     ("sync_job", "sync_job"), ("sync_job_id", "sync_job"),
                     ("script", "script"), ("sql_origin", "sql_origin"),
                     ("script_origin", "sql_origin"), ("node_type", "node_type")):
        if src in cfg and dst not in out and cfg[src] is not None:
            out[dst] = cfg[src]
    return out


def _apply_node_ops(db: Session, wf: Workflow, nodes=None, additions=None,
                    updates=None, removals=None) -> tuple[list, list, list]:
    """把增量节点操作合并成完整节点清单；返回 (raw_nodes, changes, errors)。"""
    changes, errors = [], []
    if nodes is not None:
        return list(nodes), ["整体替换全部节点"], []
    raw = workflow_authoring.existing_nodes_as_spec(db, wf)
    by_name = {n["name"]: n for n in raw}
    for name in removals or []:
        name = str(name or "").strip()
        if not name:
            continue
        if name not in by_name:
            errors.append(f"要删除的节点不存在: {name}")
            continue
        raw = [n for n in raw if n["name"] != name]
        by_name.pop(name, None)
        changes.append(f"删除节点 {name}")
        for n in raw:
            if name in (n.get("upstream") or []):
                n["upstream"] = [u for u in n["upstream"] if u != name]
                changes.append(f"节点 {n['name']} 移除对 {name} 的依赖")
    for patch in updates or []:
        if not isinstance(patch, dict):
            continue
        patch = _normalize_node_patch(patch)
        name = str(patch.get("name") or "").strip()
        if not name:
            continue
        if name not in by_name:
            errors.append(f"要修改的节点不存在: {name}")
            continue
        node = by_name[name]
        if patch.get("node_type") and patch["node_type"] != node.get("node_type"):
            old_type = node.get("node_type")
            upstream = node.get("upstream") or []
            node.clear()
            node.update({"name": name, "node_type": patch["node_type"], "upstream": upstream})
            changes.append(f"节点 {name} 类型 "
                           f"{_NODE_TYPE_LABEL.get(old_type, old_type)} → "
                           f"{_NODE_TYPE_LABEL.get(patch['node_type'], patch['node_type'])}")
        touched = []
        for key in ("datasource", "target_table", "sql", "sync_job", "script",
                    "upstream", "position", "sql_origin"):
            if key not in patch:
                continue
            node[key] = patch[key]
            touched.append(key)
        if "sql" in touched and "sql_origin" not in patch:
            node["sql_origin"] = "ai"
        if "script" in touched and "sql_origin" not in patch:
            node["sql_origin"] = "ai"
        if touched:
            changes.append(f"修改节点 {name}（{'、'.join(touched)}）")
    existing = {n["name"] for n in raw}
    for add in additions or []:
        if not isinstance(add, dict):
            continue
        add_norm = _normalize_node_patch(add)
        name = str(add_norm.get("name") or "").strip()
        if not name:
            continue
        if name in existing:
            errors.append(f"要新增的节点已存在: {name}")
            continue
        raw.append(add)
        existing.add(name)
        add_type = add_norm.get("node_type", "sql")
        changes.append(f"新增节点 {name}（{_NODE_TYPE_LABEL.get(add_type, add_type)}）")
    return raw, changes, errors


@tool("update_workflow", "修改工作流：只改元数据时传 name/description/schedule_cron/depends_on；改节点时用 nodes 全量替换，或用 node_additions/node_updates/node_removals 增量修改。修改在用户确认后才生效（pending）。同步任务生成的工作流不可用此工具。",
      {"type": "object", "properties": {
          "workflow": {"type": "string", "description": "工作流名称或 id"},
          "name": {"type": "string", "description": "新名称（可选）"},
          "description": {"type": "string"},
          "schedule_cron": {"type": "string"},
          "depends_on": {"type": "array", "items": {"type": "string"}},
          "nodes": {"type": "array", "items": {"type": "object", "properties": _NODE_PROPS},
                    "description": "全量替换节点；与增量操作二选一"},
          "node_additions": {"type": "array", "items": {"type": "object", "properties": _NODE_PROPS}},
          "node_updates": {"type": "array", "items": {"type": "object", "properties": _NODE_PROPS}},
          "node_removals": {"type": "array", "items": {"type": "string"}},
          "allow_incomplete": {"type": "boolean"}},
       "required": ["workflow"]},
      confirm=True, min_role="engineer")
def t_update_workflow(db: Session, user, session_id: int, workflow="", name=None,
                      description=None, schedule_cron=None, depends_on=None,
                      nodes=None, node_additions=None, node_updates=None,
                      node_removals=None, allow_incomplete=False):
    wf = _find_wf(db, workflow)
    if not wf:
        return {"summary": f"工作流不存在: {workflow}", "error": True}
    denied = _wf_manage_error(db, user, wf)
    if denied:
        return denied
    if wf.job_type == "sync":
        return {"summary": "同步任务生成的工作流不能直接用 update_workflow 修改；"
                           "请调整同步任务配置后重新发布。", "error": True}
    incremental = any(x is not None for x in
                      (node_additions, node_updates, node_removals))
    if nodes is not None and incremental:
        return {"summary": "nodes 全量替换与 node_additions/node_updates/node_removals 不能同时使用。",
                "error": True}
    if not incremental and nodes is None:
        raw_nodes, changes, op_errors = None, [], []
    else:
        raw_nodes, changes, op_errors = _apply_node_ops(
            db, wf, nodes=nodes, additions=node_additions,
            updates=node_updates, removals=node_removals)
    if op_errors:
        return {"summary": "修改未生成：" + "；".join(op_errors),
                "card": {"type": "issues", "issues": [
                    {"level": "error", "message": e} for e in op_errors]}, "error": True}
    new_name = wf.name if name is None else name
    new_desc = wf.description if description is None else description
    new_cron = wf.schedule_cron if schedule_cron is None else schedule_cron
    dep_refs = list(wf.depends_on or []) if depends_on is None else depends_on
    if name is not None and name != wf.name:
        changes.append(f"重命名 {wf.name} → {name}")
    if description is not None and description != wf.description:
        changes.append("修改描述")
    if schedule_cron is not None and schedule_cron != wf.schedule_cron:
        changes.append(f"调度 {wf.schedule_cron or '手动'} → {schedule_cron or '手动'}")
    if depends_on is not None:
        changes.append("修改上游依赖")
    if not changes:
        return {"summary": "没有检测到需要修改的内容。", "error": True}
    spec = workflow_authoring.validate_spec(
        db, name=new_name, description=new_desc, schedule_cron=new_cron,
        depends_on=dep_refs, nodes=raw_nodes,
        allow_incomplete=bool(allow_incomplete), self_id=wf.id)
    errors = [i for i in spec["issues"] if i["level"] == "error"]
    if errors:
        return {"summary": "修改未生成：" + "；".join(i["message"] for i in errors),
                "card": {"type": "issues", "issues": spec["issues"]}, "error": True}
    pending = {"action": "update_workflow", "workflow_id": wf.id,
               "spec": {"name": spec["name"], "description": spec["description"],
                        "schedule_cron": spec["schedule_cron"],
                        "depends_on_ids": spec["depends_on_ids"],
                        "nodes": spec["nodes"]},
               "created_at": datetime.datetime.now().isoformat(timespec="seconds")}
    if spec["nodes"] is not None:
        preview = workflow_authoring.preview_nodes(spec["nodes"])
    else:
        snap = workflow_authoring.snapshot_workflow(db, wf)
        preview = workflow_authoring.preview_nodes(snap["nodes"])
    token = _secrets.token_hex(16)
    desc = (f"已生成修改预览（{len(changes)} 处变更），尚未写入。"
            "确认后才会替换节点并更新调度。")
    if spec["warnings"]:
        desc += f"有 {len(spec['warnings'])} 条提醒。"
    return {"summary": desc,
            "card": {"type": "confirm", "action": "update_workflow",
                     "title": f"修改工作流 {wf.name}",
                     "display": {"工作流": f"{wf.name} #{wf.id}",
                                 "调度": spec["schedule_cron"] or "手动",
                                 "节点": f"{len(preview)} 个",
                                 "上游依赖": "、".join(spec["depends_on_names"]) or "无"},
                     "payload": {"workflow_id": wf.id},
                     "nodes": preview, "changes": changes,
                     "issues": spec["warnings"], "warnings": spec["warnings"]},
            "confirm_token": token, "workflow_id": wf.id, "pending": pending}


@tool("delete_workflow", "删除 ETL 工作流（破坏性，需确认）。启用中或存在运行实例时默认拒绝，force=true 可连同实例强制删除。同步任务生成的工作流请走同步任务生命周期。",
      {"type": "object", "properties": {
          "workflow": {"type": "string"}, "force": {"type": "boolean"}},
       "required": ["workflow"]}, confirm=True, min_role="engineer")
def t_delete_workflow(db: Session, user, session_id: int, workflow="", force=False):
    wf = _find_wf(db, workflow)
    if not wf:
        return {"summary": f"工作流不存在: {workflow}", "error": True}
    denied = _wf_manage_error(db, user, wf)
    if denied:
        return denied
    if wf.job_type == "sync":
        return {"summary": "同步任务生成的工作流请通过下线/删除同步任务管理。", "error": True}
    inst_count = db.query(TaskInstance).filter(TaskInstance.workflow_id == wf.id).count()
    if wf.enabled and not force:
        return {"summary": f"工作流 [{wf.name}] 启用中，请先暂停（pause_job）或传 force=true。", "error": True}
    if inst_count and not force:
        return {"summary": f"工作流 [{wf.name}] 有 {inst_count} 条运行实例，force=true 才能连同实例删除。",
                "error": True}
    token = _secrets.token_hex(16)
    return {"summary": (f"准备删除工作流 [{wf.name}]（{inst_count} 条实例，"
                        f"{'强制删除' if force else '保留实例'}）。请确认。"),
            "card": {"type": "confirm", "action": "delete_workflow",
                     "title": f"删除工作流 {wf.name}",
                     "display": {"工作流": f"{wf.name} #{wf.id}",
                                 "状态": "启用" if wf.enabled else "暂停",
                                 "运行实例": f"{inst_count} 条",
                                 "方式": "强制删除（含实例）" if force else "普通删除"},
                     "payload": {"workflow_id": wf.id, "force": bool(force)}},
            "confirm_token": token, "workflow_id": wf.id}


@tool("run_job", "立即触发一次工作流。", {"type": "object", "properties": {"workflow": {"type": "string"}},
                                      "required": ["workflow"]}, confirm=True, min_role="engineer")
def t_run_job(db: Session, user, session_id: int, workflow=""):
    wf = _find_wf(db, workflow)
    if not wf:
        return {"summary": f"工作流不存在: {workflow}", "error": True}
    token = _secrets.token_hex(16)
    return {"summary": f"是否立即触发 [{wf.name}]？",
            "card": {"type": "confirm", "action": "run_workflow", "title": f"触发 {wf.name}",
                     "display": {"工作流": wf.name, "当前调度": wf.schedule_cron or "手动"},
                     "payload": {"workflow_id": wf.id}},
            "confirm_token": token}


@tool("pause_job", "暂停工作流调度。", {"type": "object", "properties": {"workflow": {"type": "string"}},
                                       "required": ["workflow"]}, confirm=True, min_role="engineer")
def t_pause_job(db: Session, user, session_id: int, workflow=""):
    wf = _find_wf(db, workflow)
    if not wf:
        return {"summary": f"工作流不存在: {workflow}", "error": True}
    token = _secrets.token_hex(16)
    return {"summary": f"是否暂停 [{wf.name}] 的调度？",
            "card": {"type": "confirm", "action": "pause_workflow", "title": f"暂停 {wf.name}",
                     "display": {"工作流": wf.name}, "payload": {"workflow_id": wf.id}},
            "confirm_token": token}


@tool("resume_job", "恢复工作流调度。", {"type": "object", "properties": {"workflow": {"type": "string"}},
                                        "required": ["workflow"]}, confirm=True, min_role="engineer")
def t_resume_job(db: Session, user, session_id: int, workflow=""):
    wf = _find_wf(db, workflow)
    if not wf:
        return {"summary": f"工作流不存在: {workflow}", "error": True}
    token = _secrets.token_hex(16)
    return {"summary": f"是否恢复 [{wf.name}] 的调度？",
            "card": {"type": "confirm", "action": "resume_workflow", "title": f"恢复 {wf.name}",
                     "display": {"工作流": wf.name}, "payload": {"workflow_id": wf.id}},
            "confirm_token": token}


@tool("rerun_job", "重跑工作流最近一个失败实例（无失败实例则重跑最近实例）。",
      {"type": "object", "properties": {"workflow": {"type": "string"}}, "required": ["workflow"]},
      confirm=True, min_role="engineer")
def t_rerun_job(db: Session, user, session_id: int, workflow=""):
    wf = _find_wf(db, workflow)
    if not wf:
        return {"summary": f"工作流不存在: {workflow}", "error": True}
    inst = (db.query(TaskInstance).filter(TaskInstance.workflow_id == wf.id)
              .order_by(TaskInstance.id.desc()).first())
    if not inst:
        return {"summary": f"[{wf.name}] 还没有运行实例。", "error": True}
    token = _secrets.token_hex(16)
    return {"summary": f"是否重跑 [{wf.name}] 的实例 #{inst.id}（当前 {inst.status}）？",
            "card": {"type": "confirm", "action": "rerun_instance",
                     "title": f"重跑 {wf.name} #{inst.id}",
                     "display": {"实例": f"#{inst.id}", "状态": inst.status},
                     "payload": {"instance_id": inst.id}},
            "confirm_token": token}


@tool("publish_api", "把一条 SELECT 查询发布为数据服务 API（草稿），确认后生效。",
      {"type": "object", "properties": {
          "name": {"type": "string"}, "datasource": {"type": "string"},
          "sql_template": {"type": "string"}},
       "required": ["name", "sql_template"]}, confirm=True, min_role="engineer")
def t_publish_api(db: Session, user, session_id: int, name="", datasource="", sql_template=""):
    from .apigw_service import check_api_sql
    ds = _get_ds(db, datasource)
    if not ds:
        return {"summary": f"数据源不存在: {datasource}", "error": True}
    ok, msg = check_api_sql(sql_template, sqlguard.dialect_of(ds.type))
    if not ok:
        return {"summary": f"SQL 校验失败: {msg}", "error": True}
    code = re.sub(r"[^a-z0-9_]", "_", (name or "api").lower())[:48] or f"api_{_secrets.token_hex(4)}"
    if db.query(ApiDef).filter(ApiDef.code == code).first():
        code = f"{code}_{_secrets.token_hex(3)}"
    api = ApiDef(code=code, name=name or code, datasource_id=ds.id,
                 sql_template=sql_template, params=_extract_params(sql_template),
                 status="draft", owner_id=user.id)
    db.add(api)
    db.commit()
    token = _secrets.token_hex(16)
    return {"summary": f"已创建 API 草稿 [{code}]，确认后发布生效。",
            "card": {"type": "confirm", "action": "publish_api",
                     "title": f"发布 API {code}",
                     "display": {"编码": code, "数据源": ds.name, "参数": _param_names(api.params) or "无"},
                     "payload": {"api_id": api.id}},
            "confirm_token": token, "api_id": api.id}


def _param_names(params):
    return "、".join(p["name"] for p in params or [])


def _extract_params(sql: str):
    """提取 :param 绑定参数（忽略 :: 类型转换，如 PostgreSQL/Doris 的 NOW()::date）。"""
    params = []
    for m in dict.fromkeys(re.findall(r"(?<!:):([a-zA-Z_]\w*)", sql or "")):
        params.append({"name": m, "type": "string", "required": False, "default": "", "validation": ""})
    return params


@tool("get_instance_detail", "查看调度实例详情（各节点状态与日志尾部），用于失败诊断。",
      {"type": "object", "properties": {"instance_id": {"type": "integer"}},
       "required": ["instance_id"]})
def t_get_instance_detail(db: Session, user, session_id: int, instance_id: int = 0):
    inst = db.get(TaskInstance, int(instance_id or 0))
    if not inst:
        return {"summary": f"实例 #{instance_id} 不存在", "error": True}
    runs = (db.query(NodeRun).filter(NodeRun.instance_id == inst.id)
              .order_by(NodeRun.id).all())
    nodes = [{"name": r.node_name, "type": r.node_type, "status": r.status,
              "duration_ms": r.duration_ms,
              "log_tail": (r.log or "")[-800:]} for r in runs]
    card = {"type": "instance", "instance_id": inst.id, "workflow": inst.workflow_name,
            "status": inst.status, "trigger_type": inst.trigger_type,
            "error": (inst.error or "")[:500],
            "nodes": [{"name": n["name"], "status": n["status"],
                       "duration_ms": n["duration_ms"]} for n in nodes]}
    if inst.status == "failed":
        bad = next((n for n in nodes if n["status"] == "failed"), None)
        hint = ""
        if bad:
            tail = (bad["log_tail"] or "")[-400:]
            if "no such table" in tail:
                hint = "疑似目标表缺失，可先检查上游任务是否成功。"
            elif "syntax error" in tail or "ParseError" in tail:
                hint = "疑似 SQL 语法问题，可在数据开发页编辑节点 SQL。"
            elif "Timeout" in tail or "timeout" in tail:
                hint = "疑似执行超时，可检查数据量或超时配置后重跑。"
        return {"summary": (f"实例 #{inst.id} [{inst.workflow_name}] 状态 {inst.status}。"
                            + (f"失败节点: {bad['name']}。{hint}" if bad else inst.error[:200])),
                "card": card, "nodes_detail": nodes}
    return {"summary": f"实例 #{inst.id} [{inst.workflow_name}] 状态 {inst.status}，共 {len(nodes)} 个节点。",
            "card": card, "nodes_detail": nodes}


@tool("monitor_overview", "查看数据监控概览：规则数、近24h检查/失败、异常规则列表。",
      {"type": "object", "properties": {}})
def t_monitor_overview(db: Session, user, session_id: int):
    import datetime as _dt
    from sqlalchemy import func as _func
    since = _dt.datetime.now() - _dt.timedelta(hours=24)
    rules_total = db.query(_func.count(MonitorRule.id)).scalar() or 0
    failing = (db.query(MonitorRule)
                 .filter(MonitorRule.enabled == True,  # noqa: E712
                         MonitorRule.last_status.in_(["failed", "error"]))
                 .all())
    checks_24h = db.query(_func.count(MonitorCheck.id)).filter(
        MonitorCheck.ts >= since).scalar() or 0
    failed_24h = db.query(_func.count(MonitorCheck.id)).filter(
        MonitorCheck.ts >= since, MonitorCheck.status == "failed").scalar() or 0
    out = {"rules_total": rules_total, "checks_24h": checks_24h, "failed_24h": failed_24h,
           "failing": [{"id": r.id, "name": r.name, "type": r.rule_type,
                        "message": (r.last_message or "")[:120]} for r in failing]}
    if not rules_total:
        return {"summary": "平台还没有配置监控规则。可在【数据监控告警】页面创建（支持行数波动/阈值/空值率/唯一性/延迟/自定义SQL/任务时长 7 类）。",
                "card": {"type": "text"}}
    lines = [f"共 {rules_total} 条规则，近24h检查 {checks_24h} 次、失败 {failed_24h} 次。"]
    if failing:
        lines.append("异常规则：" + "；".join(
            f"{f['name']}（{f['message']}）" for f in out["failing"][:5]))
        return {"summary": "\n".join(lines), "card": {"type": "monitor", **out}}
    return {"summary": "\n".join(lines) + " 全部正常。", "card": {"type": "monitor", **out}}


@tool("run_monitor_check", "立即执行一次指定数据监控规则的检查。",
      {"type": "object", "properties": {"rule_name": {"type": "string"}},
       "required": ["rule_name"]}, min_role="engineer")
def t_run_monitor_check(db: Session, user, session_id: int, rule_name=""):
    rule = db.query(MonitorRule).filter(MonitorRule.name == rule_name).first()
    if not rule:
        names = "、".join(r.name for r in db.query(MonitorRule).limit(10))
        return {"summary": f"监控规则不存在: {rule_name}。现有规则: {names or '（无）'}", "error": True}
    from . import monitor_service
    check = monitor_service.check_rule(db, rule)
    label = {"passed": "✅ 通过", "failed": "❌ 失败", "error": "⚠️ 异常"}[check.status]
    return {"summary": f"[{label}] {rule.name}：{check.metric}"
                       + (f" —— {check.message}" if check.message and check.status != "passed" else ""),
            "card": {"type": "monitor_check", "rule": rule.name, "status": check.status,
                     "metric": check.metric, "message": check.message}}


def _find_wf(db: Session, name_or_id) -> Optional[Workflow]:
    if isinstance(name_or_id, int) or (isinstance(name_or_id, str) and name_or_id.isdigit()):
        wf = db.get(Workflow, int(name_or_id))
        if wf:
            return wf
    if name_or_id:
        return db.query(Workflow).filter(Workflow.name == name_or_id).first()
    return None


def _find_sync_job(db: Session, name_or_id) -> Optional[SyncJob]:
    if isinstance(name_or_id, int) or (isinstance(name_or_id, str) and name_or_id.isdigit()):
        job = db.get(SyncJob, int(name_or_id))
        if job:
            return job
    if name_or_id:
        return db.query(SyncJob).filter(SyncJob.name == name_or_id).first()
    return None


def _job_manage_error(db: Session, user, job: SyncJob) -> Optional[dict]:
    from ..deps import can_manage
    if not can_manage(user, job.owner_id):
        return {"summary": "无权管理该同步任务（仅 Owner 或管理员）", "error": True}
    return None


@tool("offline_sync_job", "下线已发布的同步任务：停止其调度工作流，任务回到 offline，可再修改/删除/回滚。需确认。",
      {"type": "object", "properties": {"job_name": {"type": "string"}},
       "required": ["job_name"]}, confirm=True, min_role="engineer")
def t_offline_sync_job(db: Session, user, session_id: int, job_name=""):
    job = _find_sync_job(db, job_name)
    if not job:
        names = "、".join(j.name for j in db.query(SyncJob).limit(10))
        return {"summary": f"同步任务不存在: {job_name}。现有: {names or '（无）'}", "error": True}
    denied = _job_manage_error(db, user, job)
    if denied:
        return denied
    if job.status != "published":
        return {"summary": f"任务 [{job.name}] 当前状态 {job.status}，无需下线。", "error": True}
    token = _secrets.token_hex(16)
    return {"summary": f"准备下线 [{job.name}]：其调度工作流将停用，下次运行不会触发。请确认。",
            "card": {"type": "confirm", "action": "offline_sync_job",
                     "title": f"下线同步任务 {job.name}",
                     "display": {"任务": f"{job.name} #{job.id}",
                                 "源": job.source_table, "目标": job.target_table,
                                 "当前状态": job.status},
                     "payload": {"job_id": job.id}},
            "confirm_token": token, "job_id": job.id}


@tool("delete_sync_job", "删除同步任务（仅 draft/offline）：清理版本/血缘；无实例的伴随工作流一并删除。需确认。",
      {"type": "object", "properties": {"job_name": {"type": "string"}},
       "required": ["job_name"]}, confirm=True, min_role="engineer")
def t_delete_sync_job(db: Session, user, session_id: int, job_name=""):
    job = _find_sync_job(db, job_name)
    if not job:
        return {"summary": f"同步任务不存在: {job_name}", "error": True}
    denied = _job_manage_error(db, user, job)
    if denied:
        return denied
    if job.status == "published":
        return {"summary": f"任务 [{job.name}] 已发布，请先下线（offline_sync_job）再删除。", "error": True}
    token = _secrets.token_hex(16)
    return {"summary": f"准备删除同步任务 [{job.name}]（状态 {job.status}）。此操作不可撤销，请确认。",
            "card": {"type": "confirm", "action": "delete_sync_job",
                     "title": f"删除同步任务 {job.name}",
                     "display": {"任务": f"{job.name} #{job.id}", "状态": job.status,
                                 "源": job.source_table, "目标": job.target_table},
                     "payload": {"job_id": job.id}},
            "confirm_token": token, "job_id": job.id}


@tool("rollback_sync_job", "把同步任务回滚到指定历史版本（仅 draft/offline；已发布需先下线）。",
      {"type": "object", "properties": {
          "job_name": {"type": "string"}, "version": {"type": "integer"}},
       "required": ["job_name", "version"]}, confirm=True, min_role="engineer")
def t_rollback_sync_job(db: Session, user, session_id: int, job_name="", version=0):
    job = _find_sync_job(db, job_name)
    if not job:
        return {"summary": f"同步任务不存在: {job_name}", "error": True}
    denied = _job_manage_error(db, user, job)
    if denied:
        return denied
    if job.status == "published":
        return {"summary": f"任务 [{job.name}] 已发布，请先下线再回滚。", "error": True}
    ver = (db.query(SyncJobVersion)
             .filter(SyncJobVersion.job_id == job.id,
                     SyncJobVersion.version == int(version or 0))
             .first())
    if not ver:
        versions = [v.version for v in db.query(SyncJobVersion)
                    .filter(SyncJobVersion.job_id == job.id)
                    .order_by(SyncJobVersion.version.desc()).limit(10)]
        return {"summary": f"版本 v{version} 不存在。可选版本: {versions or '（无）'}", "error": True}
    token = _secrets.token_hex(16)
    return {"summary": f"准备把 [{job.name}] 回滚到 v{ver.version}（当前 v{job.current_version}）。请确认。",
            "card": {"type": "confirm", "action": "rollback_sync_job",
                     "title": f"回滚同步任务 {job.name}",
                     "display": {"任务": f"{job.name} #{job.id}",
                                 "目标版本": f"v{ver.version}",
                                 "当前版本": f"v{job.current_version}",
                                 "操作人": ver.created_by},
                     "payload": {"job_id": job.id, "version": ver.version}},
            "confirm_token": token, "job_id": job.id}


@tool("rerun_node", "重跑某个调度实例中的单个节点（失败重试场景）。需确认。",
      {"type": "object", "properties": {
          "instance_id": {"type": "integer"}, "node": {"type": "string", "description": "节点名"}},
       "required": ["instance_id", "node"]}, confirm=True, min_role="engineer")
def t_rerun_node(db: Session, user, session_id: int, instance_id=0, node=""):
    inst = db.get(TaskInstance, int(instance_id or 0))
    if not inst:
        return {"summary": f"实例 #{instance_id} 不存在", "error": True}
    wf = db.get(Workflow, inst.workflow_id)
    if not wf:
        return {"summary": f"实例 #{inst.id} 对应工作流已删除", "error": True}
    denied = _wf_manage_error(db, user, wf)
    if denied:
        return denied
    run = (db.query(NodeRun).filter(NodeRun.instance_id == inst.id,
                                    NodeRun.node_name == node)
             .order_by(NodeRun.id.desc()).first())
    if not run:
        names = [r.node_name for r in db.query(NodeRun)
                 .filter(NodeRun.instance_id == inst.id).all()]
        return {"summary": f"实例 #{inst.id} 中未找到节点 {node}。节点: {'、'.join(names) or '（无）'}",
                "error": True}
    if run.status == "running":
        return {"summary": f"节点 {node} 正在运行，请等待结束后再重跑。", "error": True}
    token = _secrets.token_hex(16)
    return {"summary": f"准备重跑实例 #{inst.id} 的节点 [{node}]（当前 {run.status}）。请确认。",
            "card": {"type": "confirm", "action": "rerun_node",
                     "title": f"重跑节点 {node}",
                     "display": {"实例": f"#{inst.id}", "工作流": wf.name,
                                 "节点": node, "当前状态": run.status},
                     "payload": {"run_id": run.id}},
            "confirm_token": token}


@tool("compare_data", "比对同步任务的源/目标数据是否一致（sample=抽样差集；chunk=按合并键/增量列分块全量计数，键列需数值型）。抽样行不含脱敏，需 engineer 角色。",
      {"type": "object", "properties": {
          "job_name": {"type": "string", "description": "同步任务名（或任务 id）"},
          "mode": {"type": "string", "enum": ["sample", "chunk"]},
          "sample_rows": {"type": "integer"}},
       "required": ["job_name"]}, min_role="engineer")
def t_compare_data(db: Session, user, session_id: int, job_name="", mode="sample", sample_rows=200):
    job = _find_sync_job(db, job_name)
    if not job:
        names = "、".join(j.name for j in db.query(SyncJob).limit(10))
        return {"summary": f"同步任务不存在: {job_name}。现有: {names or '（无）'}", "error": True}
    try:
        rep = integ_service.compare_impl(db, job, sample_rows=int(sample_rows or 200), mode=mode)
    except ValueError as e:
        return {"summary": f"比对失败: {e}", "error": True}
    s = rep["sample"]
    lines = [f"源 {rep['source']['rows']} 行 / 目标 {rep['target']['rows']} 行（差 {rep['row_diff']}）。"
             f"抽样 {s['rows']} 行：仅源有 {s['only_in_source']}、仅目标有 {s['only_in_target']}。"]
    if rep.get("chunk_diffs") is not None:
        lines.append(f"分块校验：{rep['chunks_ok']}/{rep['chunks_total']} 块一致"
                     + (f"，差异区间 {rep['chunk_diffs'][:3]}" if rep["chunk_diffs"] else ""))
    lines.append("✅ 源目一致" if rep["consistent"] else "⚠️ 存在差异")
    return {"summary": "\n".join(lines),
            "card": {"type": "compare", "report": rep}}


@tool("job_trend", "查询同步任务最近的运行趋势（状态/写入行数/耗时），用于判断断流或性能退化。",
      {"type": "object", "properties": {
          "job_name": {"type": "string", "description": "同步任务名（或任务 id）"},
          "limit": {"type": "integer", "description": "最近几次，默认 10"}},
       "required": ["job_name"]}, min_role="viewer")
def t_job_trend(db: Session, user, session_id: int, job_name="", limit=10):
    job = _find_sync_job(db, job_name)
    if not job:
        names = "、".join(j.name for j in db.query(SyncJob).limit(10))
        return {"summary": f"同步任务不存在: {job_name}。现有: {names or '（无）'}", "error": True}
    wf = db.query(Workflow).filter(Workflow.sync_job_id == job.id).first()
    if not wf:
        return {"summary": f"任务 [{job.name}] 尚未发布上线，无运行记录。", "error": True}
    items = integ_service.job_trend_items(db, wf, limit=int(limit or 10))
    if not items:
        return {"summary": f"任务 [{job.name}] 还没有运行实例。", "card": {"type": "text"}}
    halt = [t for t in items if t["rows_written"] == 0]
    lines = [f"最近 {len(items)} 次运行：" + "；".join(
        f"#{t['instance_id']} {t['status']}({t['rows_written'] if t['rows_written'] >= 0 else '?'}行)"
        for t in items[-5:])]
    if halt:
        lines.append(f"⚠️ 发现 {len(halt)} 次写入 0 行，疑似源端断流——建议在监控告警页配置 sync_halt 断流规则。")
    ok_rows = [t["rows_written"] for t in items if t["rows_written"] > 0]
    if ok_rows:
        lines.append(f"写入行数范围 {min(ok_rows)}~{max(ok_rows)}。")
    return {"summary": "\n".join(lines),
            "card": {"type": "trend", "items": items}}


@tool("list_asset_changes", "查询资产变更自动巡检记录（表增删/字段增删改/行数变化），可按数据源过滤。",
      {"type": "object", "properties": {
          "datasource": {"type": "string", "description": "数据源名（可选）"},
          "change_type": {"type": "string", "description": "可选：table_added/table_removed/column_added/column_removed/column_altered/comment_changed/row_count_changed"},
          "limit": {"type": "integer"}}},
      min_role="viewer")
def t_list_asset_changes(db: Session, user, session_id: int, datasource="", change_type="", limit=15):
    from ..models import MetaChange, DataSource as _DS
    q = db.query(MetaChange)
    if datasource:
        ds = db.query(_DS).filter(_DS.name == datasource).first()
        if not ds:
            return {"summary": f"数据源不存在: {datasource}", "error": True}
        q = q.filter(MetaChange.datasource_id == ds.id)
    if change_type:
        q = q.filter(MetaChange.change_type == change_type)
    rows = q.order_by(MetaChange.detected_at.desc(), MetaChange.id.desc()).limit(max(1, min(limit or 15, 50))).all()
    if not rows:
        return {"summary": "巡检暂未发现变更记录（采集时自动对比上次快照生成）。", "card": {"type": "text"}}
    ds_names = {d.id: d.name for d in db.query(_DS).all()}
    lines = [f"· [{c.change_type}] {ds_names.get(c.datasource_id, '?')}.{c.table_name}"
             for c in rows]
    danger = sum(1 for c in rows if c.change_type in ("table_removed", "column_removed", "column_altered"))
    head = f"最近 {len(rows)} 条变更" + (f"（含 {danger} 条危险结构变更）" if danger else "") + "："
    return {"summary": head + "\n" + "\n".join(lines), "card": {"type": "text"}}


@tool("reset_target_table", "重置同步任务的目标表（清空数据，下次同步重新全量、重建增量断点）。破坏性操作，需用户确认。",
      {"type": "object", "properties": {
          "job_name": {"type": "string", "description": "同步任务名（或任务 id）"},
          "drop": {"type": "boolean", "description": "true=连表结构一起删（列映射变更后用）"}},
       "required": ["job_name"]},
      confirm=True, min_role="engineer")
def t_reset_target_table(db: Session, user, session_id: int, job_name="", drop=False):
    job = _find_sync_job(db, job_name)
    if not job:
        names = "、".join(j.name for j in db.query(SyncJob).limit(10))
        return {"summary": f"同步任务不存在: {job_name}。现有: {names or '（无）'}", "error": True}
    from ..deps import ensure_can_manage
    ensure_can_manage(user, job.owner_id, "该任务")  # 破坏性操作：与路由同款属主校验
    if not job.target_table:
        return {"summary": "任务无目标表，无需重置。", "error": True}
    token = _secrets.token_hex(16)
    return {"summary": (f"准备重置 [{job.name}] 的目标表 {job.target_table}"
                        f"（{'连表结构删除' if drop else '仅清空数据'}），下次同步将重新全量。请确认。"),
            "card": {"type": "confirm", "action": "reset_target_table",
                     "title": f"重置目标表：{job.target_table}",
                     "display": {"任务": job.name, "目标表": job.target_table,
                                 "方式": "DROP（重建）" if drop else "TRUNCATE（保留结构）"},
                     "payload": {"job_id": job.id, "drop": bool(drop)}},
            "confirm_token": token, "job_id": job.id}


@tool("create_monitor_rule", "创建数据监控规则（8 类：行数波动/阈值/空值率/唯一性/延迟/自定义SQL/任务时长/同步断流）。返回确认卡片，需用户确认后创建。",
      {"type": "object", "properties": {
          "name": {"type": "string"}, "rule_type": {"type": "string",
                                                    "enum": ["row_count_fluctuation", "row_count_threshold",
                                                             "null_rate", "unique_check", "freshness",
                                                             "sql_check", "task_duration", "sync_halt"]},
          "datasource": {"type": "string", "description": "数据源名（task_duration/sync_halt 不需要）"},
          "table_name": {"type": "string"}, "column_name": {"type": "string"},
          "params": {"type": "object", "description": "规则参数，如 {pct:30}/{min,max}/{hours}/{sql}/{workflow_name,max_minutes}/{workflow_name,min_rows}"},
          "cron": {"type": "string", "description": "检查调度，如 0 6 * * *"},
          "severity": {"type": "string", "enum": ["warning", "critical"]}},
       "required": ["name", "rule_type"]},
      confirm=True, min_role="engineer")
def t_create_monitor_rule(db: Session, user, session_id: int, name="", rule_type="",
                          datasource="", table_name="", column_name="", params=None,
                          cron="0 6 * * *", severity="warning"):
    from . import monitor_service
    from ..models import MonitorRule
    if rule_type not in monitor_service.RULE_TYPES:
        return {"summary": f"未知规则类型: {rule_type}。支持: {'、'.join(monitor_service.RULE_TYPES)}", "error": True}
    if db.query(MonitorRule).filter(MonitorRule.name == name).first():
        return {"summary": f"规则名已存在: {name}", "error": True}
    ds_name = ""
    if rule_type not in ("task_duration", "sync_halt"):
        ds = _get_ds(db, datasource)
        if not ds:
            return {"summary": f"数据源不存在: {datasource}。现有: " +
                               "、".join(d.name for d in db.query(DataSource).all()), "error": True}
        ds_name = ds.name
    if cron:
        ok, msg = sched_service.validate_cron(cron)
        if not ok:
            return {"summary": msg, "error": True}
    token = _secrets.token_hex(16)
    payload = {"name": name, "rule_type": rule_type,
               "datasource_id": 0 if rule_type in ("task_duration", "sync_halt") else -1,
               "datasource_name": ds_name, "table_name": table_name or "",
               "column_name": column_name or "", "params": params or {},
               "cron": cron or "0 6 * * *", "severity": severity or "warning"}
    return {"summary": (f"准备创建监控规则 [{name}]（{rule_type}，调度 {payload['cron']}）。请确认。"),
            "card": {"type": "confirm", "action": "create_monitor_rule",
                     "title": f"监控规则 {name}",
                     "display": {"类型": rule_type, "对象": ds_name + (f".{table_name}" if table_name else "") or "—",
                                 "调度": payload["cron"], "严重度": payload["severity"]},
                     "payload": payload},
            "confirm_token": token}


TOOL_MAP = {t["name"]: t for t in TOOLS}


# ---------------------------------------------------------------- 确认执行器

def execute_confirmation(db: Session, user, action: str, payload: dict) -> dict:
    if action == "publish_sync_job":
        job = db.get(SyncJob, payload["job_id"])
        if not job:
            return {"summary": "任务不存在", "error": True}
        wf = integ_service.publish_job(db, job, user, cron=payload.get("cron", ""))
        return {"summary": f"✅ 同步任务 [{job.name}] 已上线，工作流 [{wf.name}] 已注册调度。",
                "card": {"type": "job_link", "workflow_id": wf.id, "job_id": job.id}}
    if action == "publish_etl_job":
        wf = db.get(Workflow, payload["workflow_id"])
        if not wf:
            return {"summary": "工作流不存在", "error": True}
        wf.enabled = True
        wf.schedule_cron = payload.get("cron", "")
        db.commit()
        sched_service.apply_schedule(db, wf)
        return {"summary": f"✅ ETL 工作流 [{wf.name}] 已上线" +
                           (f"，调度 {wf.schedule_cron}" if wf.schedule_cron else "（手动触发）") + "。",
                "card": {"type": "job_link", "workflow_id": wf.id}}
    if action == "publish_workflow":
        wf = db.get(Workflow, payload["workflow_id"])
        if not wf:
            return {"summary": "工作流不存在", "error": True}
        try:
            workflow_authoring.publish_draft(db, user, wf, cron=payload.get("cron", ""))
        except ValueError as e:
            return {"summary": f"发布失败: {e}", "error": True}
        node_count = db.query(WorkflowNode).filter(
            WorkflowNode.workflow_id == wf.id).count()
        return {"summary": f"✅ 工作流 [{wf.name}] 已上线，{node_count} 个节点" +
                           (f"，调度 {wf.schedule_cron}。" if wf.schedule_cron else "（手动触发）。"),
                "card": {"type": "job_link", "workflow_id": wf.id}}
    if action == "update_workflow":
        wf = db.get(Workflow, payload["workflow_id"])
        if not wf:
            return {"summary": "工作流不存在或已删除", "error": True}
        pending = payload.get("_pending") or {}
        spec = (pending.get("spec") or {}) if isinstance(pending, dict) else {}
        if not spec:
            return {"summary": "修改内容已失效，请重新发起修改。", "error": True}
        try:
            result = workflow_authoring.apply_update(db, user, wf, spec)
        except ValueError as e:
            return {"summary": f"修改失败: {e}", "error": True}
        return {"summary": (f"✅ 工作流 [{result['name']}] 已更新，"
                            f"当前 {result['node_count']} 个节点。"),
                "card": {"type": "job_link", "workflow_id": wf.id}}
    if action == "delete_workflow":
        wf = db.get(Workflow, payload["workflow_id"])
        if not wf:
            return {"summary": "工作流不存在或已删除", "error": True}
        name = wf.name
        try:
            result = workflow_authoring.delete_workflow_impl(
                db, user, wf, force=bool(payload.get("force")))
        except ValueError as e:
            return {"summary": f"删除失败: {e}", "error": True}
        return {"summary": (f"🗑 工作流 [{name}] 已删除"
                            + (f"，连同 {result['deleted_instances']} 条实例。" if result["deleted_instances"]
                               else "。"))}
    if action == "offline_sync_job":
        job = db.get(SyncJob, payload["job_id"])
        if not job:
            return {"summary": "任务不存在", "error": True}
        _denied = _job_manage_error(db, user, job)
        if _denied:
            return _denied
        integ_service.offline_job(db, job)
        return {"summary": f"⏸ 同步任务 [{job.name}] 已下线，调度工作流已停用。"}
    if action == "delete_sync_job":
        job = db.get(SyncJob, payload["job_id"])
        if not job:
            return {"summary": "任务不存在", "error": True}
        _denied = _job_manage_error(db, user, job)
        if _denied:
            return _denied
        try:
            result = integ_service.delete_job(db, job)
        except ValueError as e:
            return {"summary": f"删除失败: {e}", "error": True}
        return {"summary": f"🗑 同步任务 [{result['name']}] 已删除。",
                "card": {"type": "text"}}
    if action == "rollback_sync_job":
        job = db.get(SyncJob, payload["job_id"])
        if not job:
            return {"summary": "任务不存在", "error": True}
        _denied = _job_manage_error(db, user, job)
        if _denied:
            return _denied
        try:
            result = integ_service.rollback_job(db, job, int(payload.get("version") or 0))
        except ValueError as e:
            return {"summary": f"回滚失败: {e}", "error": True}
        return {"summary": f"✅ 同步任务 [{job.name}] 已回滚到 v{result['version']}。"}
    if action == "rerun_node":
        run = db.get(NodeRun, payload["run_id"])
        if not run:
            return {"summary": "节点运行记录不存在", "error": True}
        inst = db.get(TaskInstance, run.instance_id)
        wf = db.get(Workflow, inst.workflow_id) if inst else None
        if not wf:
            return {"summary": "实例或工作流不存在", "error": True}
        _denied = _wf_manage_error(db, user, wf)
        if _denied:
            return _denied
        try:
            sched_service.rerun_node(db, run.id)
        except ValueError as e:
            return {"summary": f"重跑失败: {e}", "error": True}
        return {"summary": f"✅ 实例 #{inst.id} 的节点 [{run.node_name}] 已重新提交执行。"}
    if action == "run_workflow":
        wf = db.get(Workflow, payload["workflow_id"])
        inst = sched_service.trigger_workflow(db, wf, "manual", wait_on_deps=True,
                                              triggered_by=f"ai:{user.username}")
        return {"summary": f"✅ 已触发 [{wf.name}]，实例 #{inst.id} 执行中。",
                "card": {"type": "instance_link", "instance_id": inst.id}}
    if action == "pause_workflow":
        wf = db.get(Workflow, payload["workflow_id"])
        wf.enabled = False
        db.commit()
        sched_service.apply_schedule(db, wf)
        return {"summary": f"⏸ [{wf.name}] 调度已暂停。"}
    if action == "resume_workflow":
        wf = db.get(Workflow, payload["workflow_id"])
        wf.enabled = True
        db.commit()
        sched_service.apply_schedule(db, wf)
        return {"summary": f"▶ [{wf.name}] 调度已恢复。"}
    if action == "rerun_instance":
        inst = db.get(TaskInstance, payload["instance_id"])
        sched_service.rerun_instance(db, inst, only_failed=(inst.status == "failed"))
        return {"summary": f"✅ 实例 #{inst.id} 已重新提交执行。"}
    if action == "publish_api":
        api = db.get(ApiDef, payload["api_id"])
        api.status = "published"
        db.commit()
        return {"summary": f"✅ API [{api.code}] 已发布。调用方式见数据服务页面。",
                "card": {"type": "api_link", "api_id": api.id, "code": api.code}}
    if action == "reset_target_table":
        job = db.get(SyncJob, payload["job_id"])
        if not job:
            return {"summary": "任务不存在", "error": True}
        try:
            result = integ_service.reset_target_impl(db, job, drop=bool(payload.get("drop")))
        except ValueError as e:
            return {"summary": f"重置失败: {e}", "error": True}
        return {"summary": (f"✅ [{job.name}] 目标表 {result['table']} 已重置（{result['mode']}），"
                            "下次同步将重新全量、重建增量断点。")}
    if action == "create_monitor_rule":
        from . import monitor_service
        from ..models import MonitorRule, DataSource as _DS
        p = payload or {}
        if p.get("rule_type") not in monitor_service.RULE_TYPES:
            return {"summary": f"未知规则类型: {p.get('rule_type')}", "error": True}
        ds_id = 0
        if p.get("rule_type") not in ("task_duration", "sync_halt"):
            ds = db.query(_DS).filter(_DS.name == p.get("datasource_name", "")).first()
            if not ds:
                return {"summary": f"数据源不存在: {p.get('datasource_name')}", "error": True}
            ds_id = ds.id
        if db.query(MonitorRule).filter(MonitorRule.name == p.get("name")).first():
            return {"summary": f"规则名已存在: {p.get('name')}", "error": True}
        rule = MonitorRule(name=p["name"], rule_type=p["rule_type"], datasource_id=ds_id,
                           table_name=p.get("table_name", ""), column_name=p.get("column_name", ""),
                           params=p.get("params") or {}, cron=p.get("cron") or "0 6 * * *",
                           severity=p.get("severity") or "warning", enabled=True,
                           group_name="AI 助手", mute_hours=24, owner_id=user.id)
        db.add(rule)
        db.commit()
        monitor_service.apply_schedule(db, rule)
        return {"summary": (f"✅ 监控规则 [{rule.name}] 已创建并注册调度 {rule.cron}。"
                            "可在数据监控告警页调整阈值/静默窗口。"),
                "card": {"type": "job_link", "workflow_id": 0, "monitor_rule_id": rule.id}}
    return {"summary": f"未知确认动作: {action}", "error": True}


# ---------------------------------------------------------------- RAG 注入

PAGE_HINTS = {
    "/integration": "用户正在【数据集成】页面，可引导使用 create_sync_job 创建同步任务。",
    "/workflows": "用户正在【工作流开发】页面：可用 create_workflow 编排多节点 DAG、update_workflow 修改节点、get_workflow 查看定义；单节点 ETL 也可用 create_etl_job。",
    "/ops": "用户正在【调度运维】页面，可用 get_instance_detail 诊断实例、用 run/pause/resume/rerun_job 运维。",
    "/monitoring": "用户正在【数据监控告警】页面，可用 monitor_overview 查看异常规则、run_monitor_check 触发检查、create_monitor_rule 创建规则。",
    "/assets": "用户正在【数据资产地图】页面，可用 search_metadata/get_table_schema 探查表与血缘。",
    "/query": "用户正在【数据查询】页面，可用 query_data 帮其写并执行只读查询。",
    "/apis": "用户正在【数据服务】页面，可用 publish_api 把查询发布为 API。",
    "/datasources": "用户正在【数据源管理】页面，新建数据源/采集元数据请在页面上操作，AI 可解释后续步骤。",
    "/chat": "用户在【智能问数】对话（平台全能力入口）：查数、建同步/ETL/多节点工作流、改工作流、同步生命周期、比对数据、查趋势断流、建监控规则、重置目标表等均可直接执行；变更类操作需确认卡。",
}


def _expand_with_glossary(base_toks: set, glossary):
    """②同义词进检索链：问题词元命中术语族（术语/同义词/定义）→ 整族并入。

    返回 (展开后的词元集合, 命中的术语列表)。纯代码实现，零部署依赖。
    """
    toks = set(base_toks)
    hits = []
    for g in glossary:
        fam = set(meta_service.tokenize(
            f"{g.term} {(g.synonyms or '').replace(',', ' ').replace('，', ' ')} {(g.definition or '')}"))
        if base_toks & fam:
            toks |= fam
            hits.append(g)
    return toks, hits


def build_context(db: Session, user, user_text: str, session_id: int, page: str = "") -> (str, dict):
    # 向量命中的相关性下限：真实 embedding 向量任意两文本余弦几乎恒 >0（无关文本 0.3~0.5），
    # 不设阈会术语/fewshot 恒命中，把不相关内容注入 prompt。词元精确命中（②）不受此限。
    VEC_HIT_FLOOR = 0.5
    ds_list = db.query(DataSource).all()
    ds_names = [d.name for d in ds_list]
    ds_map = {d.id: d.name for d in ds_list}
    tables = db.query(MetaTable).all()
    scored = []
    glossary = db.query(GlossaryTerm).limit(50).all()
    # 向量检索（③，见 docs/design/09）：配置了 embedder 才启用；问题向量与 meta_vec 余弦，
    # 与词元分融合（词元 0.4 + 余弦 0.6）。未配置/调用失败 → q_vec=None，行为与②词元版完全一致。
    emb = emb_mod.get_embedder()
    q_vec = meta_vec_service.embed_query(emb, user_text or "")
    t_vec = meta_vec_service.search(db, q_vec, "table", top_k=20) if q_vec else {}
    fs_vec = meta_vec_service.search(db, q_vec, "fewshot", top_k=5) if q_vec else {}
    g_vec = meta_vec_service.search(db, q_vec, "glossary", top_k=5) if q_vec else {}
    # 同义词展开（②）：问题词元命中任一术语族（术语/同义词/定义）→ 整族词元并入检索
    base_toks = set(meta_service.tokenize(user_text or ""))
    toks, hit_terms = _expand_with_glossary(base_toks, glossary)
    if g_vec:  # 语义命中术语：词面零重叠但语义强相关（cos ≥ 下限）的也并入族展开与命中注入
        g_by_id = {g.id: g for g in glossary}
        for gid, c in g_vec.items():
            g = g_by_id.get(gid)
            if g and c >= VEC_HIT_FLOOR and g not in hit_terms:
                hit_terms.append(g)
                toks |= set(meta_service.tokenize(
                    f"{g.term} {g.synonyms or ''} {g.definition or ''}"))
    for t in tables:
        t_tokens = set(meta_service.tokenize(t.name + " " + (t.comment or "") + " " + (t.manual_desc or "")))
        overlap = len(toks & t_tokens)
        # 词元分归一化（保序：ov/(1+ov) 单调）；表名被精确提及视为满分，不被语义波动稀释
        tok_score = 1.0 if (t.name or "").lower() in (user_text or "").lower() \
            else overlap / (1 + overlap)
        score = 0.4 * tok_score + 0.6 * t_vec.get(t.id, 0.0)
        scored.append((score, t))
    scored.sort(key=lambda x: -x[0])
    top = [t for s, t in scored if s > 0][:8] or [t for _, t in scored[:5]]
    schema_txt = []
    top_cols = {}
    for t in top:
        cols = (db.query(MetaColumn).filter(MetaColumn.table_id == t.id)
                  .order_by(MetaColumn.ordinal).limit(30).all())
        top_cols[t.id] = [{"name": c.name, "type": c.data_type,
                           "comment": c.comment or c.manual_desc} for c in cols]
        col_str = ", ".join(f"{c.name}({c.data_type})" for c in cols)
        schema_txt.append(f"- {ds_map.get(t.datasource_id, '?')}.{t.name}: {(t.comment or t.manual_desc or '')} 字段: {col_str}")
    gl_hits = "；".join(f"{g.term}={g.definition}" for g in hit_terms if g.definition)
    gl = "；".join(f"{g.term}={g.definition}" for g in glossary if g.definition)
    fewshots = db.query(FewShot).filter(FewShot.enabled == True).all()  # noqa: E712
    fs_scored = []
    for fs in fewshots:
        ov = len(toks & set(meta_service.tokenize(fs.question)))
        cos = fs_vec.get(fs.id, 0.0)
        score = 0.4 * (ov / (1 + ov)) + 0.6 * cos
        fs_scored.append((score, fs, ov, cos))
    fs_scored.sort(key=lambda x: -x[0])
    # 注入条件：词元命中（②行为不变）或语义强相关（cos ≥ 下限）
    fs_txt = "\n".join(f"Q: {fs.question}\nSQL: {fs.sql}"
                       for s, fs, ov, cos in fs_scored[:3] if ov > 0 or cos >= VEC_HIT_FLOOR)

    # 回溯最近 8 条 assistant：确认消息插在中间时，上一轮 SQL/意图/计划仍可用
    last_sql, last_intent, last_plan = "", None, None
    recent_msgs = (db.query(ChatMessage)
                     .filter(ChatMessage.session_id == session_id,
                             ChatMessage.role == "assistant")
                     .order_by(ChatMessage.id.desc()).limit(8).all())
    for m in recent_msgs:
        meta = m.meta or {}
        if not last_sql and meta.get("sql"):
            last_sql = meta["sql"]
        if last_intent is None and meta.get("intent"):
            last_intent = meta["intent"]
        if last_plan is None and meta.get("plan"):
            last_plan = meta["plan"]

    system = (
        "你是 DataPilot 数据平台的 AI 助手，可以操作：数据查询、元数据检索、创建数据同步任务(DataX)、"
        "创建/修改多节点工作流(SQL/DataX/Python DAG)、同步任务生命周期(发布/下线/回滚/删除)、"
        "调度运维(触发/暂停/恢复/重跑实例或单节点/诊断)、数据监控(查看/触发检查)、发布数据 API。\n"
        f"今天日期: {datetime.date.today().isoformat()}。当前用户: {user.username}（角色 {user.role}）。\n"
        + (f"用户当前所在页面: {PAGE_HINTS.get(page, page)}\n" if page else "")
        + f"平台数据源: {json.dumps(ds_names, ensure_ascii=False)}。\n"
        + "相关表元数据:\n" + ("\n".join(schema_txt) or "（暂无）") +
        ("\n命中术语(与问题相关,务必遵循其口径): " + gl_hits if gl_hits else "") +
        ("\n术语表: " + gl if gl else "") +
        ("\n参考样例:\n" + fs_txt if fs_txt else "") +
        "\n规则：\n"
        "1. 创建/修改任务类操作会先生成草稿或修改预览，用户确认后才生效；不要承诺未确认的变更。\n"
        "2. 查询只能只读 SQL；SQL 节点只允许 INSERT INTO 目标表 SELECT ...。\n"
        "3. 需要表结构时先调 get_table_schema，不要凭空猜测字段。\n"
        "4. 多节点工作流用 create_workflow：先解析节点清单；缺 SQL/数据源/目标表时，"
        "把所有缺失项一次性列给用户，不要逐个追问，也不要编造 SQL。用户给出的 SQL 必须原样传入并标 sql_origin=user；"
        "你生成的 SQL 标 sql_origin=ai。只有用户明确说「先建骨架/稍后补 SQL」时才传 allow_incomplete=true。"
        "整个工作流只生成一张确认卡。\n"
        "5. 修改工作流用 update_workflow：只改元数据可不传 nodes；改节点用 nodes 全量替换或 "
        "node_additions/node_updates/node_removals 增量修改。修改在确认后才写入。\n"
        "6. 已发布的同步任务不能直接覆盖；需要改配置时先 offline_sync_job 下线。\n"
        "7. 用中文回答，简洁、给出结论与下一步。")
    ctx = {"datasources": ds_names,
           "tables": [{"name": t.name, "ds_name": ds_map.get(t.datasource_id, ""),
                       "desc": (t.comment or "") + " " + (t.manual_desc or ""),
                       "columns": top_cols.get(t.id, [])} for t in tables],
           "glossary": [{"term": g.term, "synonyms": g.synonyms or "",
                         "definition": g.definition or ""} for g in glossary],
           "last_sql": last_sql,
           "last_intent": last_intent or {},
           "last_plan": last_plan or {}}
    return system, ctx


# ---------------------------------------------------------------- Agent Loop

def _attachment_rule_note(attachments) -> str:
    names = "、".join(a.name for a in attachments)
    return (f"\n\n（已收到附件：{names}。当前为离线规则引擎，无法解析附件内容；"
            "配置 AI_BASE_URL / AI_API_KEY 后可分析。）")


def _execute_tool_call(db: Session, user, session_id: int, tc,
                       confirm_state: dict) -> tuple[dict, Optional[dict]]:
    """执行一次工具调用；同一轮最多允许一个 confirm 工具。"""
    spec = TOOL_MAP.get(tc.name)
    if not spec:
        return {"summary": f"未知工具 {tc.name}", "error": True}, spec
    if spec["confirm"] and confirm_state.get("used"):
        return {"summary": "同一轮只支持一个写操作，请分开确认。", "error": True}, spec
    if not _tool_allowed(user, spec["min_role"]):
        return {"summary": f"权限不足：{tc.name} 需要 {spec['min_role']} 及以上角色",
                "error": True}, spec
    try:
        tool_out = spec["handler"](db, user, session_id, **(tc.arguments or {}))
    except Exception as e:
        tool_out = {"summary": f"工具执行异常: {e}", "error": True}
    _audit_ai(db, user, tc.name, tc.arguments, tool_out)
    if tool_out.get("confirm_token") and spec["confirm"]:
        confirm_state["used"] = True
        if not confirm_state.get("result"):
            confirm_state["result"] = tool_out
    # 延迟修改的完整 Spec 不进 LLM 工具结果（可能很大），只在消息 meta 里落库；
    # 否则会挤占 tool message 的 6000 字预算。
    pending = tool_out.get("pending")
    if pending:
        confirm_state["pending"] = pending
        tool_out = {k: v for k, v in tool_out.items() if k != "pending"}
    return tool_out, spec


def _can_direct_clause(clause: dict) -> bool:
    """规则单步可直接执行：无缺失槽位，且参数满足工具 Schema 的必填项。

    confirm 工具也可直接调用：它只会生成确认卡，不会越过 HITL 红线。
    """
    if not clause.get("tool") or clause.get("missing"):
        return False
    spec = TOOL_MAP.get(clause["tool"])
    if not spec:
        return False
    required = (spec.get("parameters") or {}).get("required") or []
    args = clause.get("arguments") or {}
    return all(k in args and args[k] not in (None, "") for k in required)


def _plan_reply(plan) -> str:
    lines = []
    for i, s in enumerate(plan.steps, 1):
        if s.status == "skipped":
            continue
        tag = "（等待确认）" if s.status == "waiting_confirm" else ""
        lines.append(f"{i}. {s.title}：{s.summary or ('失败' if s.error else '完成')}{tag}")
    return "\n".join(lines) or "计划已执行。"


def _plan_step_event(plan, step) -> dict:
    snapshot = chat_plan.public_plan(plan)
    return {"type": "plan_step", "step": chat_plan.step_snapshot(step),
            "plan_status": plan.status, "progress": snapshot["progress"]}


def chat_stream(db: Session, user, session_id: int, text: str, page: str = "",
                attachments: list = None):
    """流式 Agent Loop：逐段 yield 事件供 SSE 推送。

    事件类型：
    - {"type": "stage", "text": ...}       阶段提示（检索上下文 / 第N轮思考）
    - {"type": "intent", ...}              意图识别结果（primary/complexity/...）
    - {"type": "plan", "plan": ...}        多步执行计划
    - {"type": "plan_step", "step": ...}   计划步骤状态更新
    - {"type": "delta", "text": ...}       LLM 回复增量（仅流式 provider）
    - {"type": "tool_begin", "name", "step_id"?}  开始执行工具
    - {"type": "tool_end", "name", "summary", "error", "step_id"?} 工具执行完成
    - {"type": "done", ...}                最终结果（字段与 chat_once 返回值一致）
    """
    attachments = attachments or []
    att_meta = [{"id": a.id, "name": a.name, "type": kind_of(a.name, a.mime or ""),
                 "size": a.size, "url": f"/api/chat/attachments/{a.id}"} for a in attachments]
    start_user_msg = ChatMessage(session_id=session_id, role="user", content=text,
                                 meta=({"attachments": att_meta} if att_meta else None))
    db.add(start_user_msg)
    db.commit()

    # 附件注入：解析类用落库的 extract;纯文本读盘截断;图片转 base64 data URL 走 vision
    att_text = ""
    images = []
    for a in attachments:
        if (a.mime or "").startswith("image/") or kind_of(a.name, a.mime or "") == "image":
            try:
                raw = open(a.path, "rb").read()
                images.append(f"data:{a.mime or 'image/png'};base64,{base64.b64encode(raw).decode()}")
            except OSError:
                pass
            continue
        if a.extract:
            att_text += f"\n\n[用户附件 {a.name}]\n{a.extract[:200_000]}"
            continue
        try:
            raw = open(a.path, "rb").read()
        except OSError:
            continue
        content = raw[:200_000].decode("utf-8", errors="replace")
        note = "\n…（内容过长已截断）" if len(raw) > 200_000 else ""
        att_text += f"\n\n[用户附件 {a.name}]\n{content}{note}"

    # 附件文本总预算:防止多个大附件撑爆模型上下文
    if len(att_text) > 200_000:
        att_text = att_text[:200_000] + "\n\n…（附件内容总量过大,已截断;请分条发送或精简附件）"

    yield {"type": "stage", "text": "正在检索元数据、术语与样例…"}
    system, ctx = build_context(db, user, text, session_id, page=page)
    provider = llm_mod.get_llm()
    rule_mode = provider is None
    if rule_mode:
        provider = llm_mod.RuleLLM(lambda: ctx)
    provider_label = llm_mod.provider_name()

    intent = chat_intent.detect_intent(text, ctx)
    intent_pub = chat_intent.public_intent(intent)
    yield {"type": "intent", "intent": intent_pub, "provider": provider_label}

    history = (db.query(ChatMessage)
                 .filter(ChatMessage.session_id == session_id)
                 .order_by(ChatMessage.id.desc()).limit(20).all())
    history.reverse()
    messages = [{"role": "system", "content": system}]
    for m in history[:-1]:
        content = (m.content or "")[:4000]
        if m.role == "assistant" and m.meta and m.meta.get("plan"):
            steps = (m.meta.get("plan") or {}).get("steps") or []
            if steps:
                summary = "；".join(f"{s.get('title')}({s.get('status')})"
                                    for s in steps[:6])
                content += f"\n\n[上轮计划] {summary}"
        messages.append({"role": m.role, "content": content})
    if not rule_mode and intent.get("missing"):
        # nodes/workflow_spec 是规则模式兜底的粗粒度提示：LLM 模式下节点清单与
        # 改动内容由模型从原话中抽取，不能当作「确实缺失」强迫模型追问。
        llm_missing = [m for m in intent["missing"]
                       if m not in ("nodes", "workflow_spec")]
        if llm_missing:
            labels = {"table": "表名", "source_table": "源表", "target": "目标表",
                      "workflow": "工作流名", "rule": "规则名", "query": "可发布的查询",
                      "job_name": "同步任务名", "instance": "实例编号",
                      "node": "节点名", "version": "回滚版本"}
            missing_txt = "、".join(labels.get(x, x) for x in llm_missing)
            messages[0]["content"] += (f"\n\n【缺失信息】本轮缺少：{missing_txt}。"
                                       "请先向用户追问最关键的一项，不要猜测表名/数据源/工作流名。")
    user_text = text + att_text
    if images and not rule_mode:
        messages.append({"role": "user", "content":
                         [{"type": "text", "text": user_text}] +
                         [{"type": "image_url", "image_url": {"url": u}} for u in images]})
    else:
        messages.append({"role": "user", "content": user_text})

    tool_specs = [{"name": t["name"], "description": t["description"],
                   "parameters": t["parameters"]} for t in TOOLS
                  if _tool_allowed(user, t["min_role"])]
    last_result = None
    last_sql_seen = ""
    reply = None
    tool_trace = []  # 本轮会话的工具调用摘要（持久化到消息 meta，刷新后可见）
    confirm_state = {"used": False, "result": None}
    plan_obj = None
    tracker = None

    def persist(reply_text: str, meta: dict):
        msg = ChatMessage(session_id=session_id, role="assistant", content=reply_text,
                          llm_provider=provider_label)
        meta = {k: v for k, v in (meta or {}).items() if v not in (None, "", [], {})}
        if confirm_state.get("pending"):
            meta["pending"] = confirm_state["pending"]
        if meta:
            msg.meta = meta
        confirm_out = confirm_state.get("result") or {}
        token = confirm_out.get("confirm_token")
        if not token and last_result:
            token = last_result.get("confirm_token")
        if token:
            msg.confirm_token = token
            msg.confirm_status = "pending"
        db.add(msg)
        db.commit()
        return msg

    def done_event(msg, trace):
        m = msg.meta or {}
        return {"type": "done", "message_id": msg.id, "content": msg.content,
                "card": m.get("card"), "confirm_token": msg.confirm_token,
                "confirm_status": msg.confirm_status, "provider": msg.llm_provider,
                "error": bool(m.get("error", False)), "tool_trace": trace,
                "intent": m.get("intent"), "plan": m.get("plan")}

    # 1) 信息不足：规则模式直接反问；LLM 模式已把缺失项写入 system，由模型追问
    if rule_mode and intent.get("needs_clarification") and intent.get("clarify"):
        reply = intent["clarify"]
        if attachments:
            reply += _attachment_rule_note(attachments)
        msg = persist(reply, {"intent": intent_pub})
        yield done_event(msg, [])
        return

    # 2) 多步：规则模式直接按计划执行；LLM 模式先生成计划再走 Agent Loop
    if intent.get("complexity") == "multi_step" and not intent.get("needs_clarification"):
        if rule_mode:
            plan_obj = chat_plan.plan_rule(text, ctx, intent, user)
            if plan_obj:
                yield {"type": "stage",
                       "text": f"已拆解为 {len(plan_obj.steps)} 步，按计划执行…"}
                yield {"type": "plan", "plan": chat_plan.public_plan(plan_obj)}
                tracker = chat_plan.PlanTracker(plan_obj)
                for planned in list(plan_obj.steps):
                    step = tracker.start_for_tool(planned.tool)
                    yield _plan_step_event(plan_obj, step)
                    yield {"type": "tool_begin", "name": step.tool, "step_id": step.id}
                    tc = llm_mod.ToolCall(f"plan_{step.id}", step.tool,
                                          dict(step.arguments or {}))
                    t0 = time.perf_counter()
                    tool_out, _spec = _execute_tool_call(db, user, session_id, tc,
                                                         confirm_state)
                    duration_ms = int((time.perf_counter() - t0) * 1000)
                    last_result = tool_out
                    if tool_out.get("last_sql"):
                        last_sql_seen = tool_out["last_sql"]
                    tracker.complete(step, tool_out, duration_ms)
                    tool_trace.append({"name": step.tool,
                                       "summary": (tool_out.get("summary") or "")[:200],
                                       "step_id": step.id, "status": step.status,
                                       "duration_ms": duration_ms})
                    yield {"type": "tool_end", "name": step.tool,
                           "summary": tool_out.get("summary") or "",
                           "error": bool(tool_out.get("error")),
                           "step_id": step.id}
                    yield _plan_step_event(plan_obj, step)
                    if step.status == "waiting_confirm":
                        break
                skipped = tracker.skip_unfinished("未执行（等待确认或本轮结束）")
                for step in skipped:
                    yield _plan_step_event(plan_obj, step)
                reply = _plan_reply(plan_obj)
                if attachments:
                    reply += _attachment_rule_note(attachments)
                meta = {"intent": intent_pub, "plan": tracker.snapshot()}
                card_out = confirm_state.get("result") or last_result
                if card_out:
                    if card_out.get("card"):
                        meta["card"] = card_out["card"]
                    if card_out.get("error"):
                        meta["error"] = True
                if last_sql_seen:
                    meta["sql"] = last_sql_seen
                if any(s.error for s in plan_obj.steps):
                    meta["error"] = True
                if tool_trace:
                    meta["tool_trace"] = tool_trace
                msg = persist(reply, meta)
                yield done_event(msg, tool_trace)
                return
            # 规则规划失败（如多写操作截断后不足 2 步）：不静默只执行一个意图
            clause_txt = "；".join(c.get("text") or "" for c in intent.get("clauses") or []
                                  if c.get("intent") not in ("help", "unknown"))
            reply = "检测到多个操作，请分步确认后再执行：" + (clause_txt or "（未识别到可执行子句）")
            if attachments:
                reply += _attachment_rule_note(attachments)
            msg = persist(reply, {"intent": intent_pub})
            yield done_event(msg, [])
            return
        # LLM 模式：只做一次规划，失败则回退普通 Loop
        yield {"type": "stage", "text": "正在制定执行计划…"}
        plan_obj, clarify = chat_plan.plan_llm(provider, system, text, ctx, tool_specs)
        if clarify:
            msg = persist(clarify, {"intent": intent_pub})
            yield done_event(msg, [])
            return
        if plan_obj:
            yield {"type": "plan", "plan": chat_plan.public_plan(plan_obj)}
            tracker = chat_plan.PlanTracker(plan_obj)
            plan_lines = "\n".join(f"{i}. {s.title}（工具 {s.tool}）"
                                   for i, s in enumerate(plan_obj.steps, 1))
            messages[0]["content"] += (
                f"\n\n【本轮意图】{intent.get('primary_label', '')}"
                f"（{'多步' if intent.get('complexity') == 'multi_step' else '单步'}）"
                f"\n【执行计划（按顺序）】\n{plan_lines}"
                "\n请按计划顺序调用工具；完成后用中文总结每一步结果。")
        else:
            yield {"type": "stage", "text": "计划生成失败，改为自主执行…"}

    # 3) Agent Loop（简单问题 / 规划失败 / LLM 计划执行）
    # 规则模式单步：直接执行意图层已解析出的工具调用。
    # 这让追问继承（「再统计一下」）不依赖 RuleLLM 对原文的二次路由。
    direct_call = None
    if rule_mode and intent.get("complexity") == "simple":
        clause = next((c for c in intent.get("clauses") or []
                       if _can_direct_clause(c)), None)
        if clause:
            direct_call = llm_mod.ToolCall("intent_1", clause["tool"],
                                           dict(clause.get("arguments") or {}))

    round_limit = MAX_ROUNDS
    if plan_obj:
        round_limit = min(12, max(MAX_ROUNDS, len(plan_obj.steps) + 2))
    for round_i in range(round_limit):
        if rule_mode and round_i > 0:
            break  # 规则引擎单轮：工具结果直接汇总
        yield {"type": "stage", "text": f"第 {round_i + 1} 轮思考…"}
        try:
            if round_i == 0 and direct_call is not None:
                result = llm_mod.ChatResult(tool_calls=[direct_call])
            elif not rule_mode and hasattr(provider, "stream_chat"):
                result = yield from _stream_llm(provider, messages, tool_specs)
            else:
                result = provider.chat(messages, tool_specs)
        except Exception as e:
            reply = f"LLM 调用失败: {e}"
            break
        if not result.tool_calls:
            reply = result.content
            break
        # 执行工具（本轮所有 tool_calls 记入同一条 assistant 消息，符合 OpenAI 规范）
        assistant_tool_calls, tool_messages = [], []
        for tc in result.tool_calls:
            step = tracker.start_for_tool(tc.name) if tracker else None
            if step:
                yield _plan_step_event(plan_obj, step)
            begin_ev = {"type": "tool_begin", "name": tc.name}
            if step:
                begin_ev["step_id"] = step.id
            yield begin_ev
            t0 = time.perf_counter()
            tool_out, spec = _execute_tool_call(db, user, session_id, tc, confirm_state)
            duration_ms = int((time.perf_counter() - t0) * 1000)
            last_result = tool_out
            if tool_out.get("last_sql"):
                last_sql_seen = tool_out["last_sql"]
            if tracker and step:
                tracker.complete(step, tool_out, duration_ms)
            trace_status = step.status if step else (
                "error" if tool_out.get("error") else "success")
            trace_item = {"name": tc.name,
                          "summary": (tool_out.get("summary") or "")[:200],
                          "status": trace_status, "duration_ms": duration_ms}
            if step:
                trace_item["step_id"] = step.id
            tool_trace.append(trace_item)
            end_ev = {"type": "tool_end", "name": tc.name,
                      "summary": tool_out.get("summary", ""),
                      "error": bool(tool_out.get("error"))}
            if step:
                end_ev["step_id"] = step.id
            yield end_ev
            if tracker and step:
                yield _plan_step_event(plan_obj, step)
            assistant_tool_calls.append({"id": tc.id, "type": "function",
                                         "function": {"name": tc.name,
                                                      "arguments": json.dumps(tc.arguments or {}, ensure_ascii=False)}})
            tool_messages.append({"role": "tool", "tool_call_id": tc.id, "name": tc.name,
                                  "content": json.dumps(tool_out, ensure_ascii=False, default=str)[:6000]})
        messages.append({"role": "assistant", "content": "",
                         "tool_calls": assistant_tool_calls})
        messages.extend(tool_messages)
        if not rule_mode:
            continue
        break

    if tracker:
        skipped = tracker.skip_unfinished("未执行（本轮结束）")
        for step in skipped:
            yield _plan_step_event(plan_obj, step)

    if reply is None:
        # 用工具结果汇总作为回复
        if last_result:
            reply = last_result.get("summary", "操作完成。")
        elif plan_obj:
            reply = _plan_reply(plan_obj)
        else:
            reply = "未能理解该请求，请换个说法或查看帮助。"

    if rule_mode and attachments:
        reply += _attachment_rule_note(attachments)

    meta = {"intent": intent_pub}
    if plan_obj:
        meta["plan"] = tracker.snapshot() if tracker else chat_plan.public_plan(plan_obj)
        if any(s.error for s in plan_obj.steps):
            meta["error"] = True
    card_out = confirm_state.get("result") or last_result
    if card_out:
        if card_out.get("card"):
            meta["card"] = card_out["card"]
        if card_out.get("error"):
            meta["error"] = True
    if last_sql_seen:
        meta["sql"] = last_sql_seen
    if tool_trace:
        meta["tool_trace"] = tool_trace
    msg = persist(reply, meta)
    yield done_event(msg, tool_trace)


def _stream_llm(provider, messages, tool_specs):
    """流式调 LLM：透传 delta 事件，聚合出 ChatResult（生成器 return 语义）。"""
    parts, result = [], None
    for ev in provider.stream_chat(messages, tool_specs):
        if ev.get("type") == "delta":
            parts.append(ev["text"])
            yield {"type": "delta", "text": ev["text"]}
        elif ev.get("type") == "result":
            result = ev["result"]
    if result is None:
        raise RuntimeError("流式返回缺少 result 事件")
    if not result.content and parts:
        result.content = "".join(parts)
    return result


def chat_once(db: Session, user, session_id: int, text: str, page: str = "",
              attachments: list = None) -> dict:
    """同步包装：消费 chat_stream 事件流，返回最终结果（行为与旧版完全一致）。"""
    result = {}
    for ev in chat_stream(db, user, session_id, text, page=page, attachments=attachments):
        if ev.get("type") == "done":
            result = {k: v for k, v in ev.items() if k != "type"}
    return result


def _audit_ai(db: Session, user, tool_name: str, args: dict, result: dict):
    db.add(AuditLog(user_id=user.id, username=user.username, action=f"ai:{tool_name}",
                    resource_type="tool", resource_id=str(args.get("workflow") or args.get("name") or ""),
                    detail={"args": {k: str(v)[:200] for k, v in (args or {}).items()},
                            "error": result.get("error", False)},
                    source="ai"))
    db.commit()
