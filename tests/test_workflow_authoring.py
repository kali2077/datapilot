"""工作流自然语言编排 + 同步任务生命周期（P0/P1）回归。"""
import uuid

from app.db import SessionLocal
from app.models import (ChatMessage, NodeRun, SyncJob, SyncJobVersion, TaskInstance,
                        User, Workflow, WorkflowNode)
from app.services import integ_service, sched_service, workflow_authoring
from app.services.agent import TOOL_MAP, execute_confirmation

from conftest import H, make_sqlite_ds


def _users():
    db = SessionLocal()
    return (db,
            db.query(User).filter(User.username == "admin").first(),
            db.query(User).filter(User.username == "engineer").first())


def _call(tool, db, user, **kwargs):
    return TOOL_MAP[tool]["handler"](db, user, 0, **kwargs)


def _cleanup_wf(db, admin, wf_id):
    wf = db.get(Workflow, wf_id)
    if wf:
        try:
            workflow_authoring.delete_workflow_impl(db, admin, wf, force=True)
        except Exception:
            db.rollback()
            wf = db.get(Workflow, wf_id)
            if wf:
                db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf.id).delete()
                db.delete(wf)
                db.commit()


def _cleanup_job(db, admin, job_id):
    job = db.get(SyncJob, job_id)
    if not job:
        return
    try:
        if job.status == "published":
            integ_service.offline_job(db, job)
        integ_service.delete_job(db, job)
    except Exception:
        db.rollback()
        wf = db.query(Workflow).filter(Workflow.sync_job_id == job_id).first()
        if wf:
            _cleanup_wf(db, admin, wf.id)
        job = db.get(SyncJob, job_id)
        if job:
            db.delete(job)
            db.commit()


def _two_sql_nodes(src_name, dst_name, suffix):
    return [
        {"name": "ods", "node_type": "sql", "datasource": src_name,
         "target_table": f"dwd_{suffix}",
         "sql": f"INSERT INTO dwd_{suffix} SELECT id, amount FROM orders_{suffix}",
         "upstream": [], "sql_origin": "user"},
        {"name": "dws", "node_type": "sql", "datasource": dst_name,
         "target_table": f"dws_{suffix}",
         "sql": (f"INSERT INTO dws_{suffix} SELECT id, SUM(amount) AS amount "
                 f"FROM dwd_{suffix} GROUP BY id"),
         "upstream": ["ods"], "sql_origin": "ai"},
    ]


def test_create_workflow_validates_and_publishes(client, tokens):
    suffix = uuid.uuid4().hex[:8]
    src = make_sqlite_ds(client, tokens["engineer"], f"wf_src_{suffix}", {
        f"CREATE TABLE orders_{suffix} (id INTEGER, amount REAL)": [(1, 9.9), (2, 5.0)]})
    dst = make_sqlite_ds(client, tokens["engineer"], f"wf_dst_{suffix}", {
        f"CREATE TABLE dwd_{suffix} (id INTEGER, amount REAL)": [(0, 0.0)],
        f"CREATE TABLE dws_{suffix} (id INTEGER, amount REAL)": [(0, 0.0)]})
    db, admin, engineer = _users()
    try:
        nodes = _two_sql_nodes(src["name"], dst["name"], suffix)
        out = _call("create_workflow", db, engineer, name=f"wf_ai_{suffix}",
                    description="AI 编排", schedule_cron="0 4 * * *", nodes=nodes)
        assert not out.get("error"), out
        assert out["card"]["action"] == "publish_workflow"
        assert out["card"]["nodes"][0]["sql_origin"] == "user"
        assert out["card"]["nodes"][1]["sql_origin"] == "ai"
        wf = db.get(Workflow, out["workflow_id"])
        assert wf and wf.enabled is False and wf.schedule_cron == ""
        rows = (db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf.id)
                  .order_by(WorkflowNode.ordinal).all())
        assert [n.name for n in rows] == ["ods", "dws"]
        # 用户 SQL 原样落库
        assert rows[0].config["sql"] == nodes[0]["sql"]
        # 上游名称解析为节点 id
        assert rows[1].upstream == [rows[0].id]
        # 查看详情 + 资源列表
        detail = _call("get_workflow", db, engineer, workflow=wf.name)
        assert detail["card"]["type"] == "workflow"
        assert detail["workflow"]["nodes"][1]["upstream"] == ["ods"]
        listing = _call("list_resources", db, engineer, kind="workflow", limit=50)
        assert listing["card"]["type"] == "list"
        # 确认后启用
        res = execute_confirmation(db, engineer, "publish_workflow", out["card"]["payload"])
        assert not res.get("error"), res
        db.refresh(wf)
        assert wf.enabled is True and wf.schedule_cron == "0 4 * * *"
        enabled_items = (_call("list_resources", db, engineer, kind="workflow",
                               status="enabled", limit=50).get("card") or {}).get("items") or []
        assert any(i["title"] == wf.name for i in enabled_items)
        paused_items = (_call("list_resources", db, engineer, kind="workflow",
                              status="paused", limit=50).get("card") or {}).get("items") or []
        assert all(i["title"] != wf.name for i in paused_items)
    finally:
        db.rollback()
        if "out" in locals():
            _cleanup_wf(db, admin, out["workflow_id"])
        db.close()


