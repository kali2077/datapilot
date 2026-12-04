import math
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from typing import Optional
from sqlalchemy.orm import Session

from .. import config
from ..db import get_db
from ..deps import (current_user, require_role, can_manage, client_ip,
                    scheduler_caller, scheduler_reader)
from ..models import (User, Workflow, WorkflowNode, TaskInstance, NodeRun, AlertChannel,
                      AlertRecord, SyncJob)
from ..services import audit as audit_svc
from ..services import sched_service, sqlguard, task_runner, workflow_authoring

router = APIRouter(prefix="/api/sched", tags=["sched"])


def _ensure_wf_manage(user: User, wf: Workflow, db: Session):
    """工作流管理权限：Owner 或 admin。

    早期发布生成的同步工作流 owner_id=0，这里按所属同步任务的属主兜底判定，
    避免非 admin 的发布者无法编辑/删除自己的工作流。
    """
    if can_manage(user, wf.owner_id):
        return
    if wf.job_type == "sync" and wf.sync_job_id:
        job = db.get(SyncJob, wf.sync_job_id)
        if job and can_manage(user, job.owner_id):
            return
    raise HTTPException(403, "无权管理该工作流（仅 Owner 或管理员）")


class NodeReq(BaseModel):
    name: str
    node_type: str = "sql"
    config: dict = {}
    upstream: list = []
    position: Optional[dict] = None


class WorkflowReq(BaseModel):
    name: str
    description: str = ""
    schedule_cron: str = ""
    depends_on: list = []
    enabled: bool = True
    nodes: list = []


class WfUpdateReq(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    schedule_cron: Optional[str] = None
    depends_on: Optional[list] = None
    enabled: Optional[bool] = None
    nodes: Optional[list] = None  # 提供时整体替换工作流节点


def _clean_position(raw) -> Optional[dict]:
    """节点布局坐标（仅元数据）：非法值静默忽略，不影响保存与 problems。"""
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


def _new_wf_node(wf_id: int, n: dict, ordinal: int) -> WorkflowNode:
    if not isinstance(n, dict):
        n = {}
    pos = _clean_position(n.get("position"))
    raw_upstream = n.get("upstream")
    raw_config = n.get("config")
    # config 必须是 dict、upstream 必须是 list；标量/对象直接置空，避免后续
    # 校验、拓扑排序、快照对错误类型调用 .get()/迭代时 500
    return WorkflowNode(
        workflow_id=wf_id,
        name=n.get("name", "node"),
        node_type=n.get("node_type", "sql"),
        config=raw_config if isinstance(raw_config, dict) else {},
        upstream=raw_upstream if isinstance(raw_upstream, list) else [],
        ordinal=ordinal,
        pos_x=pos["x"] if pos else None,
        pos_y=pos["y"] if pos else None,
    )


def _node_position(n: WorkflowNode) -> Optional[dict]:
    if n.pos_x is None or n.pos_y is None:
        return None
    return {"x": n.pos_x, "y": n.pos_y}


def _normalize_upstream(db: Session, wf: Workflow) -> list:
    """upstream 名字引用归一化为节点 id + 依赖环检测；返回 problems。"""
    problems = []
    nodes_all = (db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf.id)
                   .order_by(WorkflowNode.ordinal).all())
    names = [n.name for n in nodes_all if n.name]
    if len(names) != len(set(names)):
        problems.append("存在同名节点，名字上游引用将解析到其中一个（建议节点命名唯一）")
    name_map = {n.name: n.id for n in nodes_all if n.name}
    id_set = set(name_map.values())
    for node in nodes_all:
        raw_ups = node.upstream
        invalid_container = not isinstance(raw_ups, list)
        if invalid_container:
            problems.append(
                f"节点 {node.name}: 上游字段类型无效（{type(raw_ups).__name__}），已忽略")
        ups = raw_ups if isinstance(raw_ups, list) else []
        resolved = []
        for up in ups:
            # 只接受节点名（str）或节点 id（int）；bool 是 int 子类但不应解析成 id，
            # dict/list 等不可哈希值直接丢进 name_map 查询会抛 TypeError → 500
            if isinstance(up, bool) or not isinstance(up, (str, int)):
                problems.append(f"节点 {node.name}: 上游类型无效（{type(up).__name__}），已忽略")
                continue
            if up in name_map and name_map[up] != node.id:
                resolved.append(name_map[up])          # 名字引用 → id
            elif isinstance(up, int) and up in id_set and up != node.id:
                resolved.append(up)                    # 已是 id
            elif str(up).isdigit() and int(up) in id_set and int(up) != node.id:
                resolved.append(int(up))
            else:
                problems.append(f"节点 {node.name}: 上游 {up} 不存在，已忽略")
        if invalid_container or resolved != ups:
            node.upstream = resolved
    db.commit()
    try:
        task_runner.topo_sort(nodes_all)
    except ValueError as e:
        problems.append(str(e))
    return problems


