"""审计修复回归：服务 token 鉴权、Airflow 触发/重跑、时区、DataX 真实执行、
版本 JSON 脱敏、多节点血缘、定时依赖日期约束。"""
import datetime
import json
import os
import sqlite3

import pytest

from conftest import H, make_sqlite_ds, wait_instance

from app import config
from app.db import SessionLocal
from app.models import LineageEdge, NodeRun, TaskInstance
from app.services import airflow_client, sched_service, service_auth


@pytest.fixture(autouse=True)
def _reset_service_token_cache():
    service_auth.reset_cache()
    yield
    service_auth.reset_cache()


def _mk_wf(client, tok, name, nodes, **kw):
    payload = {"name": name, "schedule_cron": "", "enabled": False, "nodes": nodes}
    payload.update(kw)
    r = client.post("/api/sched/workflows", headers=H(tok), json=payload)
    assert r.status_code == 200, r.text
    return r.json()


def _nodes(client, tok, wf_id):
    return client.get(f"/api/sched/workflows/{wf_id}", headers=H(tok)).json()["nodes"]


# ---------------------------------------------------------------- 服务 token

def test_service_token_callback_auth(client, tokens, monkeypatch):
    monkeypatch.setattr(config, "PLATFORM_SERVICE_TOKEN", "svc-token-test")
    monkeypatch.setattr(config, "PLATFORM_SERVICE_TOKEN_FILE", "")
    monkeypatch.setattr(config, "AIRFLOW_DAGS_DIR", "")
    wf = _mk_wf(client, tokens["admin"], "af-svc-token", [
        {"name": "s1", "node_type": "python", "config": {"script": "print('svc-ok')"},
         "upstream": []},
    ])
    node = _nodes(client, tokens["admin"], wf["id"])[0]
    body = {"workflow_id": wf["id"], "node_id": node["id"],
            "dag_run_id": "scheduled__svc_token__01", "logical_date": "2026-12-03T02:00:00"}
    # 服务 token（无用户 JWT）可回调
    r = client.post("/api/sched/airflow/run", headers=H("svc-token-test"), json=body)
    assert r.status_code == 200, r.text
    inst_id = r.json()["instance_id"]
    # factory 轮询实例详情也必须接受服务 token（否则 Airflow 任务 401 误判失败）
    r = client.get(f"/api/sched/instances/{inst_id}", headers=H("svc-token-test"))
    assert r.status_code == 200, r.text
    inst = wait_instance(client, tokens["admin"], inst_id, timeout=30)
    assert inst["status"] == "success"
    # 错误 token → 401；viewer JWT → 403
    r = client.post("/api/sched/airflow/run", headers=H("wrong-token"), json=body)
    assert r.status_code == 401
    r = client.post("/api/sched/airflow/run", headers=H(tokens["viewer"]), json=body)
    assert r.status_code == 403
    client.delete(f"/api/sched/workflows/{wf['id']}?force=true", headers=H(tokens["admin"]))


def test_service_token_file_autogen(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "PLATFORM_SERVICE_TOKEN", "")
    monkeypatch.setattr(config, "PLATFORM_SERVICE_TOKEN_FILE", "")
    monkeypatch.setattr(config, "AIRFLOW_DAGS_DIR", str(tmp_path))
    service_auth.reset_cache()
    tok = service_auth.get_service_token()
    assert tok and len(tok) >= 32
    path = tmp_path / service_auth.TOKEN_FILENAME
    assert path.exists() and path.read_text() == tok
    assert service_auth.get_service_token() == tok  # 缓存/复用
    assert service_auth.verify_service_token(tok) is True
    assert service_auth.verify_service_token("nope") is False


def test_service_token_env_syncs_to_shared_file(monkeypatch, tmp_path):
    """显式 PLATFORM_SERVICE_TOKEN 也要落到共享卷，factory 否则读不到。"""
    monkeypatch.setattr(config, "PLATFORM_SERVICE_TOKEN", "env-svc-token")
    monkeypatch.setattr(config, "PLATFORM_SERVICE_TOKEN_FILE", "")
    monkeypatch.setattr(config, "AIRFLOW_DAGS_DIR", str(tmp_path))
    service_auth.reset_cache()
    assert service_auth.get_service_token() == "env-svc-token"
    assert (tmp_path / service_auth.TOKEN_FILENAME).read_text() == "env-svc-token"
    assert service_auth.verify_service_token("env-svc-token") is True


# ---------------------------------------------------------------- Airflow 触发链路