def test_create_workflow_rejects_missing_sql_and_allows_skeleton(client, tokens):
    suffix = uuid.uuid4().hex[:8]
    src = make_sqlite_ds(client, tokens["engineer"], f"wf_src2_{suffix}", {
        f"CREATE TABLE orders_{suffix} (id INTEGER, amount REAL)": [(1, 9.9)]})
    db, admin, engineer = _users()
    try:
        bad = _call("create_workflow", db, engineer, name=f"wf_bad_{suffix}", nodes=[
            {"name": "ods", "node_type": "sql", "datasource": src["name"],
             "target_table": f"dwd_{suffix}", "sql": "", "upstream": []}])
        assert bad.get("error")
        assert "缺少 SQL" in bad["summary"]
        assert not db.query(Workflow).filter(Workflow.name == f"wf_bad_{suffix}").first()

        ok = _call("create_workflow", db, engineer, name=f"wf_skel_{suffix}",
                   nodes=[{"name": "ods", "node_type": "sql", "datasource": src["name"],
                           "target_table": f"dwd_{suffix}", "sql": "", "upstream": []}],
                   allow_incomplete=True)
        assert not ok.get("error"), ok
        assert ok["card"]["nodes"][0]["incomplete"] is True
        assert ok["card"]["nodes"][0]["sql_origin"] == ""
        assert ok["card"]["warnings"]
        # 已存在的骨架节点不应阻塞后续增量修改（即使未传 allow_incomplete）
        upd = _call("update_workflow", db, engineer, workflow=ok["workflow_id"],
                    node_additions=[{"name": "mark", "node_type": "python",
                                     "script": "print('ok')"}])
        assert not upd.get("error"), upd
        assert not [i for i in upd["card"].get("issues", [])
                    if i.get("level") == "error"]
        assert len(upd["pending"]["spec"]["nodes"]) == 2
    finally:
        db.rollback()
        if "ok" in locals():
            _cleanup_wf(db, admin, ok["workflow_id"])
        db.close()