def _validate_wf_nodes(db: Session, wf: Workflow) -> list:
    """SQL 节点校验（数据源/ETL SQL）+ datax 节点同步任务存在性；返回 problems。"""
    problems = []
    from ..models import DataSource, SyncJob
    for node in db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf.id):
        cfg = node.config or {}
        if node.node_type == "sql":
            ds_id = cfg.get("datasource_id")
            ds = db.get(DataSource, ds_id) if ds_id else None
            if not ds:
                problems.append(f"节点 {node.name}: 数据源不存在")
                continue
            ok, msg = sqlguard.check_etl_sql(cfg.get("sql", ""), cfg.get("target_table", ""),
                                             sqlguard.dialect_of(ds.type))
            if not ok:
                problems.append(f"节点 {node.name}: {msg}")
        elif node.node_type == "datax" and cfg.get("sync_job_id"):
            if not db.get(SyncJob, cfg["sync_job_id"]):
                problems.append(f"节点 {node.name}: 绑定的同步任务 {cfg['sync_job_id']} 不存在")
    return problems


def _replace_wf_nodes(db: Session, wf: Workflow, nodes: list) -> list:
    """整体替换工作流节点（PUT nodes 语义）；返回 problems。"""
    db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf.id).delete()
    db.flush()
    for i, n in enumerate(nodes):
        node = _new_wf_node(wf.id, n, i)
        db.add(node)
        db.flush()
    problems = _normalize_upstream(db, wf)
    problems += _validate_wf_nodes(db, wf)
    return problems


class ChannelReq(BaseModel):
    name: str
    type: str
    config: dict = {}
    enabled: bool = True


def _ser_wf(wf: Workflow, db: Session) -> dict:
    nxt = sched_service.next_fire_time(wf.schedule_cron) if wf.enabled else None
    return {"id": wf.id, "name": wf.name, "description": wf.description,
            "schedule_cron": wf.schedule_cron, "enabled": wf.enabled,
            "depends_on": wf.depends_on, "job_type": wf.job_type,
            "sync_job_id": wf.sync_job_id, "owner_id": wf.owner_id,
            "next_fire": nxt.isoformat() if nxt else None,
            "scheduler_engine": config.SCHEDULER_ENGINE,
            "timezone": config.SCHED_TIMEZONE}