def test_airflow_mode_manual_trigger_goes_through_airflow(client, tokens, monkeypatch,
                                                          tmp_path):
    monkeypatch.setattr(config, "SCHEDULER_ENGINE", "airflow")
    monkeypatch.setattr(config, "AIRFLOW_DAGS_DIR", str(tmp_path))
    calls = []

    def fake_trigger(dag_id):
        calls.append(dag_id)
        return {"ok": True, "dag_run_id": "manual__af_go__01"}

    monkeypatch.setattr(airflow_client, "trigger_dag", fake_trigger)
    monkeypatch.setattr(airflow_client, "patch_dag", lambda *a: {"ok": True})

    wf = _mk_wf(client, tokens["engineer"], "af-go-through", [
        {"name": "g", "node_type": "python", "config": {"script": "print('g')"},
         "upstream": []},
    ], enabled=True)
    r = client.post(f"/api/sched/workflows/{wf['id']}/trigger",
                    headers=H(tokens["engineer"]))
    assert r.status_code == 200, r.text
    assert calls == [f"datapilot_wf_{wf['id']}"]
    inst = client.get(f"/api/sched/instances/{r.json()['instance_id']}",
                      headers=H(tokens["engineer"])).json()
    assert inst["trigger_type"] == "manual"
    assert inst["triggered_by"] == "engineer"
    # Airflow 不可达 → 502（不静默降级本地执行）
    monkeypatch.setattr(airflow_client, "trigger_dag",
                        lambda dag_id: {"ok": False, "error": "down"})
    r = client.post(f"/api/sched/workflows/{wf['id']}/trigger",
                    headers=H(tokens["engineer"]))
    assert r.status_code == 502
    client.delete(f"/api/sched/workflows/{wf['id']}?force=true", headers=H(tokens["engineer"]))


def test_airflow_disabled_workflow_gets_config_immediately(client, tokens, monkeypatch,
                                                           tmp_path):
    """禁用工作流创建后也应立刻落 paused DAG 配置，不必等 5 分钟对账。"""
    monkeypatch.setattr(config, "SCHEDULER_ENGINE", "airflow")
    monkeypatch.setattr(config, "AIRFLOW_DAGS_DIR", str(tmp_path))
    monkeypatch.setattr(airflow_client, "patch_dag", lambda *a: {"ok": True})
    wf = _mk_wf(client, tokens["engineer"], "af-disabled-immediate", [
        {"name": "d", "node_type": "python", "config": {"script": "print(1)"},
         "upstream": []},
    ])  # _mk_wf 默认 enabled=False
    cfg_path = tmp_path / "workflows" / f"wf_{wf['id']}.json"
    assert cfg_path.exists()
    assert json.loads(cfg_path.read_text())["enabled"] is False
    client.delete(f"/api/sched/workflows/{wf['id']}?force=true", headers=H(tokens["engineer"]))


def test_expired_static_token_falls_back(monkeypatch):
    """共享卷 token 过期后不能一直 401，应忽略它以便重新签发。"""
    import base64
    import time
    payload = base64.urlsafe_b64encode(
        json.dumps({"exp": int(time.time()) - 60}).encode()).decode().rstrip("=")
    monkeypatch.setattr(config, "AIRFLOW_TOKEN", f"x.{payload}.y")
    monkeypatch.setattr(config, "AIRFLOW_TOKEN_FILE", "")
    assert airflow_client._static_token() == ""


def test_airflow_trigger_payload_has_logical_date(monkeypatch):
    """Airflow 3.4 dagRuns 要求 logical_date；空 body 会被 422 拒绝。"""
    captured = {}

    def fake_request(method, path, **kwargs):
        captured.update(method=method, path=path, **kwargs)
        return {"ok": True, "dag_run_id": "manual__x"}

    monkeypatch.setattr(airflow_client, "request", fake_request)
    airflow_client.trigger_dag("datapilot_wf_1")
    body = captured["json_body"]
    assert body["logical_date"]
    assert "+" in body["logical_date"] or body["logical_date"].endswith("Z")


def test_parse_datax_rows_formats():
    from app.services.task_runner import _parse_datax_rows
    assert _parse_datax_rows("写入记录总数：7") == 7
    assert _parse_datax_rows("Total 3 records, 12 bytes | Speed 1B/s") == 3
    assert _parse_datax_rows("no summary here") == -1


# ---------------------------------------------------------------- DataX 真实执行

