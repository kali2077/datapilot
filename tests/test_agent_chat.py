"""AI 对话 e2e 测试（M1/M2 核心链路）。"""
import io
import json

from conftest import H, make_sqlite_ds, wait_instance

ORDERS_DDL = "CREATE TABLE orders (id INTEGER PRIMARY KEY, user_name TEXT, amount REAL, dt TEXT, is_test INTEGER)"


def _rows():
    return [(i, f"用户{i % 6}", i * 10.0, f"2026-10-{(i % 20) + 1:02d}", 1 if i % 9 == 0 else 0)
            for i in range(1, 41)]


def test_chat_query_data(client, tokens):
    make_sqlite_ds(client, tokens["engineer"], "c_src", {ORDERS_DDL: _rows()})
    h = H(tokens["analyst"])
    r = client.post("/api/chat/sessions", headers=h)
    sid = r.json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send", headers=h,
                    json={"text": "查 c_src 的 orders 前5行"})
    assert r.status_code == 200, r.text
    body = r.json()
    card = body["card"]
    assert card["type"] == "table"
    assert len(card["rows"]) == 5
    assert card["sql"].upper().startswith("SELECT")


def test_chat_create_sync_and_confirm(client, tokens):
    src = make_sqlite_ds(client, tokens["engineer"], "c_src2", {ORDERS_DDL: _rows()})
    dst = make_sqlite_ds(client, tokens["engineer"], "c_dst2",
                         {"CREATE TABLE marker (x INTEGER)": [(1,)]})
    h = H(tokens["engineer"])
    r = client.post("/api/chat/sessions", headers=h)
    sid = r.json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send", headers=h,
                    json={"text": "把 c_src2 的 orders 表每天凌晨2点同步到 c_dst2 的 ods_orders"})
    body = r.json()
    assert body["card"]["type"] == "confirm", body["content"]
    # 试跑为校验模式（确认前不写目标表）：只读源验证
    assert body["card"]["trial"]["stats"]["read_rows"] == 40
    assert body["card"]["trial"]["stats"]["written_rows"] == 0
    assert body["confirm_token"]    # 确认上线
    r = client.post(f"/api/chat/sessions/{sid}/confirm", headers=h,
                    json={"message_id": body["message_id"], "token": body["confirm_token"]})
    assert r.status_code == 200, r.text
    assert "已上线" in r.json()["summary"]
    # 工作流存在且启用
    r = client.get("/api/sched/workflows", headers=h)
    assert any(w["name"].endswith("ods_orders") and w["enabled"] for w in r.json())


def test_chat_create_etl_and_run(client, tokens):
    src = make_sqlite_ds(client, tokens["engineer"], "c_src3", {ORDERS_DDL: _rows()})
    dst = make_sqlite_ds(client, tokens["engineer"], "c_dst3",
                         {"CREATE TABLE ods_base (id INTEGER)": [(1,)]})
    h = H(tokens["engineer"])
    r = client.post("/api/chat/sessions", headers=h)
    sid = r.json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send", headers=h,
                    json={"text": "基于 ods_base 做 dwd 明细，剔除测试账号，每天凌晨3点跑"})
    body = r.json()
    assert body["card"]["type"] == "confirm", body["content"]
    assert "EXPLAIN" in body["content"] or "校验通过" in body["content"]
    r = client.post(f"/api/chat/sessions/{sid}/confirm", headers=h,
                    json={"message_id": body["message_id"], "token": body["confirm_token"]})
    assert "已上线" in r.json()["summary"]
    # 触发该 ETL
    r = client.get("/api/sched/workflows", headers=h)
    wf = next(w for w in r.json() if w["name"].startswith("etl_"))
    r = client.post(f"/api/sched/workflows/{wf['id']}/trigger", headers=h)
    inst = wait_instance(client, tokens["engineer"], r.json()["instance_id"])
    assert inst["status"] == "success", inst.get("nodes")


def test_chat_permission_denied_for_analyst(client, tokens):
    make_sqlite_ds(client, tokens["engineer"], "c_src4", {ORDERS_DDL: _rows()})
    make_sqlite_ds(client, tokens["engineer"], "c_dst4",
                   {"CREATE TABLE m (x INTEGER)": [(1,)]})
    h = H(tokens["analyst"])
    r = client.post("/api/chat/sessions", headers=h)
    sid = r.json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send", headers=h,
                    json={"text": "把 c_src4 的 orders 表同步到 c_dst4 的 ods_orders"})
    body = r.json()
    # 工具应被拒绝（错误信息而不是上线）
    assert body.get("error") or "权限不足" in body["content"]


def test_chat_search_metadata(client, tokens):
    h = H(tokens["viewer"])
    r = client.post("/api/chat/sessions", headers=h)
    sid = r.json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send", headers=h,
                    json={"text": "找订单相关的表"})
    body = r.json()
    assert body["card"]["type"] == "tables"
    assert len(body["card"]["tables"]) >= 1