@router.get("/workflows")
def list_wf(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return [_ser_wf(w, db) for w in db.query(Workflow).order_by(Workflow.id).all()]


@router.post("/workflows")
def create_wf(req: WorkflowReq, request: Request,
              user: User = Depends(require_role("engineer")), db: Session = Depends(get_db)):
    if db.query(Workflow).filter(Workflow.name == req.name).first():
        raise HTTPException(400, "工作流名已存在")
    if req.schedule_cron:
        ok, msg = sched_service.validate_cron(req.schedule_cron)
        if not ok:
            raise HTTPException(400, msg)
    dep_ids, _dep_names, dep_issues = workflow_authoring.resolve_depends_on(
        db, req.depends_on)
    errors = [i["message"] for i in dep_issues if i["level"] == "error"]
    if errors:
        raise HTTPException(400, "上游依赖无效: " + "；".join(errors))
    wf = Workflow(name=req.name, description=req.description,
                  schedule_cron=req.schedule_cron, depends_on=dep_ids,
                  enabled=req.enabled, job_type="etl", owner_id=user.id)
    db.add(wf)
    db.flush()
    ids = []
    for n in req.nodes:
        node = _new_wf_node(wf.id, n, len(ids))
        db.add(node)
        db.flush()
        ids.append(node.id)
    db.commit()
    # upstream 归一化（名字→id）+ 环检测 + SQL 节点校验
    problems = _normalize_upstream(db, wf)
    problems += _validate_wf_nodes(db, wf)
    # 无论启用与否都下发一次：airflow 模式下禁用工作流也要有 paused DAG（否则创建后
    # 最长要等 5 分钟对账才可见）；local 模式下 apply_schedule 会清理不存在的 job，幂等。
    sched_service.apply_schedule(db, wf)
    audit_svc.log(db, user, "sched.wf.create", "workflow", wf.id, {"name": req.name},
                  ip=client_ip(request))
    out = _ser_wf(wf, db)
    out["problems"] = problems
    return out


@router.get("/workflows/{wf_id}")
def get_wf(wf_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    wf = db.get(Workflow, wf_id)
    if not wf:
        raise HTTPException(404, "工作流不存在")
    nodes = (db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf.id)
               .order_by(WorkflowNode.ordinal).all())
    out = _ser_wf(wf, db)
    out["nodes"] = [{"id": n.id, "name": n.name, "node_type": n.node_type,
                     "config": n.config, "upstream": n.upstream,
                     "position": _node_position(n)} for n in nodes]
    return out


@router.put("/workflows/{wf_id}")
def update_wf(wf_id: int, req: WfUpdateReq, request: Request,
              user: User = Depends(require_role("engineer")), db: Session = Depends(get_db)):
    wf = db.get(Workflow, wf_id)
    if not wf:
        raise HTTPException(404, "工作流不存在")
    _ensure_wf_manage(user, wf, db)
    if req.schedule_cron is not None:
        ok, msg = sched_service.validate_cron(req.schedule_cron)
        if not ok:
            raise HTTPException(400, msg)
        wf.schedule_cron = req.schedule_cron
    if req.name is not None:
        if req.name != wf.name and db.query(Workflow).filter(Workflow.name == req.name).first():
            raise HTTPException(400, "工作流名已存在")
        wf.name = req.name
    if req.description is not None:
        wf.description = req.description
    if req.depends_on is not None:
        dep_ids, _dep_names, dep_issues = workflow_authoring.resolve_depends_on(
            db, req.depends_on, self_id=wf.id)
        errors = [i["message"] for i in dep_issues if i["level"] == "error"]
        if errors:
            raise HTTPException(400, "上游依赖无效: " + "；".join(errors))
        wf.depends_on = dep_ids
    if req.enabled is not None:
        wf.enabled = req.enabled
    problems = []
    if req.nodes is not None:
        problems = _replace_wf_nodes(db, wf, req.nodes)  # 整体替换节点（含归一化/环检测/SQL 校验）
    db.commit()
    sched_service.apply_schedule(db, wf)
    # 审计摘要化：nodes 只记节点名列表（SQL 全文会撑爆审计行）
    audit_payload = req.dict(exclude_none=True)
    if "nodes" in audit_payload:
        audit_payload["nodes"] = [n.get("name", "node") for n in audit_payload["nodes"]]
    audit_svc.log(db, user, "sched.wf.update", "workflow", wf.id,
                  audit_payload, ip=client_ip(request))
    out = _ser_wf(wf, db)
    out["problems"] = problems
    return out


@router.delete("/workflows/{wf_id}")
def delete_wf(wf_id: int, request: Request, force: bool = False,
              user: User = Depends(require_role("engineer")), db: Session = Depends(get_db)):
    wf = db.get(Workflow, wf_id)
    if not wf:
        raise HTTPException(404, "工作流不存在")
    _ensure_wf_manage(user, wf, db)
    inst_count = db.query(TaskInstance).filter(TaskInstance.workflow_id == wf_id).count()
    if wf.enabled and not force:
        raise HTTPException(400, "工作流启用中，请先暂停或使用 force 删除")
    if inst_count and not force:
        raise HTTPException(400, f"工作流有 {inst_count} 条运行实例，force=true 连同实例强制删除")
    db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf_id).delete()
    db.query(NodeRun).filter(NodeRun.instance_id.in_(
        db.query(TaskInstance.id).filter(TaskInstance.workflow_id == wf_id))).delete(synchronize_session=False)
    db.query(TaskInstance).filter(TaskInstance.workflow_id == wf_id).delete()
    from ..models import LineageEdge
    db.query(LineageEdge).filter(LineageEdge.workflow_id == wf_id).delete()
    sched_service.remove_airflow_config(wf_id)  # airflow 模式：清 factory 配置防孤儿 DAG
    audit_svc.log(db, user, "sched.wf.delete", "workflow", wf_id,
                  {"name": wf.name, "force": force}, ip=client_ip(request))
    db.delete(wf)
    db.commit()
    return {"ok": True, "deleted_instances": inst_count}


