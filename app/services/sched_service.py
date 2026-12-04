"""调度服务：Local（APScheduler）/ Airflow（REST+factory DAG 配置文件）双适配器。

- apply_schedule: 任务配置 -> 引擎生效（新增/更新/暂停）
- trigger_workflow: 创建实例并执行（上游依赖不满足则 waiting，由 poller 兜底启动）
- Airflow 模式：将工作流配置渲染为 JSON 放入 AIRFLOW_DAGS_DIR/workflows/，
  由 deploy/airflow/factory_dag.py 动态生成 DAG；再通过 REST 触发/启停。
"""
import datetime
import json
import os
import tempfile
import threading
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy.orm import Session

from .. import config
from ..models import Workflow, TaskInstance, DataSource
from . import task_runner

_scheduler: Optional[BackgroundScheduler] = None
_lock = threading.Lock()
_poller_started = False
_airflow_inst_lock = threading.Lock()  # ensure_airflow_instance 并发幂等保护


def _tzinfo():
    try:
        return ZoneInfo(config.SCHED_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        return datetime.timezone.utc


def _now_local() -> datetime.datetime:
    """平台统一使用“调度时区下的 naive wall time”（DB 历史数据语义一致）。"""
    return datetime.datetime.now(_tzinfo()).replace(tzinfo=None)


# ---------------------------------------------------------------- cron 校验

def validate_cron(cron: str) -> (bool, str):
    if not cron or not cron.strip():
        return True, ""
    try:
        CronTrigger.from_crontab(cron.strip(), timezone=_tzinfo())
        return True, ""
    except Exception as e:
        return False, f"cron 表达式非法: {e}"


def next_fire_time(cron: str):
    ok, _ = validate_cron(cron)
    if not ok:
        return None
    try:
        return CronTrigger.from_crontab(cron.strip(), timezone=_tzinfo()) \
            .get_next_fire_time(None, datetime.datetime.now(_tzinfo()))
    except Exception:
        return None


# ---------------------------------------------------------------- Local 引擎

def _get_scheduler() -> BackgroundScheduler:
    global _scheduler
    with _lock:
        if _scheduler is None:
            _scheduler = BackgroundScheduler(timezone=config.SCHED_TIMEZONE,
                                             job_defaults={"coalesce": True,
                                                           "misfire_grace_time": 3600,
                                                           "max_instances": 1})
            _scheduler.start()
    return _scheduler


def rebuild_jobs(db: Session):
    """启动时从配置库重建调度基建（幂等）：轮询器 / 监控规则 / 元数据定时采集
    在任意引擎模式下都由平台自身执行；仅本地工作流 cron 属于 local 引擎。"""
    _start_poller()
    # 监控规则调度（数据监控告警模块）：任何调度引擎模式下都由平台自身执行
    from . import monitor_service
    monitor_service.register_all(db)
    sched = _get_scheduler()
    # 元数据定时采集（PRD FR-META）+ 资产变更巡检：与调度引擎无关，任意模式都跑；
    # META_COLLECT_HOURS=0 关闭
    hours = int(os.getenv("META_COLLECT_HOURS", "24"))
    if hours > 0:
        job_id = "meta_collect_all"
        if sched.get_job(job_id):
            sched.remove_job(job_id)
        sched.add_job(_collect_all_meta, trigger="interval", hours=hours,
                      id=job_id, name=job_id, next_run_time=datetime.datetime.now())
    if config.SCHEDULER_ENGINE == "airflow":
        # 启动/切引擎后回填全部 DAG 配置；之后每 5 分钟对账一次（补丢失文件 + 补暂停状态）
        _start_airflow_reconcile()
        return
    if config.SCHEDULER_ENGINE != "local":
        return
    for wf in db.query(Workflow).filter(Workflow.enabled == True).all():  # noqa: E712
        ok, _ = validate_cron(wf.schedule_cron)
        if ok and wf.schedule_cron.strip():
            _register_local(sched, wf.id, wf.schedule_cron)


def _collect_all_meta():
    """定时采集全部数据源元数据（尽力而为，失败不影响平台）。"""
    from ..db import SessionLocal
    from . import meta_service
    db = SessionLocal()
    try:
        for ds in db.query(DataSource).all():
            try:
                meta_service.collect_datasource(db, ds)
            except Exception:
                pass
        meta_service.meta_index.invalidate()
    finally:
        db.close()


def _register_local(sched: BackgroundScheduler, wf_id: int, cron: str):
    job_id = f"wf_{wf_id}"
    trigger = CronTrigger.from_crontab(cron.strip(), timezone=_tzinfo())
    if sched.get_job(job_id):
        sched.remove_job(job_id)
    sched.add_job(_scheduled_fire, trigger=trigger, id=job_id, args=[wf_id],
                  replace_existing=True, name=job_id)


# ---------------------------------------------------------------- Airflow 对账

def _reconcile_airflow(db: Session):
    """把平台配置与 Airflow 对齐（平台为启用/暂停的唯一真相源）：
    1) 缺失/内容变化的 workflows/wf_<id>.json 重写（防止 dags 卷丢失或切引擎后无 DAG）；
    2) Airflow 中 is_paused 与平台 enabled 不一致时 PATCH 纠正（apply_schedule 时
       Airflow 暂不可达导致的漏改会在下一轮对账补上）。
    """
    from ..models import WorkflowNode
    wfs = db.query(Workflow).all()
    if config.SCHEDULER_ENGINE == "airflow" and config.AIRFLOW_DAGS_DIR:
        for wf in wfs:
            nodes = (db.query(WorkflowNode)
                       .filter(WorkflowNode.workflow_id == wf.id).all())
            try:
                _airflow_write_config(db, wf, nodes)
            except Exception:
                pass
    from . import airflow_client
    r = airflow_client.dags()
    if not r.get("ok"):
        return
    paused = {d.get("dag_id"): bool(d.get("is_paused")) for d in r.get("dags", [])}
    for wf in wfs:
        dag_id = _airflow_dag_id(wf)
        if dag_id not in paused:
            continue
        expected_paused = not bool(wf.enabled)
        if paused[dag_id] != expected_paused:
            try:
                airflow_client.patch_dag(dag_id, expected_paused)
            except Exception:
                pass


def _reconcile_airflow_job():
    from ..db import SessionLocal
    db = SessionLocal()
    try:
        _reconcile_airflow(db)
    except Exception:
        pass
    finally:
        db.close()


def _start_airflow_reconcile():
    sched = _get_scheduler()
    job_id = "airflow_reconcile"
    if sched.get_job(job_id):
        sched.remove_job(job_id)
    sched.add_job(_reconcile_airflow_job, trigger="interval", minutes=5, id=job_id,
                  name=job_id, next_run_time=datetime.datetime.now() + datetime.timedelta(seconds=15))


def _scheduled_fire(wf_id: int):
    from ..db import SessionLocal
    db = SessionLocal()
    try:
        wf = db.get(Workflow, wf_id)
        if not wf or not wf.enabled:
            return
        trigger_workflow(db, wf, trigger_type="scheduled", wait_on_deps=True)
    finally:
        db.close()


def _start_poller():
    """每 30s 检查 waiting 实例：依赖满足则启动。"""
    global _poller_started

    def _loop():
        import time
        from ..db import SessionLocal
        while True:
            time.sleep(30)
            db = SessionLocal()
            try:
                # airflow 驱动的实例（external_run_id 非空）由 Airflow 逐节点回调推进，
                # 不交给本地 poller 整实例执行
                waiting = (db.query(TaskInstance)
                             .filter(TaskInstance.status == "waiting",
                                     TaskInstance.external_run_id == "").all())
                for inst in waiting:
                    wf = db.get(Workflow, inst.workflow_id)
                    if not wf or not wf.enabled:
                        continue
                    ok, _ = task_runner._deps_satisfied(
                        db, wf, inst.logical_date,
                        strict_date=(inst.trigger_type == "scheduled"))
                    if ok:
                        task_runner.submit_instance(inst.id)
            except Exception:
                pass
            finally:
                db.close()

    with _lock:
        if not _poller_started:
            t = threading.Thread(target=_loop, name="wf-wait-poller", daemon=True)
            t.start()
            _poller_started = True


# ---------------------------------------------------------------- Airflow 适配器

def _airflow_write_config(db: Session, wf: Workflow, nodes):
    if not config.AIRFLOW_DAGS_DIR:
        raise ValueError("AIRFLOW_DAGS_DIR 未配置")
    out_dir = os.path.join(config.AIRFLOW_DAGS_DIR, "workflows")
    os.makedirs(out_dir, exist_ok=True)
    # 重试策略：同步任务取其 SyncJob.config（retries/retry_delay_minutes），其余默认不重试
    retries, retry_delay = 0, 1
    if wf.job_type == "sync" and wf.sync_job_id:
        from ..models import SyncJob
        sj = db.get(SyncJob, wf.sync_job_id)
        if sj:
            cfg = sj.config or {}
            retries = max(0, min(int(cfg.get("retries", 0) or 0), 5))
            retry_delay = max(1, int(cfg.get("retry_delay_minutes", 1) or 1))
    payload = {
        "workflow_id": wf.id, "name": wf.name, "cron": wf.schedule_cron,
        "enabled": bool(wf.enabled),  # 禁用时 factory 直接 schedule=None（不依赖 PATCH 一定成功）
        "timezone": config.SCHED_TIMEZONE,
        "retries": retries, "retry_delay_minutes": retry_delay,
        "depends_on": wf.depends_on or [],
        "nodes": [{"id": n.id, "name": n.name, "type": n.node_type,
                   "upstream": n.upstream if isinstance(n.upstream, list) else [],
                   "config": n.config} for n in nodes],
    }
    path = os.path.join(out_dir, f"wf_{wf.id}.json")
    content = json.dumps(payload, ensure_ascii=False, indent=2)
    # 内容未变不重写（避免 Airflow 反复重解析）；写入用临时文件 + 原子替换，
    # 防止 DAG 解析器读到半截 JSON 而静默丢 DAG。
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == content:
                return path
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(dir=out_dir, prefix=f".wf_{wf.id}_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        # mkstemp 默认 0600；dags 卷跨容器共享，Airflow 解析进程（非 root）必须可读
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return path


def _airflow_dag_id(wf: Workflow) -> str:
    return f"datapilot_wf_{wf.id}"


def remove_airflow_config(wf_id: int):
    """工作流删除后同步移除 factory 配置文件（airflow 模式），避免孤儿 DAG。"""
    if config.SCHEDULER_ENGINE != "airflow" or not config.AIRFLOW_DAGS_DIR:
        return
    try:
        os.remove(os.path.join(config.AIRFLOW_DAGS_DIR, "workflows", f"wf_{wf_id}.json"))
    except OSError:
        pass


def _wf_graph_snapshot(db: Session, wf_id: int) -> list:
    """实例创建时的 DAG 拓扑快照：历史实例按当时节点与依赖/布局画图。"""
    from ..models import WorkflowNode
    rows = (db.query(WorkflowNode)
              .filter(WorkflowNode.workflow_id == wf_id)
              .order_by(WorkflowNode.ordinal, WorkflowNode.id).all())
    out = []
    for n in rows:
        item = {"id": n.id, "name": n.name, "node_type": n.node_type,
                "upstream": n.upstream if isinstance(n.upstream, list) else []}
        if n.pos_x is not None and n.pos_y is not None:
            item["position"] = {"x": n.pos_x, "y": n.pos_y}
        out.append(item)
    return out


def ensure_airflow_instance(db: Session, wf: Workflow, dag_run_id: str,
                            logical_date=None, trigger_type: str = "scheduled",
                            triggered_by: str = "airflow") -> TaskInstance:
    """Airflow 节点级回调的实例映射：同一 (workflow, dag_run_id) 幂等复用平台实例。"""
    with _airflow_inst_lock:
        inst = (db.query(TaskInstance)
                  .filter(TaskInstance.workflow_id == wf.id,
                          TaskInstance.external_run_id == dag_run_id).first())
        if inst is None:
            snap = _wf_graph_snapshot(db, wf.id)
            inst = TaskInstance(workflow_id=wf.id, workflow_name=wf.name,
                                trigger_type=trigger_type,
                                logical_date=logical_date or _now_local(),
                                status="waiting", triggered_by=triggered_by,
                                external_run_id=dag_run_id,
                                node_ids=[n["id"] for n in snap],
                                nodes_snapshot=snap)
            db.add(inst)
            db.commit()
        return inst


# ---------------------------------------------------------------- 对外接口

def apply_schedule(db: Session, wf: Workflow):
    """配置变更后调用：让调度引擎与配置一致。"""
    from ..models import WorkflowNode
    if config.SCHEDULER_ENGINE == "airflow":
        nodes = db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf.id).all()
        _airflow_write_config(db, wf, nodes)
        try:
            from . import airflow_client
            airflow_client.patch_dag(_airflow_dag_id(wf), not bool(wf.enabled))
        except Exception:
            pass  # airflow 不可达时不阻塞平台操作
        return
    sched = _get_scheduler()
    _start_poller()
    job_id = f"wf_{wf.id}"
    ok, _ = validate_cron(wf.schedule_cron)
    has_cron = ok and wf.schedule_cron.strip()
    if not wf.enabled or not has_cron:
        if sched.get_job(job_id):
            sched.remove_job(job_id)
        return
    _register_local(sched, wf.id, wf.schedule_cron)


def _trigger_via_airflow(db: Session, wf: Workflow, trigger_type: str,
                         triggered_by: str = "") -> TaskInstance:
    """airflow 模式下的人工触发：交给 Airflow 建 dag_run（节点仍由 factory 回调平台执行）。

    Airflow 不可达/拒绝时**不静默降级为本地执行**——否则 Airflow 侧可能已建 run，
    会造成同工作流双跑；直接把错误抛给调用方（路由转 502）。
    """
    from . import airflow_client
    r = airflow_client.trigger_dag(_airflow_dag_id(wf))
    if not r.get("ok"):
        raise RuntimeError(f"Airflow 触发失败: {r.get('error', '')}")
    run_id = r.get("dag_run_id") or ""
    if not run_id:
        raise RuntimeError("Airflow 未返回 dag_run_id")
    return ensure_airflow_instance(db, wf, run_id, _now_local(),
                                   trigger_type=trigger_type,
                                   triggered_by=triggered_by or trigger_type)


def trigger_workflow(db: Session, wf: Workflow, trigger_type: str = "manual",
                     wait_on_deps: bool = False, triggered_by: str = "") -> TaskInstance:
    if config.SCHEDULER_ENGINE == "airflow":
        return _trigger_via_airflow(db, wf, trigger_type, triggered_by)
    snap = _wf_graph_snapshot(db, wf.id)
    inst = TaskInstance(workflow_id=wf.id, workflow_name=wf.name,
                        trigger_type=trigger_type, logical_date=_now_local(),
                        status="waiting", triggered_by=triggered_by or trigger_type,
                        node_ids=[n["id"] for n in snap],
                        nodes_snapshot=snap)
    db.add(inst)
    db.commit()
    if wait_on_deps:
        ok, _ = task_runner._deps_satisfied(db, wf, inst.logical_date,
                                            strict_date=(trigger_type == "scheduled"))
        if not ok:
            _start_poller()
            return inst
    task_runner.submit_instance(inst.id)
    return inst


def rerun_instance(db: Session, inst: TaskInstance, only_failed: bool = False,
                   triggered_by: str = "") -> TaskInstance:
    """重跑实例。

    airflow 模式且实例由 Airflow 驱动（external_run_id 非空）时，触发一个新的 Airflow
    dag_run（整工作流重跑；only_failed 语义仅本地执行器支持），避免平台本地重跑与
    Airflow 侧状态分叉。其余情况仍走平台执行器。
    """
    if config.SCHEDULER_ENGINE == "airflow" and inst.external_run_id:
        wf = db.get(Workflow, inst.workflow_id)
        if not wf:
            raise ValueError("工作流不存在")
        return _trigger_via_airflow(db, wf, "rerun", triggered_by or "rerun")
    task_runner.submit_instance(inst.id, rerun_failed=only_failed, force=True)
    return inst


def rerun_node(db: Session, run_id: int):
    """重跑单个节点：仅执行该节点所在实例的该节点（平台侧运维动作，force 重新执行）。"""
    from ..models import NodeRun, TaskInstance, WorkflowNode
    run = db.get(NodeRun, run_id)
    if not run:
        raise ValueError("节点运行记录不存在")
    inst = db.get(TaskInstance, run.instance_id)
    node_exists = inst is not None and db.query(WorkflowNode.id).filter(
        WorkflowNode.workflow_id == inst.workflow_id,
        WorkflowNode.id == run.node_id).first()
    if not node_exists:
        # 快照图仍展示历史节点，但执行按当前定义：节点已被删掉时明确报错，避免静默空跑
        raise ValueError("节点已从工作流定义中移除，无法重跑")
    task_runner.submit_instance(run.instance_id, only_node=run_id, force=True)