def test_datax_execution_path(client, tokens, monkeypatch, tmp_path):
    home = tmp_path / "datax"
    (home / "bin").mkdir(parents=True)
    (home / "bin" / "datax.py").write_text(
        "import sys\n"
        "assert len(sys.argv) >= 2\n"
        "print('读出记录总数：7')\n"
        "print('写入记录总数：7')\n")
    monkeypatch.setattr(config, "DATAX_HOME", str(home))
    monkeypatch.setattr(config, "DATAX_PYTHON", "")
    monkeypatch.setattr(config, "DATAX_TIMEOUT_S", 30)

    src = make_sqlite_ds(client, tokens["engineer"], "dx_src",
                         {"CREATE TABLE orders (id INTEGER PRIMARY KEY, amt REAL)":
                          [(i, i * 1.0) for i in range(1, 6)]})
    dst = make_sqlite_ds(client, tokens["engineer"], "dx_dst",
                         {"CREATE TABLE m (x INTEGER)": [(1,)]})
    h = H(tokens["engineer"])
    r = client.post("/api/integ/jobs", headers=h, json={
        "name": "sync_datax_path", "source_datasource_id": src["id"], "source_table": "orders",
        "target_datasource_id": dst["id"], "target_table": "ods_dx",
        "config": {"write_mode": "append"}})
    assert r.status_code == 200, r.text
    job_id = r.json()["id"]
    assert client.post(f"/api/integ/jobs/{job_id}/validate", headers=h).json()["ok"]
    r = client.post(f"/api/integ/jobs/{job_id}/publish", headers=h, json={"cron": ""})
    assert r.status_code == 200, r.text
    wf_id = r.json()["workflow_id"]
    r = client.post(f"/api/sched/workflows/{wf_id}/trigger", headers=h)
    inst = wait_instance(client, tokens["engineer"], r.json()["instance_id"], timeout=30)
    assert inst["status"] == "success", inst.get("error")
    assert "[datax]" in inst["nodes"][0]["log"] and "写入行数=7" in inst["nodes"][0]["log"]
    db = SessionLocal()
    try:
        run = db.query(NodeRun).filter(NodeRun.instance_id == inst["id"]).first()
        assert run.rows_written == 7
    finally:
        db.close()
    client.post(f"/api/integ/jobs/{job_id}/offline", headers=h)
    client.delete(f"/api/integ/jobs/{job_id}?force=true", headers=h)
    client.delete(f"/api/datasources/{src['id']}", headers=h)
    client.delete(f"/api/datasources/{dst['id']}", headers=h)


# ---------------------------------------------------------------- 脱敏 / 血缘 / 时区

def test_version_datax_json_masks_password(client, tokens):
    h = H(tokens["engineer"])
    src_path = os.path.join(os.path.dirname(__file__), "_dx_mask_src.db")
    if os.path.exists(src_path):
        os.remove(src_path)
    conn = sqlite3.connect(src_path)
    conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, amt REAL)")
    conn.execute("INSERT INTO orders VALUES (1, 1.0)")
    conn.commit()
    conn.close()
    r = client.post("/api/datasources", headers=h, json={
        "name": "dx_mask_src", "type": "sqlite", "username": "u",
        "password": "secret_pw", "params": {"path": src_path}})
    assert r.status_code == 200, r.text
    src_id = r.json()["id"]
    dst = make_sqlite_ds(client, tokens["engineer"], "dx_mask_dst",
                         {"CREATE TABLE m (x INTEGER)": [(1,)]})
    r = client.post("/api/integ/jobs", headers=h, json={
        "name": "sync_mask_secret", "source_datasource_id": src_id, "source_table": "orders",
        "target_datasource_id": dst["id"], "target_table": "ods_mask",
        "config": {"write_mode": "append"}})
    job_id = r.json()["id"]
    assert client.post(f"/api/integ/jobs/{job_id}/validate", headers=h).json()["ok"]
    assert client.post(f"/api/integ/jobs/{job_id}/publish", headers=h,
                       json={"cron": ""}).status_code == 200
    vers = client.get(f"/api/integ/jobs/{job_id}/versions", headers=h).json()
    r = client.get(f"/api/integ/jobs/{job_id}/versions/{vers[0]['id']}/datax", headers=h)
    datax = r.json()["datax_json"]
    assert "secret_pw" not in datax
    assert '"password": "******"' in datax
    # DataX reader 的 jdbcUrl 是数组，writer 是字符串（写成数组会 No suitable driver）
    content = json.loads(datax)["job"]["content"][0]
    assert isinstance(content["reader"]["parameter"]["connection"][0]["jdbcUrl"], list)
    assert isinstance(content["writer"]["parameter"]["connection"][0]["jdbcUrl"], str)
    assert content["writer"]["parameter"]["driverClassName"] == "org.sqlite.JDBC"
    client.post(f"/api/integ/jobs/{job_id}/offline", headers=h)
    client.delete(f"/api/integ/jobs/{job_id}?force=true", headers=h)
    client.delete(f"/api/datasources/{src_id}", headers=h)
    client.delete(f"/api/datasources/{dst['id']}", headers=h)
    if os.path.exists(src_path):
        os.remove(src_path)


