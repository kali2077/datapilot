"""意图识别单测：子句拆分、槽位缺失、追问继承、公开结构。"""
from app.services.chat_intent import detect_intent, public_intent


def _ctx(last_intent=None, last_sql=""):
    return {
        "datasources": ["demo_source", "warehouse"],
        "tables": [
            {"name": "orders", "ds_name": "demo_source", "desc": "订单 流水 GMV",
             "columns": [
                 {"name": "id", "type": "INTEGER", "comment": "主键"},
                 {"name": "city", "type": "TEXT", "comment": "城市"},
                 {"name": "amount", "type": "REAL", "comment": "金额"},
                 {"name": "dt", "type": "TEXT", "comment": "日期"},
             ]},
            {"name": "customers", "ds_name": "warehouse", "desc": "客户 用户",
             "columns": [{"name": "id", "type": "INTEGER", "comment": "主键"}]},
        ],
        "glossary": [{"term": "GMV", "synonyms": "流水,成交额", "definition": "成交金额"}],
        "last_sql": last_sql,
        "last_intent": last_intent or {},
        "last_plan": {},
    }


def test_single_intents():
    cases = {
        "查 demo_source 的 orders 前5行": "query_data",
        "找订单相关的表": "search_metadata",
        "介绍一下表 orders": "get_table_schema",
        "把 orders 每天同步到 ods_orders": "create_sync_job",
        "基于 orders 做 dwd 明细，剔除测试账号，每天凌晨3点跑": "create_etl_job",
        "重跑 sync_orders_to_ods_orders": "rerun_job",
        "看看监控情况": "monitor_overview",
        "立即检查 订单行数监控": "run_monitor_check",
        "你能做什么": "help",
    }
    for text, expected in cases.items():
        intent = detect_intent(text, _ctx())
        assert intent["primary"] == expected, (text, intent)
        assert intent["primary_label"]
        assert intent["complexity"] == "simple", (text, intent)


def test_publish_requires_last_sql():
    intent = detect_intent("把上一条查询发布成API", _ctx())
    assert intent["primary"] == "publish_api"
    assert "query" in intent["missing"] and intent["needs_clarification"]
    intent2 = detect_intent("把上一条查询发布成API",
                            _ctx(last_sql="SELECT * FROM orders"))
    assert intent2["primary"] == "publish_api"
    assert not intent2["needs_clarification"]


def test_multi_step_comma_and_sequence():
    intent = detect_intent("查 orders 前5行，再统计 customers 数量", _ctx())
    assert intent["complexity"] == "multi_step"
    assert len(intent["clauses"]) == 2
    assert [c["intent"] for c in intent["clauses"]] == ["query_data", "query_data"]
    assert intent["labels"] == ["查数"]
    assert intent["slots"]["table"] == "orders"


def test_count_wording_sets_count_subtype():
    intent = detect_intent("统计 customers 的行数", _ctx())
    assert intent["primary"] == "query_data"
    assert intent["slots"]["subtype"] == "count"
    assert intent["clauses"][0]["arguments"]["sql"].upper().startswith("SELECT COUNT")


def test_multi_step_without_punctuation():
    intent = detect_intent("查询 orders 前5行并统计 customers 数量", _ctx())
    assert intent["complexity"] == "multi_step"
    assert len(intent["clauses"]) == 2


def test_multi_step_sequence_with_leading_words():
    # 「先查…，再把…」：逗号两侧需先清洗段首「先/再/把」再判断能否独立识别
    intent = detect_intent(
        "先查 demo_source 的 orders 前 5 行，再把 orders 每天同步到 warehouse 的 ods_orders", _ctx())
    assert intent["complexity"] == "multi_step"
    assert [c["intent"] for c in intent["clauses"]] == ["query_data", "create_sync_job"]
    assert intent["primary"] == "query_data"

    # 无逗号时「再把」也应作为顺序连接拆开
    intent2 = detect_intent(
        "先查 demo_source 的 orders 前 5 行再把 orders 每天同步到 warehouse 的 ods_orders", _ctx())
    assert intent2["complexity"] == "multi_step"
    assert [c["intent"] for c in intent2["clauses"]] == ["query_data", "create_sync_job"]


def test_no_false_split_on_table_name():
    intent = detect_intent("查 orders 前5行", _ctx())
    assert intent["complexity"] == "simple"
    assert len(intent["clauses"]) == 1


def test_workflow_keyword_wins_over_sync_fallback():
    # 明确说「创建工作流」时不能被泛化的「同步」关键词误判为建同步任务
    intent = detect_intent("创建一个工作流把 orders 同步到 ods", _ctx())
    assert intent["primary"] == "create_workflow"
    assert "nodes" in intent["missing"]


def test_resource_list_fallback_carries_kind():
    # 列表询问不能被「同步」关键词误判为建同步任务，且要带上资源类型
    sync = detect_intent("列出所有同步任务", _ctx())
    assert sync["primary"] == "list_resources"
    assert sync["clauses"][0]["arguments"] == {"kind": "sync_job"}
    assert not sync["needs_clarification"]
    wf = detect_intent("有哪些工作流", _ctx())
    assert wf["primary"] == "list_resources"
    assert wf["clauses"][0]["arguments"] == {"kind": "workflow"}