def _parse_sse(text: str):
    """解析 SSE body → 事件列表。"""
    events = []
    for part in text.split("\n\n"):
        for line in part.split("\n"):
            if line.startswith("data: "):
                import json
                events.append(json.loads(line[6:]))
    return events


def test_chat_send_stream_sse(client, tokens):
    """流式端点：SSE 事件序列完整（stage/tool_end/done），落库结果与同步版一致。"""
    make_sqlite_ds(client, tokens["engineer"], "c_stream", {ORDERS_DDL: _rows()})
    h = H(tokens["analyst"])
    r = client.post("/api/chat/sessions", headers=h)
    sid = r.json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send_stream", headers=h,
                    json={"text": "查 c_stream 的 orders 前3行"})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/event-stream")
    events = _parse_sse(r.text)
    types = [e["type"] for e in events]
    assert types[0] == "stage"                      # 上下文检索提示
    assert "stage" in types[1:-1] or "tool_begin" in types  # 思考轮/工具事件
    assert any(e["type"] == "tool_begin" and e["name"] == "query_data" for e in events)
    assert any(e["type"] == "tool_end" and e["name"] == "query_data" for e in events)
    done = events[-1]
    assert done["type"] == "done" and done["message_id"]
    assert done["card"]["type"] == "table" and len(done["card"]["rows"]) == 3
    # 落库校验：消息与同步版一致（用户+助手各一条，助手带卡片）
    r = client.get(f"/api/chat/sessions/{sid}/messages", headers=h)
    msgs = r.json()
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert msgs[-1]["card"]["type"] == "table"


def test_chat_send_stream_errors(client, tokens):
    """流式端点前置校验：会话不存在 / 空文本返回 HTTP 错误而非事件流。"""
    h = H(tokens["analyst"])
    r = client.post(f"/api/chat/sessions/99999/send_stream", headers=h,
                    json={"text": "hi"})
    assert r.status_code == 404
    r = client.post("/api/chat/sessions", headers=h)
    sid = r.json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send_stream", headers=h,
                    json={"text": "   "})
    assert r.status_code == 400


def test_openai_stream_chat_parses_sse(monkeypatch):
    """OpenAICompatLLM.stream_chat：SSE 增量解析 + 流式 tool_calls 分片聚合。"""
    import httpx
    from app.services.llm import OpenAICompatLLM
    lines = [
        'data: {"choices":[{"delta":{"content":"你"}}]}',
        '',
        'data: {"choices":[{"delta":{"content":"好"}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1",'
        '"function":{"name":"query_data","arguments":"{\\"datas"}}]}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
        '"function":{"arguments":"ource\\":\\"db\\"}"}}]}}]}',
        'data: [DONE]',
    ]

    class _FakeResp:
        def raise_for_status(self): pass
        def iter_lines(self): return iter(lines)
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(httpx, "post", lambda url, **kw: _FakeResp())
    llm = OpenAICompatLLM("http://x", "k", "m")
    deltas, result = [], None
    for ev in llm.stream_chat([{"role": "user", "content": "hi"}], []):
        if ev["type"] == "delta":
            deltas.append(ev["text"])
        else:
            result = ev["result"]
    assert "".join(deltas) == "你好"
    assert result.content == "你好"
    assert result.tool_calls[0].name == "query_data"
    assert result.tool_calls[0].arguments == {"datasource": "db"}


def test_chat_stream_with_streaming_llm(client, tokens, monkeypatch):
    """接入流式 provider 后：delta 事件逐段透传，工具链路与落库不变。"""
    from app.services import llm as llm_mod
    from app.services.llm import ChatResult, ToolCall

    class _FakeStreamLLM:
        def __init__(self): self.round = 0
        def stream_chat(self, messages, tools):
            self.round += 1
            if self.round == 1:
                yield {"type": "delta", "text": "正在查询…"}
                yield {"type": "result", "result": ChatResult(tool_calls=[
                    ToolCall("t1", "query_data",
                             {"datasource": "c_stream2", "sql": "SELECT * FROM orders LIMIT 2"})])}
                return
            yield {"type": "delta", "text": "查询完成"}
            yield {"type": "result", "result": ChatResult(content="查询完成，共 2 行。")}

    monkeypatch.setattr(llm_mod, "get_llm", lambda: _FakeStreamLLM())
    make_sqlite_ds(client, tokens["engineer"], "c_stream2", {ORDERS_DDL: _rows()})
    h = H(tokens["analyst"])
    sid = client.post("/api/chat/sessions", headers=h).json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send_stream", headers=h,
                    json={"text": "查 c_stream2 的 orders 前2行"})
    events = _parse_sse(r.text)
    types = [e["type"] for e in events]
    assert "delta" in types
    assert [t for t in types if t == "delta"] == ["delta"] * 2  # 两轮各一段增量
    done = events[-1]
    assert done["type"] == "done"
    assert done["content"] == "查询完成，共 2 行。"
    assert done["card"]["type"] == "table" and len(done["card"]["rows"]) == 2
    assert done["card"]["sql"].upper().startswith("SELECT")