@router.post("/workflows/{wf_id}/trigger")
def trigger(wf_id: int, request: Request, user: User = Depends(require_role("engineer")),
            db: Session = Depends(get_db)):
    wf = db.get(Workflow, wf_id)
    if not wf:
        raise HTTPException(404, "工作流不存在")
    try:
        inst = sched_service.trigger_workflow(db, wf, "manual", wait_on_deps=True,
                                              triggered_by=user.username)
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    audit_svc.log(db, user, "sched.wf.trigger", "workflow", wf.id,
                  {"instance": inst.id, "engine": config.SCHEDULER_ENGINE},
                  ip=client_ip(request))
    return {"instance_id": inst.id, "status": inst.status,
            "engine": config.SCHEDULER_ENGINE}


@router.get("/instances")
def list_instances(workflow_id: int = 0, status: str = "", page: int = 1, size: int = 20,
                   user: User = Depends(current_user), db: Session = Depends(get_db)):
    q = db.query(TaskInstance)
    if workflow_id:
        q = q.filter(TaskInstance.workflow_id == workflow_id)
    if status:
        q = q.filter(TaskInstance.status == status)
    total = q.count()
    rows = (q.order_by(TaskInstance.id.desc())
              .offset((page - 1) * size).limit(size).all())
    return {"total": total, "items": [{
        "id": i.id, "workflow_id": i.workflow_id, "workflow_name": i.workflow_name,
        "trigger_type": i.trigger_type, "logical_date": str(i.logical_date),
        "status": i.status, "started_at": str(i.started_at or ""),
        "finished_at": str(i.finished_at or ""), "error": (i.error or "")[:500],
        "triggered_by": i.triggered_by} for i in rows]}


@router.get("/instances/{inst_id}")
def get_instance(inst_id: int, user: User = Depends(scheduler_reader),
                 db: Session = Depends(get_db)):
    inst = db.get(TaskInstance, inst_id)
    if not inst:
        raise HTTPException(404, "实例不存在")
    runs = (db.query(NodeRun).filter(NodeRun.instance_id == inst.id)
              .order_by(NodeRun.id).all())
    return {"id": inst.id, "workflow_id": inst.workflow_id,
            "workflow_name": inst.workflow_name, "status": inst.status,
            "trigger_type": inst.trigger_type, "logical_date": str(inst.logical_date),
            "started_at": str(inst.started_at or ""), "finished_at": str(inst.finished_at or ""),
            "error": inst.error, "triggered_by": inst.triggered_by,
            # 创建时的拓扑快照（历史实例按当时节点/依赖画 DAG；旧数据为 null）
            "nodes_snapshot": inst.nodes_snapshot or [],
            "nodes": [{"id": r.id, "node_id": r.node_id, "name": r.node_name,
                       "node_type": r.node_type, "status": r.status,
                       "duration_ms": r.duration_ms, "attempt": r.attempt,
                       "rows_written": r.rows_written,
                       "started_at": str(r.started_at or ""),
                       "finished_at": str(r.finished_at or ""), "log": r.log or ""}
                      for r in runs]}