def test_workflow_validation_cycle_duplicate_upstream(client, tokens):
    suffix = uuid.uuid4().hex[:8]
    src = make_sqlite_ds(client, tokens["engineer"], f"wf_val_{suffix}", {
        f"CREATE TABLE orders_{suffix} (id INTEGER, amount REAL)": [(1, 9.9)]})
    db, _admin, engineer = _users()
    try:
        spec = workflow_authoring.validate_spec(
            db, name=f"wf_val_{suffix}", nodes=[
                {"name": "a", "node_type": "sql", "datasource": src["name"],
                 "target_table": "t1", "sql": "INSERT INTO t1 SELECT id FROM orders_x",
                 "upstream": ["b"]},
                {"name": "b", "node_type": "sql", "datasource": src["name"],
                 "target_table": "t2", "sql": "INSERT INTO t2 SELECT id FROM orders_x",
                 "upstream": ["a"]},
                {"name": "a", "node_type": "sql", "datasource": src["name"],
                 "target_table": "t3", "sql": "INSERT INTO t3 SELECT id FROM orders_x"},
            ])
        msgs = [i["message"] for i in spec["issues"]]
        assert any("节点名重复" in m for m in msgs)
        assert any("循环依赖" in m for m in msgs)
        bad_up = workflow_authoring.validate_spec(
            db, name=f"wf_val2_{suffix}", nodes=[
                {"name": "a", "node_type": "sql", "datasource": src["name"],
                 "target_table": "t1", "sql": "INSERT INTO t1 SELECT id FROM orders_x",
                 "upstream": ["ghost"]}])
        assert any("上游节点 ghost 不存在" in i["message"] for i in bad_up["issues"])
    finally:
        db.close()


def test_update_workflow_pending_confirmed_via_chat(client, tokens):
    suffix = uuid.uuid4().hex[:8]
    src = make_sqlite_ds(client, tokens["engineer"], f"wf_upd_{suffix}", {
        f"CREATE TABLE orders_{suffix} (id INTEGER, amount REAL)": [(1, 9.9)]})
    dst = make_sqlite_ds(client, tokens["engineer"], f"wf_upd_dst_{suffix}", {
        f"CREATE TABLE dwd_{suffix} (id INTEGER, amount REAL)": [(0, 0.0)]})
    db, admin, engineer = _users()
    h = H(tokens["engineer"])
    try:
        created = _call("create_workflow", db, engineer, name=f"wf_upd_{suffix}", nodes=[
            {"name": "ods", "node_type": "sql", "datasource": src["name"],
             "target_table": f"dwd_{suffix}",
             "sql": f"INSERT INTO dwd_{suffix} SELECT id, amount FROM orders_{suffix}",
             "upstream": [], "sql_origin": "user"}])
        assert not created.get("error"), created
        wf_id = created["workflow_id"]
        new_sql = f"INSERT INTO dwd_{suffix} SELECT id, amount * 2 AS amount FROM orders_{suffix}"
        upd = _call("update_workflow", db, engineer, workflow=wf_id,
                    node_updates=[{"name": "ods", "sql": new_sql, "sql_origin": "user"}])
        assert not upd.get("error"), upd
        assert upd["card"]["action"] == "update_workflow"
        assert upd.get("pending") and upd["pending"]["spec"]["nodes"]
        # 确认前不写库
        node = db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf_id).first()
        assert node.config["sql"] != new_sql
        # 通过对话确认接口应用 pending
        r = client.post("/api/chat/sessions", headers=h)
        sid = r.json()["id"]
        msg = ChatMessage(session_id=sid, role="assistant", content="修改预览",
                          meta={"card": upd["card"], "pending": upd["pending"]},
                          confirm_token="tk_update", confirm_status="pending")
        db.add(msg)
        db.commit()
        r = client.post(f"/api/chat/sessions/{sid}/confirm", headers=h,
                        json={"message_id": msg.id, "token": "tk_update"})
        assert r.status_code == 200, r.text
        db.expire_all()
        node = db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf_id).first()
        assert node.config["sql"] == new_sql
        db.refresh(msg)
        assert "pending" not in (msg.meta or {})
        assert msg.confirm_status == "confirmed"
        # 修改卡中不泄露 pending
        listed = client.get(f"/api/chat/sessions/{sid}/messages", headers=h).json()
        assert all("pending" not in m for m in listed)
        assert listed[-2]["card"]["action"] == "update_workflow"
        # 高级 config 写法也必须被增量修改识别（不能静默忽略）
        new_sql2 = f"INSERT INTO dwd_{suffix} SELECT id, amount * 4 AS amount FROM orders_{suffix}"
        upd2 = _call("update_workflow", db, engineer, workflow=wf_id, node_updates=[
            {"name": "ods", "config": {"sql": new_sql2, "sql_origin": "user"}}])
        assert not upd2.get("error"), upd2
        assert upd2["pending"]["spec"]["nodes"][0]["config"]["sql"] == new_sql2
    finally:
        db.rollback()
        if "wf_id" in locals():
            _cleanup_wf(db, admin, wf_id)
        db.close()