# ---------------- Agent 工具补齐（P2）：TOOL_MAP 直调 + 确认执行 ----------------

def _tool(tok_key, **kwargs):
    """以指定角色直调工具 handler（角色门控在 chat_stream 层，此处测工具本体）。"""
    from app.db import SessionLocal
    from app.models import User
    from app.services import agent
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.username == tok_key).first()
        spec = agent.TOOL_MAP[kwargs.pop("_name")]
        return spec["handler"](db, user, 0, **kwargs)
    finally:
        db.close()


def test_agent_create_monitor_rule(client, tokens):
    from app.db import SessionLocal
    from app.models import MonitorRule, User
    src = make_sqlite_ds(client, tokens["engineer"], "ag_mon_src",
                         {"CREATE TABLE orders (id INTEGER PRIMARY KEY, amt REAL)": [(1, 1.0)]})
    ds_name = src["name"]
    # 确认卡：datasource 名进 payload，datasource_id=-1 占位
    out = _tool("engineer", _name="create_monitor_rule", name="ag-断流", rule_type="sync_halt",
                params={"workflow_name": "wf_demo", "min_rows": 1}, cron="0 7 * * *")
    assert out["card"]["type"] == "confirm" and out["confirm_token"]
    assert out["card"]["payload"]["datasource_id"] == 0
    # cron 非法
    out = _tool("engineer", _name="create_monitor_rule", name="ag-断流2", rule_type="sync_halt",
                params={"workflow_name": "wf_demo"}, cron="bad")
    assert out.get("error")
    # viewer 权限被 chat_stream 拦（此处直接验证 _tool_allowed）
    from app.services.agent import _tool_allowed
    db = SessionLocal()
    try:
        viewer = db.query(User).filter(User.username == "viewer").first()
        assert not _tool_allowed(viewer, "engineer")
    finally:
        db.close()
    # 确认执行：ds 名解析为 id，规则创建 + 调度注册
    from app.services.agent import execute_confirmation
    db = SessionLocal()
    try:
        eng = db.query(User).filter(User.username == "engineer").first()
        payload = {"name": "ag-断流", "rule_type": "sync_halt", "datasource_id": -1,
                   "datasource_name": ds_name, "table_name": "", "column_name": "",
                   "params": {"workflow_name": "wf_demo", "min_rows": 1},
                   "cron": "0 7 * * *", "severity": "warning"}
        res = execute_confirmation(db, eng, "create_monitor_rule", payload)
        assert "已创建" in res["summary"]
        rule = db.query(MonitorRule).filter(MonitorRule.name == "ag-断流").first()
        assert rule and rule.datasource_id == 0 and rule.enabled
        assert rule.group_name == "AI 助手"
    finally:
        db.close()
    client.delete(f"/api/monitor/rules/{rule.id}", headers=H(tokens["admin"]))


