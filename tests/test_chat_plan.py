"""计划层单测：规则规划、步骤跟踪、LLM 计划解析、确认回写。"""
import json

from app.services.chat_intent import detect_intent
from app.services.chat_plan import (
    Plan, PlanStep, PlanTracker, plan_llm, plan_rule, progress_of, public_plan,
    resolve_plan_confirm,
)
from app.services.llm import ChatResult


def _ctx():
    return {"datasources": ["demo_source"], "tables": [
        {"name": "orders", "ds_name": "demo_source", "desc": "订单",
         "columns": [{"name": "id", "type": "INTEGER", "comment": ""},
                     {"name": "amount", "type": "REAL", "comment": "金额"}]},
        {"name": "customers", "ds_name": "demo_source", "desc": "客户",
         "columns": [{"name": "id", "type": "INTEGER", "comment": ""}]},
    ], "glossary": [], "last_sql": "", "last_intent": {}, "last_plan": {}}


def _clause(tool, args, is_write=False, missing=None):
    return {"text": f"{tool}", "intent": tool, "tool": tool, "arguments": args,
            "is_write": is_write, "missing": missing or [], "slots": {}}


def test_plan_rule_two_reads():
    intent = detect_intent("查 orders 前5行，再统计 customers 数量", _ctx())
    plan = plan_rule("", _ctx(), intent)
    assert plan is not None and len(plan.steps) == 2
    assert plan.source == "rule"
    assert plan.steps[0].tool == plan.steps[1].tool == "query_data"
    assert "orders" in plan.steps[0].title
    assert "customers" in plan.steps[1].title
    pub = public_plan(plan)
    assert "arguments" not in pub["steps"][0]
    assert pub["progress"]["total"] == 2


def test_plan_rule_dedupe_and_max_four():
    intent = {"clauses": [_clause("query_data", {"sql": "SELECT 1"}),
                          _clause("query_data", {"sql": "SELECT 1"})]}
    assert plan_rule("", _ctx(), intent) is None  # 去重后不足 2 步

    intent = {"clauses": [_clause("query_data", {"sql": f"SELECT {i}"}) for i in range(5)]}
    plan = plan_rule("", _ctx(), intent)
    assert plan is not None and len(plan.steps) == 4


def test_plan_rule_truncates_after_first_write():
    intent = {"clauses": [
        _clause("query_data", {"sql": "SELECT 1"}),
        _clause("create_sync_job", {"source_table": "orders"}, is_write=True),
        _clause("query_data", {"sql": "SELECT 2"}),
    ]}
    plan = plan_rule("", _ctx(), intent)
    assert plan is not None and len(plan.steps) == 2
    assert plan.steps[-1].is_write is True
    assert any("确认后再执行" in w for w in plan.warnings)


def test_plan_rule_skips_clauses_with_missing_slots():
    intent = {"clauses": [_clause("query_data", {"sql": "SELECT 1"}),
                          _clause("run_job", {}, missing=["workflow"])]}
    assert plan_rule("", _ctx(), intent) is None


def test_plan_tracker_matches_by_tool_and_tracks_status():
    plan = Plan(source="rule", reason="", steps=[
        PlanStep("s1", "查询 A", "query_data", is_write=False),
        PlanStep("s2", "查询 B", "query_data", is_write=False),
    ])
    tracker = PlanTracker(plan)
    s1 = tracker.start_for_tool("query_data")
    assert s1.id == "s1" and s1.status == "running" and plan.status == "running"
    tracker.complete(s1, {"summary": "ok", "card": {"type": "table"}},
                     12)
    assert s1.status == "success" and s1.card["type"] == "table"
    s2 = tracker.start_for_tool("query_data")
    assert s2.id == "s2"
    tracker.complete(s2, {"summary": "boom", "error": True}, 5)
    assert plan.status == "partial"
    skipped = tracker.skip_unfinished("已结束")
    assert skipped == []
    assert progress_of(tracker.snapshot()["steps"])["done"] == 1


def test_plan_tracker_extra_step_and_confirm():
    plan = Plan(source="llm", reason="", steps=[
        PlanStep("s1", "查询", "query_data"),
    ])
    tracker = PlanTracker(plan)
    extra = tracker.start_for_tool("monitor_overview")
    assert extra.id == "s2" and "补充步骤" in extra.title
    write = tracker.start_for_tool("create_sync_job")
    tracker.complete(write, {"summary": "请确认", "confirm_token": "t",
                             "card": {"type": "confirm"}}, 9)
    assert write.status == "waiting_confirm" and write.card is None
    assert plan.status == "waiting_confirm"
    snap = tracker.snapshot()
    assert snap["progress"]["waiting_confirm"] == 1
    assert all("arguments" not in s for s in snap["steps"])


