"""任务执行器：工作流实例的拓扑执行、节点分发（datax/sql/python）、日志、血缘。"""
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from typing import List

from sqlalchemy.orm import Session

from ..models import (Workflow, WorkflowNode, TaskInstance, NodeRun,
                      SyncJob, DataSource, LineageEdge)
from .engine_registry import execute_write, get_engine
from . import sqlguard, integ_service

_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="wf-run")
_recompute_lock = threading.Lock()  # Airflow 并行节点回调时实例状态汇总的读-改-写互斥


def _append_log(db: Session, run_id: int, text_: str):
    from sqlalchemy import text as _t
    db.execute(_t("UPDATE sched_node_run SET log = COALESCE(log,'') || :t WHERE id = :i"),
               {"t": text_, "i": run_id})
    db.commit()


def topo_sort(nodes: List[WorkflowNode]) -> List[WorkflowNode]:
    """拓扑排序。upstream 兼容两种历史形态：节点 id（当前约定）与节点名（早期前端存名）。"""
    by_key = {}
    for n in nodes:
        by_key[n.id] = n
        by_key[n.name] = n  # 名字映射（历史数据兼容；同名时后者覆盖，按 name 去重场景可接受）
    indeg = {n.id: 0 for n in nodes}
    children = {n.id: [] for n in nodes}
    for n in nodes:
        # upstream 理论上恒为 list；历史脏数据（标量/对象）按无上游处理，避免迭代 500
        for up in (n.upstream if isinstance(n.upstream, list) else []):
            up_node = by_key.get(up)
            if up_node is not None and up_node.id != n.id:
                indeg[n.id] += 1
                children[up_node.id].append(n.id)
    order, queue = [], [nid for nid, d in indeg.items() if d == 0]
    by_id = {n.id: n for n in nodes}
    while queue:
        nid = queue.pop(0)
        order.append(by_id[nid])
        for ch in children[nid]:
            indeg[ch] -= 1
            if indeg[ch] == 0:
                queue.append(ch)
    if len(order) != len(nodes):
        raise ValueError("工作流节点存在循环依赖")
    return order


def _deps_satisfied(db: Session, wf: Workflow, logical_date: datetime.datetime,
                    strict_date: bool = True) -> (bool, str):
    """跨工作流依赖：上游最近一次实例需 success。

    strict_date=True（定时调度）：还要求上游实例与本实例逻辑日期同一天，
    防止“很久以前手工跑成功一次”永久满足后续每天的定时依赖；
    手工触发/重跑保持宽松语义（只看最近一次成功），避免运维操作被日期卡死。
    """
    for dep_id in (wf.depends_on or []):
        dep_wf = db.get(Workflow, dep_id)
        if not dep_wf:
            continue
        last = (db.query(TaskInstance)
                  .filter(TaskInstance.workflow_id == dep_id)
                  .order_by(TaskInstance.id.desc()).first())
        if not last or last.status != "success":
            return False, f"上游工作流 [{dep_wf.name}] 尚无成功实例"
        if strict_date and logical_date and last.logical_date \
                and last.logical_date.date() != logical_date.date():
            return False, (f"上游工作流 [{dep_wf.name}] 最近成功实例逻辑日期 "
                           f"{last.logical_date.date()} 与本次 {logical_date.date()} 不一致")
    return True, ""


def _parse_datax_rows(output: str) -> int:
    """从 DataX 输出解析写入记录总数（中英文都尝试），解析不到返回 -1。"""
    for pattern in (r"写入记录总数[^\d]*(\d+)",
                    r"记录总数[^\d]*(\d+)",
                    r"Total\s+(\d+)\s+records?",
                    r"writ(?:e|ten)\w*[^\d]*records?[^\d]*(\d+)",
                    r"Total\s+records?[^\d]*(\d+)"):
        m = re.search(pattern, output, re.I)
        if m:
            try:
                return int(m.group(1))
            except (TypeError, ValueError):
                continue
    return -1