def test_agent_compare_trend_changes_reset(client, tokens):
    """compare_data / job_trend / list_asset_changes / reset_target_table 四工具 + 确认执行。"""
    import sqlite3
    src = make_sqlite_ds(client, tokens["engineer"], "ag_cmp_src",
                         {"CREATE TABLE orders (id INTEGER PRIMARY KEY, amt REAL)":
                          [(i, i * 1.0) for i in range(1, 11)]})
    dst = make_sqlite_ds(client, tokens["engineer"], "ag_cmp_dst",
                         {"CREATE TABLE m (x INTEGER)": [(1,)]})
    h = H(tokens["engineer"])
    r = client.post("/api/integ/jobs", headers=h, json={
        "name": "ag_cmp_job", "source_datasource_id": src["id"], "source_table": "orders",
        "target_datasource_id": dst["id"], "target_table": "ods_ag",
        "config": {"write_mode": "append", "upsert_keys": ["id"]}})
    job_id = r.json()["id"]
    r = client.post(f"/api/integ/jobs/{job_id}/publish", headers=h, json={"cron": ""})
    assert r.status_code == 200, r.text
    wf_id = r.json()["workflow_id"]
    r = client.post(f"/api/sched/workflows/{wf_id}/trigger", headers=h)
    wait_instance(client, tokens["engineer"], r.json()["instance_id"])

    # compare_data：一致
    out = _tool("engineer", _name="compare_data", job_name="ag_cmp_job", mode="chunk")
    assert "✅ 源目一致" in out["summary"] and out["card"]["report"]["consistent"]
    # 目标删 3 行 → 差异
    conn = sqlite3.connect(dst["params"]["path"])
    conn.execute("DELETE FROM ods_ag WHERE id > 7")
    conn.commit()
    conn.close()
    out = _tool("engineer", _name="compare_data", job_name="ag_cmp_job", mode="chunk")
    assert "⚠️ 存在差异" in out["summary"]
    assert sum(c["source"] - c["target"] for c in out["card"]["report"]["chunk_diffs"]) == 3

    # job_trend：趋势 + 行数
    out = _tool("viewer", _name="job_trend", job_name="ag_cmp_job")
    assert "最近" in out["summary"] and out["card"]["items"][-1]["rows_written"] >= 7

    # list_asset_changes：先造一条变更（源加列再采集）
    conn = sqlite3.connect(src["params"]["path"])
    conn.execute("ALTER TABLE orders ADD COLUMN region TEXT DEFAULT 'cn'")
    conn.commit()
    conn.close()
    client.post(f"/api/datasources/{src['id']}/collect", headers=h)
    out = _tool("viewer", _name="list_asset_changes", datasource=src["name"])
    assert "column_added" in out["summary"]

    # reset_target_table：确认卡 → 确认执行 → 表清空
    out = _tool("engineer", _name="reset_target_table", job_name="ag_cmp_job")
    assert out["card"]["action"] == "reset_target_table" and out["confirm_token"]
    from app.db import SessionLocal
    from app.models import DataSource, User
    from app.services.agent import execute_confirmation
    from app.services.engine_registry import run_query
    db = SessionLocal()
    try:
        eng = db.query(User).filter(User.username == "engineer").first()
        res = execute_confirmation(db, eng, "reset_target_table",
                                   {"job_id": job_id, "drop": False})
        assert "已重置" in res["summary"]
        ds_obj = db.get(DataSource, dst["id"])
        _, rows, _ = run_query(ds_obj, "SELECT COUNT(*) FROM ods_ag")
        assert rows[0][0] == 0
    finally:
        db.close()
    client.post(f"/api/integ/jobs/{job_id}/offline", headers=h)
    client.delete(f"/api/integ/jobs/{job_id}?force=true", headers=h)


# ---------------- 意图识别 + 多步计划 ----------------

def test_chat_intent_event_and_rule_multi_step(client, tokens):
    """规则模式复合问题：intent → plan → 逐步 plan_step，两张结果卡落库。"""
    make_sqlite_ds(client, tokens["engineer"], "p_multi",
                   {"CREATE TABLE orders (id INTEGER PRIMARY KEY, amount REAL)": [(1, 1.0)],
                    "CREATE TABLE customers (id INTEGER PRIMARY KEY)": [(1,)]})
    h = H(tokens["analyst"])
    sid = client.post("/api/chat/sessions", headers=h).json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send_stream", headers=h,
                    json={"text": "查 p_multi 的 orders 前2行，再统计 customers 数量"})
    events = _parse_sse(r.text)
    types = [e["type"] for e in events]
    assert types[0] == "stage"
    assert types[1] == "intent"
    assert "plan" in types and "plan_step" in types
    intent = events[1]["intent"]
    assert intent["primary"] == "query_data" and intent["complexity"] == "multi_step"
    assert len(intent["clauses"]) == 2
    dones = [e for e in events if e["type"] == "done"]
    assert dones, types
    done = dones[-1]
    assert done["plan"]["source"] == "rule"
    assert [s["status"] for s in done["plan"]["steps"]] == ["success", "success"]
    assert done["plan"]["steps"][0]["card"]["type"] == "table"
    assert done["plan"]["steps"][1]["card"]["type"] == "table"
    assert done["plan"]["progress"]["done"] == 2
    assert done["intent"]["clauses"][0].get("arguments") is None  # 公开结构不泄露参数

    msgs = client.get(f"/api/chat/sessions/{sid}/messages", headers=h).json()
    last = msgs[-1]
    assert last["intent"]["complexity"] == "multi_step"
    assert last["plan"]["progress"]["done"] == 2
    assert last["error"] is False


def test_chat_simple_query_has_intent_but_no_plan(client, tokens):
    make_sqlite_ds(client, tokens["engineer"], "p_simple",
                   {ORDERS_DDL: _rows()})
    h = H(tokens["analyst"])
    sid = client.post("/api/chat/sessions", headers=h).json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send_stream", headers=h,
                    json={"text": "查 p_simple 的 orders 前2行"})
    events = _parse_sse(r.text)
    types = [e["type"] for e in events]
    assert "intent" in types and "plan" not in types
    done = events[-1]
    assert done["intent"]["primary"] == "query_data"
    assert done["intent"]["complexity"] == "simple"
    assert done["plan"] is None