def test_multi_sql_node_lineage_not_overwritten(client, tokens):
    ds = make_sqlite_ds(client, tokens["engineer"], "lin_src",
                        {"CREATE TABLE base (id INTEGER PRIMARY KEY, amt REAL)":
                         [(1, 1.0), (2, 2.0)]})
    h = H(tokens["engineer"])
    wf = _mk_wf(client, tokens["engineer"], "lin_two_sql", [
        {"name": "step1", "node_type": "sql",
         "config": {"datasource_id": ds["id"],
                    "sql": "INSERT INTO t1 SELECT id, amt FROM base",
                    "target_table": "t1"}, "upstream": []},
        {"name": "step2", "node_type": "sql",
         "config": {"datasource_id": ds["id"],
                    "sql": "INSERT INTO t2 SELECT id, amt FROM t1",
                    "target_table": "t2"}, "upstream": ["step1"]},
    ])
    r = client.post(f"/api/sched/workflows/{wf['id']}/trigger", headers=h)
    inst = wait_instance(client, tokens["engineer"], r.json()["instance_id"], timeout=30)
    assert inst["status"] == "success", inst.get("error")
    db = SessionLocal()
    try:
        targets = {e.target_table for e in db.query(LineageEdge)
                   .filter(LineageEdge.workflow_id == wf["id"]).all()}
        assert {"t1", "t2"} <= targets
    finally:
        db.close()
    client.delete(f"/api/sched/workflows/{wf['id']}?force=true", headers=h)
    client.delete(f"/api/datasources/{ds['id']}", headers=h)


def test_next_fire_uses_configured_timezone(monkeypatch):
    monkeypatch.setattr(config, "SCHED_TIMEZONE", "UTC")
    assert sched_service.next_fire_time("0 2 * * *").utcoffset() == datetime.timedelta(0)
    monkeypatch.setattr(config, "SCHED_TIMEZONE", "Asia/Shanghai")
    assert sched_service.next_fire_time("0 2 * * *").utcoffset() == datetime.timedelta(hours=8)


def test_scheduled_deps_require_same_day(client, tokens):
    """定时调度：上游只有昨天成功实例 → waiting；手工触发则不卡日期。"""
    h = H(tokens["admin"])
    up = _mk_wf(client, tokens["admin"], "dep_day_up", [
        {"name": "u", "node_type": "python", "config": {"script": "print('u')"},
         "upstream": []},
    ])
    r = client.post(f"/api/sched/workflows/{up['id']}/trigger", headers=h)
    up_inst = wait_instance(client, tokens["admin"], r.json()["instance_id"])
    assert up_inst["status"] == "success"
    db = SessionLocal()
    try:
        inst = db.get(TaskInstance, up_inst["id"])
        inst.logical_date = datetime.datetime.now() - datetime.timedelta(days=1)
        db.commit()
    finally:
        db.close()
    down = _mk_wf(client, tokens["admin"], "dep_day_down", [
        {"name": "d", "node_type": "python", "config": {"script": "print('d')"},
         "upstream": []},
    ], depends_on=[up["id"]])
    node = _nodes(client, tokens["admin"], down["id"])[0]
    today = datetime.datetime.now().isoformat()
    body = {"workflow_id": down["id"], "node_id": node["id"],
            "dag_run_id": "scheduled__dep_day__01", "logical_date": today,
            "run_type": "scheduled"}
    r = client.post("/api/sched/airflow/run", headers=h, json=body)
    assert r.json()["status"] == "waiting"
    body.update({"dag_run_id": "manual__dep_day__01", "run_type": "manual"})
    r = client.post("/api/sched/airflow/run", headers=h, json=body)
    assert r.json()["status"] == "submitted"
    inst = wait_instance(client, tokens["admin"], r.json()["instance_id"], timeout=30)
    assert inst["status"] == "success"
    client.delete(f"/api/sched/workflows/{down['id']}?force=true", headers=h)
    client.delete(f"/api/sched/workflows/{up['id']}?force=true", headers=h)