@router.post("/instances/{inst_id}/rerun")
def rerun(inst_id: int, request: Request, only_failed: bool = False,
          user: User = Depends(require_role("engineer")), db: Session = Depends(get_db)):
    inst = db.get(TaskInstance, inst_id)
    if not inst:
        raise HTTPException(404, "实例不存在")
    try:
        new_inst = sched_service.rerun_instance(db, inst, only_failed=only_failed,
                                                triggered_by=user.username)
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    audit_svc.log(db, user, "sched.instance.rerun", "instance", inst.id,
                  {"only_failed": only_failed, "engine": config.SCHEDULER_ENGINE},
                  ip=client_ip(request))
    out = {"ok": True}
    if new_inst is not None and new_inst.id != inst.id:
        out["instance_id"] = new_inst.id
    return out


@router.post("/nodes/{run_id}/rerun")
def rerun_node(run_id: int, request: Request, user: User = Depends(require_role("engineer")),
               db: Session = Depends(get_db)):
    try:
        sched_service.rerun_node(db, run_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    audit_svc.log(db, user, "sched.node.rerun", "node_run", run_id, ip=client_ip(request))
    return {"ok": True}


# ---------------- Airflow 节点级回调 + 运行矩阵 ----------------

class AirflowRunReq(BaseModel):
    workflow_id: int
    node_id: int
    dag_run_id: str
    logical_date: str = ""
    run_type: str = ""  # Airflow dag_run.run_type：scheduled/manual/...


class AirflowFailReq(BaseModel):
    workflow_id: int
    dag_run_id: str
    reason: str = ""


def _parse_dt(s: str):
    import datetime
    if not s:
        return None
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        # Airflow 的 logical_date 可能是 UTC/任意 tz：统一换算到平台调度时区墙钟时间
        from zoneinfo import ZoneInfo
        try:
            dt = dt.astimezone(ZoneInfo(config.SCHED_TIMEZONE))
        except Exception:
            pass
        dt = dt.replace(tzinfo=None)
    return dt


@router.post("/airflow/run")
def airflow_node_run(req: AirflowRunReq, request: Request,
                     caller: Optional[User] = Depends(scheduler_caller),
                     db: Session = Depends(get_db)):
    """factory DAG 节点回调：幂等映射平台实例并执行单个节点（Airflow 任务状态即节点状态）。

    - 鉴权：服务 token（共享卷自动生成）或 engineer+ JWT；
    - 跨工作流依赖未满足时返回 waiting（factory 任务原地等待重试）；
    - 已 success 的节点重复回调不再执行（Airflow 重试安全，append 模式不重复写）。
    """
    wf = db.get(Workflow, req.workflow_id)
    if not wf:
        raise HTTPException(404, "工作流不存在")
    node = db.get(WorkflowNode, req.node_id)
    if not node or node.workflow_id != wf.id:
        raise HTTPException(404, "节点不存在")
    trigger_type = "manual" if (req.run_type or "").lower() == "manual" else "scheduled"
    triggered_by = "airflow:manual" if trigger_type == "manual" else "airflow"
    inst = sched_service.ensure_airflow_instance(
        db, wf, req.dag_run_id, _parse_dt(req.logical_date),
        trigger_type=trigger_type, triggered_by=triggered_by)
    # Airflow 重试路径：fail 收敛端点曾把未执行节点补 skipped；重试回调到达时撤销占位，
    # 让实例回到可推进状态（否则重试成功后实例仍保持 failed）。
    if inst.status == "failed":
        reopened = False
        for r in db.query(NodeRun).filter(NodeRun.instance_id == inst.id,
                                          NodeRun.status == "skipped").all():
            if (r.log or "").startswith("[airflow]"):
                db.delete(r)
                reopened = True
        if reopened:
            inst.status = "waiting"
            inst.error = ""
            inst.finished_at = None
            db.commit()
    ok, msg = task_runner._deps_satisfied(db, wf, inst.logical_date,
                                          strict_date=(trigger_type == "scheduled"))
    if not ok:
        return {"status": "waiting", "reason": msg, "instance_id": inst.id}
    run = (db.query(NodeRun).filter(NodeRun.instance_id == inst.id,
                                    NodeRun.node_id == node.id).first())
    if run is None:
        run = NodeRun(instance_id=inst.id, node_id=node.id, node_name=node.name,
                      node_type=node.node_type, status="waiting")
        db.add(run)
        db.commit()
    if run.status == "success":
        return {"status": "submitted", "instance_id": inst.id,
                "node_run_id": run.id, "already_done": True}
    if run.status == "running":
        # 同一节点并发回调（重复请求）不重复提交，避免双跑
        return {"status": "submitted", "instance_id": inst.id,
                "node_run_id": run.id, "already_running": True}
    task_runner.submit_instance(inst.id, only_node=run.id)
    return {"status": "submitted", "instance_id": inst.id, "node_run_id": run.id}


@router.post("/airflow/fail")
def airflow_fail(req: AirflowFailReq, caller: Optional[User] = Depends(scheduler_caller),
                 db: Session = Depends(get_db)):
    """factory 任务超时/失败时回调：把实例收敛到 failed 终态。

    Airflow run 已死（等待依赖超时 / 节点执行失败 / 轮询超时），下游任务不会再回调——
    未执行的期望节点补 skipped 占位，防止实例永远卡在 waiting/running。
    已终态（success/failed/canceled）的实例不动（幂等）。
    """
    wf = db.get(Workflow, req.workflow_id)
    if not wf:
        raise HTTPException(404, "工作流不存在")
    inst = sched_service.ensure_airflow_instance(db, wf, req.dag_run_id)
    if inst.status in ("success", "failed", "canceled"):
        return {"ok": True, "status": inst.status}
    import datetime
    reason = (req.reason or "Airflow 侧任务超时/失败")[:2000]
    existing = {r.node_id for r in db.query(NodeRun).filter(NodeRun.instance_id == inst.id).all()}
    for nid in task_runner.instance_expected_nodes(inst, db):
        if nid not in existing:
            node = db.get(WorkflowNode, nid)
            db.add(NodeRun(instance_id=inst.id, node_id=nid,
                           node_name=node.name if node else str(nid),
                           node_type=node.node_type if node else "",
                           status="skipped",
                           log=f"[airflow] {reason}，节点未执行"))
    inst.status = "failed"
    inst.error = reason
    inst.finished_at = datetime.datetime.now()
    db.commit()
    task_runner._fire_alerts(db, inst)  # 失败收敛路径同样触发告警（与 recompute/完整跑一致）
    return {"ok": True, "status": inst.status}


@router.get("/matrix")
def matrix(workflow_id: int, size: int = 15,
           user: User = Depends(current_user), db: Session = Depends(get_db)):
    """运行矩阵（Grid 视图）：最近 N 个实例 × 全部节点状态。"""
    wf = db.get(Workflow, workflow_id)
    if not wf:
        raise HTTPException(404, "工作流不存在")
    nodes = (db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf.id)
               .order_by(WorkflowNode.ordinal).all())
    insts = (db.query(TaskInstance).filter(TaskInstance.workflow_id == wf.id)
               .order_by(TaskInstance.id.desc())
               .limit(max(1, min(size, 50))).all())
    ids = [i.id for i in insts]
    runs = (db.query(NodeRun).filter(NodeRun.instance_id.in_(ids)).all()
            if ids else [])
    cells = {}
    for r in runs:
        cells.setdefault(r.instance_id, {})[r.node_id] = {
            "run_id": r.id, "status": r.status, "duration_ms": r.duration_ms}
    return {
        "workflow": {"id": wf.id, "name": wf.name,
                     "schedule_cron": wf.schedule_cron, "enabled": wf.enabled},
        "nodes": [{"id": n.id, "name": n.name, "node_type": n.node_type} for n in nodes],
        "rows": [{"instance_id": i.id, "status": i.status,
                  "trigger_type": i.trigger_type, "triggered_by": i.triggered_by,
                  "logical_date": str(i.logical_date),
                  "started_at": str(i.started_at or ""),
                  "cells": cells.get(i.id, {})} for i in insts],
    }