def test_chat_rule_clarification_short_circuit(client, tokens):
    h = H(tokens["analyst"])
    sid = client.post("/api/chat/sessions", headers=h).json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send_stream", headers=h,
                    json={"text": "查一下"})
    events = _parse_sse(r.text)
    types = [e["type"] for e in events]
    assert "tool_begin" not in types and "plan" not in types
    done = events[-1]
    assert done["intent"]["needs_clarification"] is True
    assert "table" in done["intent"]["missing"]
    assert done["content"] and not done["card"]


def test_chat_rule_resource_list_executes(client, tokens):
    """规则模式下无必填参数的只读兜底（资源列表）也应真正执行，而不是只显示意图。"""
    h = H(tokens["analyst"])
    sid = client.post("/api/chat/sessions", headers=h).json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send_stream", headers=h,
                    json={"text": "列出所有工作流"})
    done = _parse_sse(r.text)[-1]
    assert done["intent"]["primary"] == "list_resources"
    assert any(t["name"] == "list_resources" for t in done["tool_trace"])
    assert done["card"]["type"] in ("list", "text")


def test_llm_mode_does_not_force_clarify_for_workflow_spec(client, tokens, monkeypatch):
    """nodes/workflow_spec 是规则兜底提示，LLM 模式不应据此强迫模型追问。"""
    from app.services import llm as llm_mod
    from app.services.llm import ChatResult

    captured = {}

    class _FakeLLM:
        def chat(self, messages, tools):
            captured["system"] = messages[0]["content"]
            return ChatResult(content="请提供节点清单，我来编排。")

    monkeypatch.setattr(llm_mod, "get_llm", lambda: _FakeLLM())
    h = H(tokens["engineer"])
    sid = client.post("/api/chat/sessions", headers=h).json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send", headers=h,
                    json={"text": "帮我编排一个工作流"})
    assert r.status_code == 200, r.text
    assert "【缺失信息】" not in captured["system"]
    assert "本轮缺少" not in captured["system"]


def test_chat_multi_intent_query_and_monitor(client, tokens):
    make_sqlite_ds(client, tokens["engineer"], "p_mix",
                   {ORDERS_DDL: _rows()})
    h = H(tokens["analyst"])
    sid = client.post("/api/chat/sessions", headers=h).json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send_stream", headers=h,
                    json={"text": "查 p_mix 的 orders 有多少行，再看看监控情况"})
    done = _parse_sse(r.text)[-1]
    assert done["intent"]["complexity"] == "multi_step"
    tools = [s["tool"] for s in done["plan"]["steps"]]
    assert tools == ["query_data", "monitor_overview"]
    assert all(s["status"] == "success" for s in done["plan"]["steps"])


class _PlanStreamLLM:
    """规划走 chat()，执行走 stream_chat() 的 fake provider。"""

    def __init__(self, calls):
        self.calls = calls
        self.plan_calls = 0
        self.systems = []
        self.round = 0

    def chat(self, messages, tools):
        self.plan_calls += 1
        self.systems.append(messages[0]["content"])
        payload = {"title": "查询两表", "reason": "拆分两个独立查询",
                   "steps": [{"title": "查 orders", "tool": "query_data"},
                             {"title": "查 customers", "tool": "query_data"}]}
        from app.services.llm import ChatResult
        return ChatResult(content=json.dumps(payload, ensure_ascii=False))

    def stream_chat(self, messages, tools):
        from app.services.llm import ChatResult, ToolCall
        self.round += 1
        if self.round <= len(self.calls):
            ds, sql = self.calls[self.round - 1]
            yield {"type": "result", "result": ChatResult(tool_calls=[
                ToolCall(f"t{self.round}", "query_data", {"datasource": ds, "sql": sql})])}
            return
        yield {"type": "delta", "text": "完成"}
        yield {"type": "result", "result": ChatResult(content="两步查询完成。")}


def test_chat_llm_planner_executes_plan(client, tokens, monkeypatch):
    from app.services import llm as llm_mod
    make_sqlite_ds(client, tokens["engineer"], "p_llm",
                   {ORDERS_DDL: _rows(),
                    "CREATE TABLE customers (id INTEGER PRIMARY KEY)": [(1,)]})
    fake = _PlanStreamLLM([
        ("p_llm", "SELECT * FROM orders LIMIT 2"),
        ("p_llm", "SELECT COUNT(*) AS cnt FROM customers"),
    ])
    monkeypatch.setattr(llm_mod, "get_llm", lambda: fake)
    h = H(tokens["analyst"])
    sid = client.post("/api/chat/sessions", headers=h).json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send_stream", headers=h,
                    json={"text": "查 p_llm 的 orders 前2行，再统计 customers 数量"})
    events = _parse_sse(r.text)
    types = [e["type"] for e in events]
    assert "plan" in types
    done = [e for e in events if e["type"] == "done"][-1]
    assert fake.plan_calls == 1
    assert "执行规划器" in fake.systems[0] and "可用工具" in fake.systems[0]
    assert done["plan"]["source"] == "llm"
    assert [s["status"] for s in done["plan"]["steps"]] == ["success", "success"]
    assert done["content"] == "两步查询完成。"
    assert len([t for t in done["tool_trace"] if t.get("step_id")]) == 2