def test_update_workflow_cancel_clears_pending_and_keeps_old(client, tokens):
    suffix = uuid.uuid4().hex[:8]
    src = make_sqlite_ds(client, tokens["engineer"], f"wf_can_{suffix}", {
        f"CREATE TABLE orders_{suffix} (id INTEGER, amount REAL)": [(1, 9.9)]})
    db, admin, engineer = _users()
    h = H(tokens["engineer"])
    try:
        created = _call("create_workflow", db, engineer, name=f"wf_cancel_{suffix}", nodes=[
            {"name": "ods", "node_type": "sql", "datasource": src["name"],
             "target_table": f"dwd_{suffix}",
             "sql": f"INSERT INTO dwd_{suffix} SELECT id, amount FROM orders_{suffix}",
             "upstream": [], "sql_origin": "user"}])
        assert not created.get("error"), created
        wf_id = created["workflow_id"]
        old_sql = db.query(WorkflowNode).filter(
            WorkflowNode.workflow_id == wf_id).first().config["sql"]
        upd = _call("update_workflow", db, engineer, workflow=wf_id,
                    description="new desc")
        assert not upd.get("error"), upd
        r = client.post("/api/chat/sessions", headers=h)
        sid = r.json()["id"]
        msg = ChatMessage(session_id=sid, role="assistant", content="修改预览",
                          meta={"card": upd["card"], "pending": upd["pending"]},
                          confirm_token="tk_cancel", confirm_status="pending")
        db.add(msg)
        db.commit()
        r = client.post(f"/api/chat/sessions/{sid}/cancel", headers=h,
                        json={"message_id": msg.id, "token": "tk_cancel"})
        assert r.status_code == 200, r.text
        db.expire_all()
        db.refresh(msg)
        assert "pending" not in (msg.meta or {})
        wf = db.get(Workflow, wf_id)
        assert wf.description != "new desc"
        assert db.query(WorkflowNode).filter(
            WorkflowNode.workflow_id == wf_id).first().config["sql"] == old_sql
    finally:
        db.rollback()
        if "wf_id" in locals():
            _cleanup_wf(db, admin, wf_id)
        db.close()


def test_create_workflow_depends_on_names_resolve_ids(client, tokens):
    suffix = uuid.uuid4().hex[:8]
    src = make_sqlite_ds(client, tokens["engineer"], f"wf_dep_{suffix}", {
        f"CREATE TABLE orders_{suffix} (id INTEGER, amount REAL)": [(1, 9.9)]})
    db, admin, engineer = _users()
    try:
        a = _call("create_workflow", db, engineer, name=f"wf_dep_a_{suffix}", nodes=[
            {"name": "n1", "node_type": "sql", "datasource": src["name"],
             "target_table": f"t1_{suffix}",
             "sql": f"INSERT INTO t1_{suffix} SELECT id FROM orders_{suffix}"}])
        assert not a.get("error"), a
        b = _call("create_workflow", db, engineer, name=f"wf_dep_b_{suffix}",
                  depends_on=[f"wf_dep_a_{suffix}"], nodes=[
                      {"name": "n2", "node_type": "sql", "datasource": src["name"],
                       "target_table": f"t2_{suffix}",
                       "sql": f"INSERT INTO t2_{suffix} SELECT id FROM orders_{suffix}"}])
        assert not b.get("error"), b
        wb = db.get(Workflow, b["workflow_id"])
        assert wb.depends_on == [a["workflow_id"]]
    finally:
        db.rollback()
        for key in ("b", "a"):
            if key in locals():
                _cleanup_wf(db, admin, locals()[key]["workflow_id"])
        db.close()