# ---------------- SQL 开发工具 ----------------

class SqlCheckReq(BaseModel):
    datasource_id: int
    sql: str
    target_table: str = ""


@router.post("/dev/sql/validate")
def sql_validate(req: SqlCheckReq, user: User = Depends(require_role("engineer")),
                 db: Session = Depends(get_db)):
    from ..models import DataSource
    ds = db.get(DataSource, req.datasource_id)
    if not ds:
        raise HTTPException(404, "数据源不存在")
    dialect = sqlguard.dialect_of(ds.type)
    ok, msg = sqlguard.check_etl_sql(req.sql, req.target_table, dialect)
    ro, romsg = sqlguard.check_readonly(req.sql, dialect)
    lineage = sqlguard.extract_sql_lineage(req.sql, dialect)
    return {"etl_ok": ok, "etl_msg": msg, "readonly_ok": ro, "readonly_msg": romsg,
            "sources": lineage[0], "target": lineage[1]}


@router.post("/dev/sql/explain")
def sql_explain(req: SqlCheckReq, user: User = Depends(require_role("engineer")),
                db: Session = Depends(get_db)):
    from ..models import DataSource
    ds = db.get(DataSource, req.datasource_id)
    if not ds:
        raise HTTPException(404, "数据源不存在")
    import sqlglot as _sg
    from sqlglot import expressions as _exp
    dialect = sqlguard.dialect_of(ds.type)
    try:
        st = _sg.parse_one(req.sql, read=dialect)
        part = st.expression.sql(dialect=dialect) if isinstance(st, _exp.Insert) else req.sql
        return sqlguard.explain_sql(ds, part)
    except Exception as e:
        raise HTTPException(400, f"EXPLAIN 失败: {e}")