class _NoChatStreamLLM:
    def __init__(self):
        self.round = 0

    def stream_chat(self, messages, tools):
        from app.services.llm import ChatResult, ToolCall
        self.round += 1
        if self.round == 1:
            yield {"type": "result", "result": ChatResult(tool_calls=[
                ToolCall("t1", "query_data",
                         {"datasource": "p_noplan", "sql": "SELECT * FROM orders LIMIT 2"})])}
            return
        yield {"type": "result", "result": ChatResult(content="查询完成。")}


def test_chat_planner_failure_falls_back_to_loop(client, tokens, monkeypatch):
    from app.services import llm as llm_mod
    make_sqlite_ds(client, tokens["engineer"], "p_noplan", {ORDERS_DDL: _rows()})
    monkeypatch.setattr(llm_mod, "get_llm", lambda: _NoChatStreamLLM())
    h = H(tokens["analyst"])
    sid = client.post("/api/chat/sessions", headers=h).json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send_stream", headers=h,
                    json={"text": "查 p_noplan 的 orders 前2行，再统计 customers 数量"})
    events = _parse_sse(r.text)
    types = [e["type"] for e in events]
    assert "plan" not in types
    assert any(e["type"] == "stage" and "计划生成失败" in e.get("text", "")
               for e in events)
    done = events[-1]
    assert done["content"] == "查询完成。"
    assert done["card"]["type"] == "table"


def test_chat_plan_write_confirm_and_cancel(client, tokens):
    # 用独立表名，避免与前面用例已上线并占用同名同步任务（sync_orders_to_ods_orders）；
    # 同时避免名字里包含 orders 而被规则引擎的子串匹配命中旧表。
    src_ddl = ORDERS_DDL.replace("orders", "sales_pwr")
    src = make_sqlite_ds(client, tokens["engineer"], "p_wr_src", {src_ddl: _rows()})
    make_sqlite_ds(client, tokens["engineer"], "p_wr_dst",
                   {"CREATE TABLE marker (x INTEGER)": [(1,)]})
    h = H(tokens["engineer"])
    sid = client.post("/api/chat/sessions", headers=h).json()["id"]
    text = "查 p_wr_src 的 sales_pwr 前2行，再把 p_wr_src 的 sales_pwr 同步到 p_wr_dst 的 ods_sales_pwr"
    r = client.post(f"/api/chat/sessions/{sid}/send_stream", headers=h,
                    json={"text": text})
    done = _parse_sse(r.text)[-1]
    assert done["plan"]["status"] == "waiting_confirm"
    assert done["plan"]["steps"][-1]["status"] == "waiting_confirm"
    assert done["confirm_token"] and done["card"]["type"] == "confirm"

    # 确认后原消息计划同步为 success
    rc = client.post(f"/api/chat/sessions/{sid}/confirm", headers=h,
                     json={"message_id": done["message_id"], "token": done["confirm_token"]})
    assert rc.status_code == 200, rc.text
    msgs = client.get(f"/api/chat/sessions/{sid}/messages", headers=h).json()
    msg = next(m for m in msgs if m["id"] == done["message_id"])
    assert msg["plan"]["status"] == "success"
    assert msg["plan"]["steps"][-1]["status"] == "success"

    # 已确认的消息不能被迟到的取消请求翻回 cancelled
    rc_stale = client.post(f"/api/chat/sessions/{sid}/cancel", headers=h,
                           json={"message_id": done["message_id"],
                                 "token": done["confirm_token"]})
    assert rc_stale.status_code == 400, rc_stale.text
    msgs = client.get(f"/api/chat/sessions/{sid}/messages", headers=h).json()
    msg = next(m for m in msgs if m["id"] == done["message_id"])
    assert msg["plan"]["status"] == "success"
    assert msg["confirm_status"] == "confirmed"

    # 确认消息插入后，上一轮 SQL 仍可被「发布 API」复用（回溯最近 8 条 meta）
    r2 = client.post(f"/api/chat/sessions/{sid}/send", headers=h,
                     json={"text": "把上一条查询发布成API"})
    body2 = r2.json()
    assert body2["card"]["type"] == "confirm", body2["content"]
    assert body2["card"]["action"] == "publish_api"

    # 另一个会话取消：计划步骤 skipped / 整体 cancelled。
    # 目标表换一个，避免命中「已发布同步任务不可覆盖」保护（同一任务名已上线）。
    sid2 = client.post("/api/chat/sessions", headers=h).json()["id"]
    text2 = text.replace("ods_sales_pwr", "ods_sales_pwr_cancel")
    r3 = client.post(f"/api/chat/sessions/{sid2}/send_stream", headers=h,
                     json={"text": text2})
    done3 = _parse_sse(r3.text)[-1]
    client.post(f"/api/chat/sessions/{sid2}/cancel", headers=h,
                json={"message_id": done3["message_id"], "token": done3["confirm_token"]})
    msgs3 = client.get(f"/api/chat/sessions/{sid2}/messages", headers=h).json()
    msg3 = next(m for m in msgs3 if m["id"] == done3["message_id"])
    assert msg3["plan"]["status"] == "cancelled"
    assert msg3["plan"]["steps"][-1]["status"] == "skipped"