def _run_datax_job(db: Session, job: SyncJob, datax_py: str, log, logical_date) -> dict:
    """用 DataX 执行同步任务：运行时渲染 JSON（临时文件 0600，含明文口令，执行后删除）。"""
    from .. import config as _cfg
    t0 = __import__("time").time()
    cols = (job.config or {}).get("columns") or integ_service.auto_columns(db, job)
    src = db.get(DataSource, job.source_datasource_id)
    dst = db.get(DataSource, job.target_datasource_id)
    if not src or not dst:
        raise ValueError("源/目标数据源不存在")
    where = integ_service.build_datax_where(db, job, logical_date)
    rendered = integ_service.render_datax_json(job, src, dst, cols, where_clause=where)
    integ_service.ensure_target_table(db, job, cols, log)
    fd, path = tempfile.mkstemp(prefix="datapilot_datax_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(rendered)
        os.chmod(path, 0o600)
        launcher = _cfg.DATAX_PYTHON or sys.executable
        log(f"[datax] 执行 datax.py（job={job.name}, 增量条件={where or '无'}）")
        proc = subprocess.run(
            [launcher, datax_py, path],
            cwd=os.path.dirname(os.path.dirname(datax_py)),
            capture_output=True, text=True, timeout=_cfg.DATAX_TIMEOUT_S)
        output = (proc.stdout or "") + "\n" + (proc.stderr or "")
        log("[datax] 输出尾部:\n" + output[-4000:])
        if proc.returncode != 0:
            raise ValueError(f"DataX 退出码 {proc.returncode}（详见节点日志）")
        written = _parse_datax_rows(output)
        dur = int((__import__("time").time() - t0) * 1000)
        log(f"[done] DataX 执行完成，写入行数={written}，耗时 {dur}ms")
        return {"written_rows": written, "duration_ms": dur, "datax": True}
    except subprocess.TimeoutExpired:
        raise ValueError(f"DataX 执行超时（{_cfg.DATAX_TIMEOUT_S}s）")
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _exec_datax(db: Session, node: WorkflowNode, log, logical_date) -> dict:
    from .. import config as _cfg
    job_id = (node.config or {}).get("sync_job_id")
    job = db.get(SyncJob, job_id)
    if not job:
        raise ValueError(f"sync_job {job_id} 不存在")
    datax_py = os.path.join(_cfg.DATAX_HOME, "bin", "datax.py") if _cfg.DATAX_HOME else ""
    if datax_py and os.path.isfile(datax_py):
        if integ_service.datax_compatible(job):
            return _run_datax_job(db, job, datax_py, log, logical_date)
        log("[engine] 任务配置（写入模式/合并键/pre-post SQL）超出渲染 JSON 表达能力，回退内置执行器")
    elif _cfg.DATAX_HOME:
        log(f"[engine] DATAX_HOME={_cfg.DATAX_HOME} 下未找到 bin/datax.py，回退内置执行器")
    else:
        log("[engine] 未配置 DATAX_HOME，使用内置执行器")
    return integ_service.run_sync(db, job, limit=None, log=log, logical_date=logical_date)


def _exec_sql(db: Session, node: WorkflowNode, log, logical_date) -> dict:
    import sqlglot as _sg
    from sqlglot import expressions as _exp
    cfg = node.config or {}
    ds = db.get(DataSource, cfg.get("datasource_id"))
    if not ds:
        raise ValueError("SQL 节点数据源不存在")
    sql = (cfg.get("sql") or "").strip()
    target = cfg.get("target_table") or ""
    dialect = sqlguard.dialect_of(ds.type)
    ok, msg = sqlguard.check_etl_sql(sql, target, dialect)
    if not ok:
        raise ValueError(f"SQL 校验失败: {msg}")
    log(f"[sql] 目标={target}\n{sql}")
    # 目标表不存在时自动建表（CTAS LIMIT 0：结构对齐 SELECT 输出）
    from sqlalchemy import inspect as _sa_inspect
    if target.split(".")[-1] not in _sa_inspect(get_engine(ds)).get_table_names():
        st = _sg.parse_one(sql, read=dialect)
        sel0 = st.expression.limit(0).sql(dialect=dialect)
        ctas = f"CREATE TABLE {target} AS {sel0}"
        if ds.type == "clickhouse":
            ctas += " ENGINE = MergeTree ORDER BY tuple()"
        log(f"[ddl] 目标表不存在，自动建表: {ctas[:300]}")
        execute_write(ds, ctas)
    res = execute_write(ds, sql)
    # 血缘
    sources, tgt = sqlguard.extract_sql_lineage(sql, sqlguard.dialect_of(ds.type))
    if tgt:
        # 只替换本节点的边：多 SQL 节点工作流不能相互覆盖血缘
        db.query(LineageEdge).filter(LineageEdge.workflow_id == node.workflow_id,
                                     LineageEdge.job_type == "sql",
                                     LineageEdge.job_id == node.id).delete()
        for s in sources:
            db.add(LineageEdge(source_datasource_id=ds.id, source_table=s,
                               target_datasource_id=ds.id, target_table=tgt,
                               job_type="sql", job_id=node.id, workflow_id=node.workflow_id))
        db.commit()
    return {"rowcount": res.get("rowcount", -1)}


def _exec_python(db: Session, node: WorkflowNode, log, logical_date) -> dict:
    import subprocess, sys, tempfile, os
    script = (node.config or {}).get("script") or ""
    if not script.strip():
        raise ValueError("python 节点脚本为空")
    fd, path = tempfile.mkstemp(suffix=".py")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(script)
        proc = subprocess.run([sys.executable, path], capture_output=True, text=True, timeout=120)
        log(f"[python] stdout:\n{proc.stdout[-4000:]}")
        if proc.returncode != 0:
            raise ValueError(f"脚本退出码 {proc.returncode}: {proc.stderr[-4000:]}")
        return {"stdout_bytes": len(proc.stdout)}
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _refresh_meta(db: Session, node: WorkflowNode, log):
    """节点成功后自动刷新目标数据源元数据（新表自动进资产/地图/血缘）。"""
    try:
        from . import meta_service
        from ..models import MetaTable
        if node.node_type == "sql":
            ds_id = (node.config or {}).get("datasource_id")
        elif node.node_type == "datax":
            job = db.get(SyncJob, (node.config or {}).get("sync_job_id"))
            ds_id = job.target_datasource_id if job else None
        else:
            return
        if not ds_id:
            return
        ds = db.get(DataSource, ds_id)
        if ds:
            meta_service.collect_datasource(db, ds)
            meta_service.meta_index.invalidate()
            log("[meta] 目标数据源元数据已刷新")
    except Exception as e:
        log(f"[meta] 刷新失败（不影响任务）: {e}")


def run_node(db: Session, run: NodeRun, node: WorkflowNode, logical_date: datetime.datetime):
    run.status = "running"
    run.started_at = datetime.datetime.now()
    db.commit()
    log = lambda s: _append_log(db, run.id, str(s) + "\n")
    try:
        if node.node_type == "datax":
            res = _exec_datax(db, node, log, logical_date)
        elif node.node_type == "sql":
            res = _exec_sql(db, node, log, logical_date)
        elif node.node_type == "python":
            res = _exec_python(db, node, log, logical_date)
        else:
            raise ValueError(f"未知节点类型 {node.node_type}")
        run.status = "success"
        if isinstance(res, dict) and "written_rows" in res:
            run.rows_written = int(res.get("written_rows", -1))  # 同步行数（趋势/断流检测）
        log(f"[result] {res}")
        _refresh_meta(db, node, log)
    except Exception as e:
        run.status = "failed"
        log(f"[error] {e}\n{traceback.format_exc()[-3000:]}")
    run.finished_at = datetime.datetime.now()
    run.duration_ms = int((run.finished_at - run.started_at).total_seconds() * 1000)
    db.commit()


def instance_expected_nodes(inst: TaskInstance, db: Session) -> List[int]:
    """实例的期望节点集：优先用创建时快照（node_ids），旧数据回退当前工作流节点。

    JSON 列在 ORM 下已是 list；历史 SQLite 数据可能是 JSON 字符串，两种都兼容。
    """
    ids = inst.node_ids
    if isinstance(ids, str):
        try:
            ids = json.loads(ids)
        except (ValueError, TypeError):
            ids = None
    if ids:
        try:
            return [int(i) for i in ids]
        except (ValueError, TypeError):
            pass
    return [n.id for n in db.query(WorkflowNode)
            .filter(WorkflowNode.workflow_id == inst.workflow_id).all()]


def _recompute_instance_from_nodes(db: Session, inst: TaskInstance):
    """Airflow 节点级回调（only_node 模式）后的实例状态：
    期望节点集全覆盖且全部终态才定终态；有 skipped（未执行）或 failed 即 failed
    （skipped 说明下游未跑，实例不应记成功）。

    并行分支节点会并发回调，读-改-写必须串行化（单进程全局锁；多 worker 部署需换行锁）。
    """
    with _recompute_lock:
        # populate_existing：并发节点回调下，本 session 可能缓存了其他线程写入前的
        # NodeRun 旧对象（expire_on_commit=False），必须以 DB 最新值覆盖后再判定
        runs = (db.query(NodeRun).filter(NodeRun.instance_id == inst.id)
                  .populate_existing().all())
        expected = set(instance_expected_nodes(inst, db))
        covered = {r.node_id for r in runs}
        terminal = [r for r in runs if r.status in ("success", "failed", "skipped")]
        if expected and expected <= covered and len(terminal) == len(runs):
            failed_runs = [r for r in runs if r.status == "failed"]
            ok = not failed_runs and all(r.status == "success" for r in runs)
            inst.status = "success" if ok else "failed"
            # failed 节点取日志；skipped-only 场景保留 fail 收敛端点写入的原因
            inst.error = (failed_runs[-1].log or "")[-2000:] if failed_runs else (inst.error or "")
            inst.finished_at = datetime.datetime.now()
            db.commit()
            if not ok:
                _fire_alerts(db, inst)
        else:
            inst.status = "running"
            db.commit()


def run_instance(instance_id: int, only_node: int = None, rerun_failed: bool = False,
                 force: bool = False):
    """在工作线程中执行实例。

    force=False（Airflow 回调）：节点已 success 时跳过执行，避免重复回调/重试导致
    append 模式重复写；force=True（用户重跑/节点重跑）才强制重新执行。
    """
    from ..db import SessionLocal
    db = SessionLocal()
    try:
        inst = db.get(TaskInstance, instance_id)
        if not inst:
            return
        wf = db.get(Workflow, inst.workflow_id)
        nodes = (db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf.id)
                   .order_by(WorkflowNode.ordinal, WorkflowNode.id).all())
        inst.status = "running"
        inst.started_at = inst.started_at or datetime.datetime.now()
        inst.triggered_by = inst.triggered_by or "scheduler"
        if only_node is None:
            # 完整执行刷新快照（重跑按当前定义）；节点级重跑保留原实例拓扑
            inst.node_ids = [n.id for n in nodes]
            snap = []
            for n in nodes:
                item = {"id": n.id, "name": n.name, "node_type": n.node_type,
                        "upstream": n.upstream if isinstance(n.upstream, list) else []}
                if n.pos_x is not None and n.pos_y is not None:
                    item["position"] = {"x": n.pos_x, "y": n.pos_y}
                snap.append(item)
            inst.nodes_snapshot = snap
        db.commit()
        order = topo_sort(nodes)
        ok, msg = (True, "")
        if inst.trigger_type == "scheduled" and only_node is None:
            ok, msg = _deps_satisfied(db, wf, inst.logical_date, strict_date=True)
            if not ok:
                inst.status = "waiting"
                db.commit()
                db.close()
                return
        existing = {r.node_id: r for r in db.query(NodeRun).filter(NodeRun.instance_id == inst.id)}
        failed = False
        first_error = ""
        for node in order:
            run = existing.get(node.id)
            if rerun_failed and run and run.status == "success":
                continue
            if run is None:
                if only_node is not None:
                    continue  # 节点级执行只跑目标节点（目标 NodeRun 由调用方预建），
                    # 其余无运行记录的节点不得创建/执行（否则下游会被顺带跑掉）
                run = NodeRun(instance_id=inst.id, node_id=node.id, node_name=node.name,
                              node_type=node.node_type, status="waiting")
                db.add(run)
                db.commit()
            elif only_node is not None and run.id != only_node:
                continue
            if only_node is not None and run.status == "success" and not force:
                continue  # 已成功节点：重复回调/重试不重跑（append 模式防重复写）
            if failed and only_node is None:
                run.status = "skipped"
                db.commit()
                continue
            run_node(db, run, node, inst.logical_date)
            db.refresh(run)  # 日志经原生 SQL 追加，刷新后可读
            if run.status == "failed":
                failed = True
                first_error = first_error or (run.log or "")[-2000:]
        if only_node is not None:
            _recompute_instance_from_nodes(db, inst)  # 节点级回调：由全部 NodeRun 汇总
        else:
            inst.status = "failed" if failed else "success"
            inst.error = first_error
            inst.finished_at = datetime.datetime.now()
            db.commit()
            if failed:
                _fire_alerts(db, inst)
    finally:
        db.close()


def _fire_alerts(db: Session, inst: TaskInstance):
    from .alert import fire_failure_alerts
    try:
        fire_failure_alerts(db, inst)
    except Exception:
        pass


def submit_instance(instance_id: int, only_node: int = None, rerun_failed: bool = False,
                    force: bool = False):
    _pool.submit(run_instance, instance_id, only_node, rerun_failed, force)