# ---------------- 告警 ----------------

@router.get("/alert-channels")
def list_channels(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return [{"id": c.id, "name": c.name, "type": c.type, "config": c.config,
             "enabled": c.enabled} for c in db.query(AlertChannel).all()]


@router.post("/alert-channels")
def create_channel(req: ChannelReq, request: Request,
                   user: User = Depends(require_role("admin")), db: Session = Depends(get_db)):
    if req.type not in ("email", "webhook"):
        raise HTTPException(400, "通道类型仅支持 email/webhook")
    c = AlertChannel(name=req.name, type=req.type, config=req.config, enabled=req.enabled)
    db.add(c)
    db.commit()
    audit_svc.log(db, user, "alert.channel.create", "alert_channel", c.id,
                  {"type": req.type}, ip=client_ip(request))
    return {"id": c.id}


@router.put("/alert-channels/{cid}")
def update_channel(cid: int, req: ChannelReq, user: User = Depends(require_role("admin")),
                   db: Session = Depends(get_db)):
    c = db.get(AlertChannel, cid)
    if not c:
        raise HTTPException(404, "通道不存在")
    c.name, c.type, c.config, c.enabled = req.name, req.type, req.config, req.enabled
    db.commit()
    return {"ok": True}


@router.delete("/alert-channels/{cid}")
def delete_channel(cid: int, user: User = Depends(require_role("admin")),
                   db: Session = Depends(get_db)):
    c = db.get(AlertChannel, cid)
    if c:
        db.delete(c)
        db.commit()
    return {"ok": True}


@router.get("/alert-records")
def alert_records(page: int = 1, size: int = 50, user: User = Depends(current_user),
                  db: Session = Depends(get_db)):
    q = db.query(AlertRecord)
    total = q.count()
    rows = (q.order_by(AlertRecord.id.desc()).offset((page - 1) * size).limit(size).all())
    return {"total": total, "items": [{"id": r.id, "channel": r.channel_name,
                                       "instance_id": r.instance_id, "title": r.title,
                                       "status": r.status, "ts": str(r.ts)} for r in rows]}