def test_plan_partial_when_remaining_steps_skipped():
    plan = Plan(source="llm", reason="", steps=[
        PlanStep("s1", "A", "query_data"),
        PlanStep("s2", "B", "query_data"),
    ])
    tracker = PlanTracker(plan)
    s1 = tracker.start_for_tool("query_data")
    tracker.complete(s1, {"summary": "ok"}, 3)
    tracker.skip_unfinished("模型提前结束")
    assert plan.status == "partial"
    assert [s.status for s in plan.steps] == ["success", "skipped"]


def test_plan_tracker_skips_pending_and_running():
    plan = Plan(source="llm", reason="", steps=[
        PlanStep("s1", "A", "query_data"),
        PlanStep("s2", "B", "query_data"),
    ])
    tracker = PlanTracker(plan)
    tracker.start_for_tool("query_data")
    skipped = tracker.skip_unfinished("未执行")
    assert [s.status for s in skipped] == ["skipped", "skipped"]
    assert plan.status == "skipped"


def _fake_llm(payload):
    class _P:
        def chat(self, messages, tools):
            return ChatResult(content=payload if isinstance(payload, str)
                              else json.dumps(payload, ensure_ascii=False))
    return _P()


ALLOWED = [
    {"name": "query_data", "description": "查数", "parameters": {}},
    {"name": "create_sync_job", "description": "建同步", "parameters": {}},
    {"name": "monitor_overview", "description": "监控", "parameters": {}},
]


def test_plan_llm_valid_json_and_fence():
    payload = {"title": "查询两表", "reason": "用户要两个结果",
               "steps": [{"title": "查 orders", "tool": "query_data"},
                         {"title": "看监控", "tool": "monitor_overview"}]}
    plan, clarify = plan_llm(_fake_llm(json.dumps(payload)), "", "问题", _ctx(), ALLOWED)
    assert plan is not None and len(plan.steps) == 2 and not clarify
    assert plan.source == "llm" and plan.title == "查询两表"
    # ```json 围栏/前后杂文本都能提取
    plan2, _ = plan_llm(_fake_llm("说明\n```json\n" + json.dumps(payload) + "\n```\n结束"),
                        "", "问题", _ctx(), ALLOWED)
    assert plan2 is not None and len(plan2.steps) == 2


def test_plan_llm_invalid_or_unknown_tools():
    plan, clarify = plan_llm(_fake_llm("not json"), "", "q", _ctx(), ALLOWED)
    assert plan is None and clarify == ""
    payload = {"steps": [{"title": "x", "tool": "drop_database"},
                         {"title": "y", "tool": "query_data"}]}
    plan, _ = plan_llm(_fake_llm(payload), "", "q", _ctx(), ALLOWED)
    assert plan is None  # 未知工具被剔除后不足 2 步


def test_plan_llm_truncates_long_and_write_middle():
    payload = {"steps": [{"title": str(i), "tool": "query_data"} for i in range(8)]}
    plan, _ = plan_llm(_fake_llm(payload), "", "q", _ctx(), ALLOWED)
    assert plan is not None and len(plan.steps) == 6
    assert any("超过 6 步" in w for w in plan.warnings)

    payload = {"steps": [
        {"title": "查", "tool": "query_data"},
        {"title": "同步", "tool": "create_sync_job"},
        {"title": "再查", "tool": "query_data"},
    ]}
    plan, _ = plan_llm(_fake_llm(payload), "", "q", _ctx(), ALLOWED)
    assert plan is not None and len(plan.steps) == 2
    assert plan.steps[-1].is_write
    assert any("最后一步" in w for w in plan.warnings)


def test_plan_llm_clarify():
    plan, clarify = plan_llm(_fake_llm({"clarify": "请确认数据源"}), "", "q",
                             _ctx(), ALLOWED)
    assert plan is None and clarify == "请确认数据源"


def test_resolve_plan_confirm_states():
    plan = {"status": "waiting_confirm", "steps": [
        {"id": "s1", "status": "success"},
        {"id": "s2", "status": "waiting_confirm", "is_write": True},
    ]}
    resolve_plan_confirm(plan, True, "已上线")
    assert plan["status"] == "success"
    assert plan["steps"][1]["status"] == "success"
    assert plan["progress"]["done"] == 2

    # 其他只读步骤失败过：确认成功也不能把整体标成 success
    plan = {"status": "waiting_confirm", "steps": [
        {"id": "s1", "status": "error"},
        {"id": "s2", "status": "waiting_confirm", "is_write": True},
    ]}
    resolve_plan_confirm(plan, True, "已上线")
    assert plan["status"] == "partial"

    plan = {"status": "waiting_confirm", "steps": [
        {"id": "s1", "status": "waiting_confirm"}]}
    resolve_plan_confirm(plan, None)
    assert plan["status"] == "cancelled" and plan["steps"][0]["status"] == "skipped"

    plan = {"status": "waiting_confirm", "steps": [
        {"id": "s1", "status": "waiting_confirm"}]}
    resolve_plan_confirm(plan, False, "失败")
    assert plan["status"] == "failed" and plan["steps"][0]["status"] == "error"