def test_chat_plan_permission_denied_for_analyst(client, tokens):
    make_sqlite_ds(client, tokens["engineer"], "p_perm_src", {ORDERS_DDL: _rows()})
    make_sqlite_ds(client, tokens["engineer"], "p_perm_dst",
                   {"CREATE TABLE m (x INTEGER)": [(1,)]})
    h = H(tokens["analyst"])
    sid = client.post("/api/chat/sessions", headers=h).json()["id"]
    text = "查 p_perm_src 的 orders 前2行，再把 p_perm_src 的 orders 同步到 p_perm_dst 的 ods_orders"
    r = client.post(f"/api/chat/sessions/{sid}/send_stream", headers=h,
                    json={"text": text})
    done = _parse_sse(r.text)[-1]
    assert done["plan"]["status"] == "partial"
    assert done["plan"]["steps"][0]["status"] == "success"
    assert done["plan"]["steps"][1]["status"] == "error"
    assert "权限不足" in done["plan"]["steps"][1]["summary"]
    assert not done["confirm_token"]


def test_execute_tool_call_rejects_second_confirm_in_same_round(client):
    from app.db import SessionLocal
    from app.models import User
    from app.services.agent import _execute_tool_call
    from app.services.llm import ToolCall
    db = SessionLocal()
    try:
        eng = db.query(User).filter(User.username == "engineer").first()
        state = {"used": False, "result": None}
        out1, _ = _execute_tool_call(db, eng, 0, ToolCall(
            "t1", "create_monitor_rule",
            {"name": "p_guard_rule", "rule_type": "sync_halt",
             "params": {"workflow_name": "x"}}), state)
        assert out1.get("confirm_token") and state["used"]
        out2, _ = _execute_tool_call(db, eng, 0, ToolCall(
            "t2", "create_monitor_rule",
            {"name": "p_guard_rule2", "rule_type": "sync_halt"}), state)
        assert out2["error"] and "同一轮" in out2["summary"]
    finally:
        db.close()


def test_chat_context_continuity_followup(client, tokens):
    make_sqlite_ds(client, tokens["engineer"], "p_ctx", {ORDERS_DDL: _rows()})
    h = H(tokens["analyst"])
    sid = client.post("/api/chat/sessions", headers=h).json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send", headers=h,
                    json={"text": "查 p_ctx 的 orders 有多少行"})
    assert r.status_code == 200
    r2 = client.post(f"/api/chat/sessions/{sid}/send_stream", headers=h,
                     json={"text": "再统计一下"})
    done = _parse_sse(r2.text)[-1]
    assert done["intent"]["followup"] is True
    assert done["intent"]["inherited_from"] == "query_data"
    assert "COUNT" in (done["card"].get("sql") or "").upper()


def test_chat_rule_query_quality_with_columns(client, tokens):
    make_sqlite_ds(client, tokens["engineer"], "p_quality",
                   {"CREATE TABLE orders (id INTEGER PRIMARY KEY, city TEXT, amount REAL, dt TEXT)":
                    [(i, ["北京", "上海"][i % 2], i * 1.0, f"2026-01-{i:02d}")
                     for i in range(1, 21)]})
    h = H(tokens["analyst"])
    sid = client.post("/api/chat/sessions", headers=h).json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send", headers=h,
                    json={"text": "统计 p_quality 的 orders 按 city 的 amount Top10"})
    card = r.json()["card"]
    sql = card["sql"].upper()
    assert "SUM(" in sql and "GROUP BY" in sql and "ORDER BY" in sql
    assert "ORDERS" in sql
    # 与样例查询不同：不再退化成 SELECT * LIMIT
    r2 = client.post(f"/api/chat/sessions/{sid}/send", headers=h,
                     json={"text": "查 p_quality 的 orders 前10行"})
    assert r2.json()["card"]["sql"].upper().startswith("SELECT *")