def test_lifecycle_intents_extract_operands():
    # 生命周期动作不能被 RuleLLM 的「暂停/重跑」粗路由吞掉，
    # 且名称要直接提取出来，不能误报缺失。
    cases = {
        "下线同步任务 sync_orders": ("offline_sync_job", "job_name", "sync_orders"),
        "删除同步任务 sync_orders": ("delete_sync_job", "job_name", "sync_orders"),
        "删除工作流 wf_orders": ("delete_workflow", "workflow", "wf_orders"),
        "查看工作流 wf_orders": ("get_workflow", "workflow", "wf_orders"),
    }
    for text, (tool, slot, value) in cases.items():
        intent = detect_intent(text, _ctx())
        assert intent["primary"] == tool, (text, intent)
        assert intent["clauses"][0]["slots"][slot] == value, (text, intent)
        assert intent["clauses"][0]["arguments"][slot] == value, (text, intent)
        assert not intent["needs_clarification"], (text, intent)

    rollback = detect_intent("回滚同步任务 sync_orders 到版本 2", _ctx())
    assert rollback["primary"] == "rollback_sync_job"
    assert rollback["clauses"][0]["arguments"]["job_name"] == "sync_orders"
    assert rollback["clauses"][0]["arguments"]["version"] == 2
    assert not rollback["needs_clarification"]


def test_node_deletion_does_not_delete_whole_workflow():
    intent = detect_intent("删除工作流 wf_orders 里的节点 ods_orders", _ctx())
    assert intent["primary"] == "update_workflow"
    assert "workflow_spec" in intent["missing"]


def test_rerun_node_extracts_instance_and_node():
    intent = detect_intent("重跑实例 12 的节点 ods_orders", _ctx())
    assert intent["primary"] == "rerun_node"
    args = intent["clauses"][0]["arguments"]
    assert args["instance_id"] == 12
    assert args["node"] == "ods_orders"
    assert not intent["needs_clarification"]


def test_lifecycle_intents_report_only_absent_operands():
    offline = detect_intent("下线同步任务", _ctx())
    assert offline["primary"] == "offline_sync_job"
    assert "job_name" in offline["missing"] and offline["needs_clarification"]

    rerun = detect_intent("重跑节点", _ctx())
    assert rerun["primary"] == "rerun_node"
    assert set(rerun["missing"]) >= {"instance", "node"}

    rollback = detect_intent("回滚同步任务 sync_orders", _ctx())
    assert rollback["primary"] == "rollback_sync_job"
    assert "version" in rollback["missing"]

    # 任务名里的 v2 不是回滚版本
    named = detect_intent("回滚同步任务 sync_v2", _ctx())
    assert named["clauses"][0]["arguments"]["job_name"] == "sync_v2"
    assert "version" in named["missing"]


def test_missing_slots():
    q = detect_intent("查一下", _ctx())
    assert q["primary"] == "query_data" and "table" in q["missing"]
    assert q["needs_clarification"] and q["clarify"]

    sync = detect_intent("同步一下数据", _ctx())
    assert sync["primary"] == "create_sync_job"
    assert "source_table" in sync["missing"] and sync["needs_clarification"]

    op = detect_intent("重跑一下", _ctx())
    assert op["primary"] == "rerun_job"
    assert "workflow" in op["missing"] and op["needs_clarification"]


def test_followup_inherits_read_context():
    last = {"primary": "query_data",
            "slots": {"table": "orders", "datasource": "demo_source",
                      "subtype": "count"}}
    intent = detect_intent("再统计一下", _ctx(last_intent=last))
    assert intent["primary"] == "query_data"
    assert intent["followup"] is True
    assert intent["inherited_from"] == "query_data"
    assert intent["slots"]["table"] == "orders"
    assert not intent["needs_clarification"]
    assert intent["clauses"][0]["arguments"]["sql"].upper().startswith("SELECT COUNT")


def test_followup_does_not_inherit_write_intent():
    last = {"primary": "create_sync_job",
            "slots": {"table": "orders", "datasource": "demo_source"}}
    intent = detect_intent("再统计一下", _ctx(last_intent=last))
    assert intent["followup"] is False
    assert intent["needs_clarification"]  # 只读追问不继承写上下文


def test_intent_classification_is_role_independent():
    # detect_intent 不接受 user/role 参数：分类不依赖角色，执行阶段才做权限门控
    import inspect
    from app.services.chat_intent import detect_intent as fn
    assert list(inspect.signature(fn).parameters) == ["text", "ctx"]


def test_public_intent_strips_arguments():
    intent = detect_intent("查 orders 前5行", _ctx())
    assert "arguments" in intent["clauses"][0]
    pub = public_intent(intent)
    assert "arguments" not in pub["clauses"][0]
    assert "slots" in pub and "clauses" in pub
    assert len(pub["clauses"][0]["text"]) <= 200