def test_chat_create_workflow_tool_end_to_end(client, tokens, monkeypatch):
    from app.services import llm as llm_mod
    from app.services.llm import ChatResult, ToolCall

    suffix = uuid.uuid4().hex[:8]
    src = make_sqlite_ds(client, tokens["engineer"], f"wf_chat_src_{suffix}", {
        f"CREATE TABLE orders_{suffix} (id INTEGER, amount REAL)": [(1, 9.9), (2, 5.0)]})
    make_sqlite_ds(client, tokens["engineer"], f"wf_chat_dst_{suffix}", {
        f"CREATE TABLE dwd_{suffix} (id INTEGER, amount REAL)": [(0, 0.0)]})
    sql = f"INSERT INTO dwd_{suffix} SELECT id, amount FROM orders_{suffix}"
    name = f"wf_chat_{suffix}"

    class _FakeLLM:
        def __init__(self):
            self.round = 0

        def chat(self, messages, tools):
            self.round += 1
            if self.round == 1:
                return ChatResult(tool_calls=[ToolCall("t1", "create_workflow", {
                    "name": name, "schedule_cron": "0 5 * * *",
                    "nodes": [{"name": "ods", "node_type": "sql",
                               "datasource": src["name"],
                               "target_table": f"dwd_{suffix}", "sql": sql,
                               "sql_origin": "user"}]})])
            return ChatResult(content="工作流草稿已创建，请确认。")

    monkeypatch.setattr(llm_mod, "get_llm", lambda: _FakeLLM())
    h = H(tokens["engineer"])
    sid = client.post("/api/chat/sessions", headers=h).json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send", headers=h,
                    json={"text": f"帮我编排一个工作流 {name}"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["card"]["type"] == "confirm", body
    assert body["card"]["action"] == "publish_workflow"
    assert body["card"]["nodes"][0]["sql"] == sql
    assert body["card"]["nodes"][0]["sql_origin"] == "user"
    rc = client.post(f"/api/chat/sessions/{sid}/confirm", headers=h,
                     json={"message_id": body["message_id"], "token": body["confirm_token"]})
    assert rc.status_code == 200, rc.text
    wf = next(w for w in client.get("/api/sched/workflows", headers=h).json()
              if w["name"] == name)
    assert wf["enabled"] is True and wf["schedule_cron"] == "0 5 * * *"
    client.delete(f"/api/sched/workflows/{wf['id']}?force=true", headers=h)


def test_chat_update_workflow_pending_end_to_end(client, tokens, monkeypatch):
    from app.services import llm as llm_mod
    from app.services.llm import ChatResult, ToolCall

    suffix = uuid.uuid4().hex[:8]
    src = make_sqlite_ds(client, tokens["engineer"], f"wf_uchat_src_{suffix}", {
        f"CREATE TABLE orders_{suffix} (id INTEGER, amount REAL)": [(1, 9.9)]})
    db, admin, engineer = _users()
    wf_id = None
    try:
        created = _call("create_workflow", db, engineer, name=f"wf_uchat_{suffix}", nodes=[
            {"name": "ods", "node_type": "sql", "datasource": src["name"],
             "target_table": f"dwd_{suffix}",
             "sql": f"INSERT INTO dwd_{suffix} SELECT id, amount FROM orders_{suffix}",
             "upstream": [], "sql_origin": "user"}])
        assert not created.get("error"), created
        wf_id = created["workflow_id"]
        new_sql = f"INSERT INTO dwd_{suffix} SELECT id, amount * 3 AS amount FROM orders_{suffix}"

        class _FakeLLM:
            def __init__(self):
                self.round = 0

            def chat(self, messages, tools):
                self.round += 1
                if self.round == 1:
                    return ChatResult(tool_calls=[ToolCall("t1", "update_workflow", {
                        "workflow": f"wf_uchat_{suffix}",
                        "node_updates": [{"name": "ods", "sql": new_sql,
                                          "sql_origin": "user"}]})])
                return ChatResult(content="修改预览已生成，请确认。")

        monkeypatch.setattr(llm_mod, "get_llm", lambda: _FakeLLM())
        h = H(tokens["engineer"])
        sid = client.post("/api/chat/sessions", headers=h).json()["id"]
        r = client.post(f"/api/chat/sessions/{sid}/send", headers=h,
                        json={"text": f"把工作流 wf_uchat_{suffix} 的 ods 节点 SQL 改一下"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["card"]["action"] == "update_workflow"
        assert "pending" not in body
        db.expire_all()
        old = db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf_id).first()
        assert old.config["sql"] != new_sql  # 确认前不写库
        rc = client.post(f"/api/chat/sessions/{sid}/confirm", headers=h,
                         json={"message_id": body["message_id"], "token": body["confirm_token"]})
        assert rc.status_code == 200, rc.text
        db.expire_all()
        new = db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf_id).first()
        assert new.config["sql"] == new_sql
        msgs = client.get(f"/api/chat/sessions/{sid}/messages", headers=h).json()
        assert all("pending" not in m for m in msgs)
    finally:
        db.rollback()
        if wf_id:
            _cleanup_wf(db, admin, wf_id)
        db.close()


def test_published_sync_job_guard_and_offline(client, tokens):
    suffix = uuid.uuid4().hex[:8]
    src = make_sqlite_ds(client, tokens["engineer"], f"p0_src_{suffix}", {
        f"CREATE TABLE orders_{suffix} (id INTEGER, amount REAL)": [(1, 9.9), (2, 5.0)]})
    dst = make_sqlite_ds(client, tokens["engineer"], f"p0_dst_{suffix}", {
        "CREATE TABLE marker (x INTEGER)": [(1,)]})
    db, admin, engineer = _users()
    job_name = f"sync_orders_{suffix}_to_ods_{suffix}"
    try:
        job = SyncJob(name=job_name, source_datasource_id=src["id"],
                      source_table=f"orders_{suffix}", target_datasource_id=dst["id"],
                      target_table=f"ods_{suffix}", status="published",
                      owner_id=engineer.id, config={"write_mode": "append", "columns": []})
        db.add(job)
        db.commit()
        old_cfg = dict(job.config)
        out = _call("create_sync_job", db, engineer,
                    source_datasource=src["name"], source_table=f"orders_{suffix}",
                    target_datasource=dst["name"], target_table=f"ods_{suffix}")
        assert out.get("error")
        assert "已发布" in out["summary"]
        db.refresh(job)
        assert job.status == "published" and job.config == old_cfg
        # 下线工具可执行
        card = _call("offline_sync_job", db, engineer, job_name=job_name)
        assert not card.get("error"), card
        res = execute_confirmation(db, engineer, "offline_sync_job", card["card"]["payload"])
        assert not res.get("error"), res
        db.refresh(job)
        assert job.status == "offline"
        # 下线后可正常创建同名草稿
        again = _call("create_sync_job", db, engineer,
                      source_datasource=src["name"], source_table=f"orders_{suffix}",
                      target_datasource=dst["name"], target_table=f"ods_{suffix}")
        assert not again.get("error"), again
        assert "confirm_token" in again
        db.refresh(job)
        assert job.status == "draft"
    finally:
        db.rollback()
        if "job" in locals() and job.id:
            _cleanup_job(db, admin, job.id)
        db.close()


def test_create_etl_invalid_dependency_cleans_draft(client, tokens):
    """非法上游依赖导致建流失败时，草稿工作流与节点都必须清理（防孤儿节点）。"""
    suffix = uuid.uuid4().hex[:8]
    src = make_sqlite_ds(client, tokens["engineer"], f"etl_src_{suffix}", {
        f"CREATE TABLE orders_{suffix} (id INTEGER)": [(1,)],
        f"CREATE TABLE dwd_{suffix} (id INTEGER)": [(0,)]})
    db, _admin, engineer = _users()
    try:
        out = _call("create_etl_job", db, engineer, name=f"etl_bad_{suffix}",
                    datasource=src["name"], target_table=f"dwd_{suffix}",
                    sql=f"INSERT INTO dwd_{suffix} SELECT id FROM orders_{suffix}",
                    depends_on=["ghost_wf"])
        assert out.get("error"), out
        assert "上游依赖无效" in out["summary"]
        assert not db.query(Workflow).filter(Workflow.name == f"etl_bad_{suffix}").first()
        assert not db.query(WorkflowNode).filter(
            WorkflowNode.name == f"dwd_{suffix}_sql").first()
    finally:
        db.close()


def test_confirm_failure_returns_ok_false_and_expires(client, tokens):
    """确认执行失败时接口必须返回 ok=false，消息/计划状态同步为失败。"""
    suffix = uuid.uuid4().hex[:8]
    src = make_sqlite_ds(client, tokens["engineer"], f"wf_fail_{suffix}", {
        f"CREATE TABLE orders_{suffix} (id INTEGER, amount REAL)": [(1, 9.9)]})
    db, admin, engineer = _users()
    h = H(tokens["engineer"])
    sid = client.post("/api/chat/sessions", headers=h).json()["id"]
    try:
        created = _call("create_workflow", db, engineer, name=f"wf_fail_{suffix}", nodes=[
            {"name": "ods", "node_type": "sql", "datasource": src["name"],
             "target_table": f"dwd_{suffix}",
             "sql": f"INSERT INTO dwd_{suffix} SELECT id, amount FROM orders_{suffix}",
             "upstream": [], "sql_origin": "user"}])
        assert not created.get("error"), created
        wf_id = created["workflow_id"]
        upd = _call("update_workflow", db, engineer, workflow=wf_id, description="new desc")
        assert not upd.get("error"), upd
        plan = {"version": 1, "source": "llm", "title": "修改工作流", "status": "waiting_confirm",
                "steps": [{"id": "s1", "title": "修改工作流", "tool": "update_workflow",
                           "is_write": True, "status": "waiting_confirm"}]}
        msg = ChatMessage(session_id=sid, role="assistant", content="修改预览",
                          meta={"card": upd["card"], "pending": upd["pending"], "plan": plan},
                          confirm_token="tk_fail", confirm_status="pending")
        db.add(msg)
        db.commit()
        # 确认前工作流被删除：apply_update 找不到目标，应返回业务失败而不是 200 成功
        workflow_authoring.delete_workflow_impl(db, admin, db.get(Workflow, wf_id), force=True)
        r = client.post(f"/api/chat/sessions/{sid}/confirm", headers=h,
                        json={"message_id": msg.id, "token": "tk_fail"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is False
        assert "失败" in body["summary"] or "不存在" in body["summary"]
        db.expire_all()
        fresh = db.get(ChatMessage, msg.id)
        assert fresh.confirm_status == "expired"
        assert "pending" not in (fresh.meta or {})
        assert fresh.meta["plan"]["status"] == "failed"
        assert fresh.meta["plan"]["steps"][0]["status"] == "error"
    finally:
        db.rollback()
        db.close()


def test_sync_job_rollback_and_delete_tools(client, tokens):
    """离线同步任务可回滚到历史版本，并可经确认卡删除。"""
    suffix = uuid.uuid4().hex[:8]
    src = make_sqlite_ds(client, tokens["engineer"], f"life_src_{suffix}", {
        f"CREATE TABLE orders_{suffix} (id INTEGER)": [(1,)]})
    dst = make_sqlite_ds(client, tokens["engineer"], f"life_dst_{suffix}", {
        "CREATE TABLE marker (x INTEGER)": [(1,)]})
    db, admin, engineer = _users()
    job = None
    job_id = None
    try:
        job = SyncJob(name=f"sync_life_{suffix}", source_datasource_id=src["id"],
                      source_table=f"orders_{suffix}", target_datasource_id=dst["id"],
                      target_table=f"ods_life_{suffix}", status="offline",
                      owner_id=engineer.id, config={"write_mode": "append", "columns": []})
        db.add(job)
        db.flush()
        job_id = job.id
        db.add(SyncJobVersion(job_id=job_id, version=1,
                              config={"write_mode": "overwrite", "columns": []},
                              created_by="engineer"))
        db.commit()
        card = _call("rollback_sync_job", db, engineer, job_name=job.name, version=1)
        assert not card.get("error"), card
        res = execute_confirmation(db, engineer, "rollback_sync_job", card["card"]["payload"])
        assert not res.get("error"), res
        db.refresh(job)
        assert job.config["write_mode"] == "overwrite"
        delcard = _call("delete_sync_job", db, engineer, job_name=job.name)
        assert not delcard.get("error"), delcard
        res = execute_confirmation(db, engineer, "delete_sync_job", delcard["card"]["payload"])
        assert not res.get("error"), res
        assert db.get(SyncJob, job_id) is None
    finally:
        db.rollback()
        if job_id:
            _cleanup_job(db, admin, job_id)
        db.close()


def test_rerun_node_tool_confirm(client, tokens, monkeypatch):
    """节点重跑工具：确认前只校验，确认后调用调度器且传对 run_id。"""
    suffix = uuid.uuid4().hex[:8]
    src = make_sqlite_ds(client, tokens["engineer"], f"rn_src_{suffix}", {
        f"CREATE TABLE orders_{suffix} (id INTEGER)": [(1,)]})
    db, admin, engineer = _users()
    wf_id = None
    try:
        created = _call("create_workflow", db, engineer, name=f"wf_rn_{suffix}", nodes=[
            {"name": "ods", "node_type": "sql", "datasource": src["name"],
             "target_table": f"dwd_{suffix}",
             "sql": f"INSERT INTO dwd_{suffix} SELECT id FROM orders_{suffix}",
             "upstream": [], "sql_origin": "user"}])
        assert not created.get("error"), created
        wf_id = created["workflow_id"]
        node = db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf_id).first()
        inst = TaskInstance(workflow_id=wf_id, workflow_name=f"wf_rn_{suffix}",
                            status="failed", node_ids=[node.id])
        db.add(inst)
        db.flush()
        run = NodeRun(instance_id=inst.id, node_id=node.id, node_name=node.name,
                      status="failed")
        db.add(run)
        db.commit()
        called = []
        monkeypatch.setattr(sched_service, "rerun_node",
                            lambda _db, run_id: called.append(run_id))
        card = _call("rerun_node", db, engineer, instance_id=inst.id, node=node.name)
        assert not card.get("error"), card
        assert card["card"]["action"] == "rerun_node"
        assert called == []  # 确认前不执行
        res = execute_confirmation(db, engineer, "rerun_node", card["card"]["payload"])
        assert not res.get("error"), res
        assert called == [run.id]
    finally:
        db.rollback()
        if wf_id:
            _cleanup_wf(db, admin, wf_id)
        db.close()


def test_delete_workflow_tool_confirm(client, tokens):
    """删除工作流工具：确认前不删除，确认后节点与工作流一并清理。"""
    suffix = uuid.uuid4().hex[:8]
    src = make_sqlite_ds(client, tokens["engineer"], f"wd_src_{suffix}", {
        f"CREATE TABLE orders_{suffix} (id INTEGER)": [(1,)]})
    db, admin, engineer = _users()
    wf_id = None
    try:
        created = _call("create_workflow", db, engineer, name=f"wf_del_{suffix}", nodes=[
            {"name": "ods", "node_type": "sql", "datasource": src["name"],
             "target_table": f"dwd_{suffix}",
             "sql": f"INSERT INTO dwd_{suffix} SELECT id FROM orders_{suffix}",
             "upstream": [], "sql_origin": "user"}])
        assert not created.get("error"), created
        wf_id = created["workflow_id"]
        card = _call("delete_workflow", db, engineer, workflow=wf_id)
        assert not card.get("error"), card
        assert card["card"]["action"] == "delete_workflow"
        assert db.get(Workflow, wf_id) is not None  # 确认前不删除
        res = execute_confirmation(db, engineer, "delete_workflow", card["card"]["payload"])
        assert not res.get("error"), res
        assert db.get(Workflow, wf_id) is None
        assert not db.query(WorkflowNode).filter(
            WorkflowNode.workflow_id == wf_id).first()
    finally:
        db.rollback()
        if wf_id:
            _cleanup_wf(db, admin, wf_id)
        db.close()