def test_chat_search_all_tables_empty_keyword(client, tokens):
    h = H(tokens["viewer"])
    sid = client.post("/api/chat/sessions", headers=h).json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send", headers=h,
                    json={"text": "平台里有哪些数据表"})
    body = r.json()
    assert body["card"]["type"] == "tables", body["content"]
    assert len(body["card"]["tables"]) >= 1


def test_chat_attachment_only_fallback_text(client, tokens):
    tok = tokens["analyst"]
    sid = client.post("/api/chat/sessions", headers=H(tok)).json()["id"]
    files = {"file": ("note.txt", io.BytesIO("附件内容".encode()), "text/plain")}
    att = client.post(f"/api/chat/sessions/{sid}/attachments", headers=H(tok),
                      files=files).json()
    r = client.post(f"/api/chat/sessions/{sid}/send", headers=H(tok),
                    json={"text": "请分析附件", "attachments": [att["id"]]})
    assert r.status_code == 200, r.text
    # 空文本仍被接口层拒绝（前端负责补兜底文案）
    r2 = client.post(f"/api/chat/sessions/{sid}/send", headers=H(tok),
                     json={"text": "   ", "attachments": [att["id"]]})
    assert r2.status_code == 400


def test_agent_create_sync_job_new_params(client, tokens, monkeypatch):
    """fake LLM 触发 create_sync_job 新参数（time_range/upsert_keys/retries）→ config 透传。"""
    from app.services import llm as llm_mod
    from app.services.llm import ChatResult, ToolCall

    class _FakeLLM:
        def __init__(self): self.round = 0
        def chat(self, messages, tools):
            self.round += 1
            if self.round == 1:
                return ChatResult(tool_calls=[ToolCall("t1", "create_sync_job", {
                    "source_datasource": "ag_param_src", "source_table": "orders",
                    "target_datasource": "ag_param_dst", "target_table": "ods_param",
                    "increment_enabled": True, "increment_column": "dt",
                    "increment_mode": "time_range", "increment_expr": "${bizdate}",
                    "upsert_keys": ["id"], "retries": 3, "retry_delay_minutes": 10})])
            return ChatResult(content="草稿已创建，请确认。")

    monkeypatch.setattr(llm_mod, "get_llm", lambda: _FakeLLM())
    make_sqlite_ds(client, tokens["engineer"], "ag_param_src",
                   {"CREATE TABLE orders (id INTEGER PRIMARY KEY, dt TEXT)":
                    [(1, "2026-01-01")]})
    make_sqlite_ds(client, tokens["engineer"], "ag_param_dst",
                   {"CREATE TABLE m (x INTEGER)": [(1,)]})
    h = H(tokens["engineer"])
    sid = client.post("/api/chat/sessions", headers=h).json()["id"]
    r = client.post(f"/api/chat/sessions/{sid}/send", headers=h,
                    json={"text": "建一个 ag_param_src orders 到 ag_param_dst ods_param 的同步"})
    assert r.status_code == 200
    card = r.json()["card"]
    assert card["type"] == "confirm"
    assert "time_range" in (card["display"]["增量"] or "") or "按表达式" in card["display"]["增量"]
    assert "合并键: id" in card["display"]["写入模式"]
    # config 透传
    r = client.get("/api/integ/jobs", headers=h)
    job = next(j for j in r.json() if j["name"] == "sync_orders_to_ods_param")
    cfg = job["config"]
    assert cfg["increment"]["mode"] == "time_range" and cfg["increment"]["expr"] == "${bizdate}"
    assert cfg["upsert_keys"] == ["id"] and cfg["retries"] == 3 and cfg["retry_delay_minutes"] == 10
    client.delete(f"/api/integ/jobs/{job['id']}", headers=h)


def test_can_direct_clause_checks_actual_arguments():
    from app.services.agent import _can_direct_clause

    # 有必填参数的 confirm 工具，只要参数齐全即可直接生成确认卡（不会越过 HITL）
    assert _can_direct_clause({
        "tool": "delete_workflow", "arguments": {"workflow": "wf_x"}, "missing": []})
    assert _can_direct_clause({
        "tool": "offline_sync_job", "arguments": {"job_name": "sync_x"}, "missing": []})
    assert _can_direct_clause({
        "tool": "rerun_node", "arguments": {"instance_id": 7, "node": "ods"}, "missing": []})
    # 参数缺失/为空时不直接执行，交给追问或下一轮
    assert not _can_direct_clause({
        "tool": "delete_workflow", "arguments": {}, "missing": []})
    assert not _can_direct_clause({
        "tool": "rollback_sync_job", "arguments": {"job_name": "sync_x"}, "missing": []})
    assert not _can_direct_clause({
        "tool": "get_workflow", "arguments": {"workflow": ""}, "missing": []})
