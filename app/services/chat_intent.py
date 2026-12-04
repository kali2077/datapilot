"""问数意图识别：把自然语言拆成可执行子句，输出稳定的意图/槽位结构。

设计原则：
- 复用 RuleLLM 的确定性路由，不维护第二套正则；配置 LLM 时该结果作为
  「系统如何理解问题」的显式展示与规划输入，执行仍由 Agent/规划器负责。
- 意图 key 统一使用工具名（query_data / create_sync_job ...），help/unknown
  为两个非工具意图；UI 通过 labels 展示中文。
- 对外/落库前调用 public_intent()：剥离内部 arguments，截断子句文本。
"""
import re
from typing import Optional

from .llm import RuleLLM

LABELS = {
    "query_data": "查数",
    "search_metadata": "找表",
    "get_table_schema": "看表结构",
    "create_sync_job": "建同步",
    "create_etl_job": "建ETL",
    "create_workflow": "建工作流",
    "update_workflow": "改工作流",
    "delete_workflow": "删工作流",
    "get_workflow": "看工作流",
    "list_resources": "资源列表",
    "offline_sync_job": "下线同步",
    "delete_sync_job": "删同步",
    "rollback_sync_job": "回滚同步",
    "rerun_node": "重跑节点",
    "run_job": "调度运维",
    "pause_job": "调度运维",
    "resume_job": "调度运维",
    "rerun_job": "调度运维",
    "get_instance_detail": "调度运维",
    "monitor_overview": "监控",
    "run_monitor_check": "监控",
    "publish_api": "发布API",
    "compare_data": "数据比对",
    "job_trend": "任务趋势",
    "list_asset_changes": "资产变更",
    "reset_target_table": "重置目标表",
    "create_monitor_rule": "建监控规则",
    "help": "帮助",
    "unknown": "自由问答",
}

# 不继承上一轮表名的写意图（追问只继承只读上下文，避免误改生产）
_WRITE_INTENTS = {
    "create_sync_job", "create_etl_job", "create_workflow", "update_workflow",
    "delete_workflow", "offline_sync_job", "delete_sync_job", "rollback_sync_job",
    "rerun_node", "run_job", "pause_job", "resume_job",
    "rerun_job", "publish_api", "reset_target_table", "create_monitor_rule",
}

_HELP_TEXTS = {"帮助", "help", "Help", "你能做什么", "你会什么", "指令", "指令示范"}

# 顺序连接词仅在后面紧跟动作时拆句，避免把表名/字段名里的「并/再」误拆
_SEQUENCE_RE = re.compile(
    r"\s*(?:然后|接着|之后|另外|同时|并且|再|并)\s*"
    r"(?=查|看|统计|找|搜索|介绍|同步|导入|创建|建|发布|重跑|重新跑|暂停|恢复|"
    r"触发|检查|对比|比较|分析|展示|给我|把|删除|删掉|移除|下线|回滚|重试)"
)

_CLEAN_LEAD_RE = re.compile(
    r"^(?:先|请|帮我|麻烦|然后|接着|之后|再|并|另外|同时|并且)\s*"
)

_MISSING_TEXT = {
    "table": "请告诉我要查询的表名或数据源。",
    "source_table": "请告诉我要同步的源表名。",
    "target": "请告诉我要写入的目标表名。",
    "workflow": "请告诉我要操作的工作流名称。",
    "rule": "请告诉我要检查的监控规则名称。",
    "query": "会话里还没有可发布的查询，请先执行一次查数。",
    "job_name": "请告诉我要操作的同步任务名称。",
    "instance": "请告诉我要诊断的实例编号。",
    "node": "请告诉我要重跑的节点名称。",
    "version": "请告诉我要回滚到的版本号（如 v2）。",
    "nodes": ("请提供节点清单（节点名 / 类型 / 数据源 / 目标表 / SQL / 上游）。"
              "多节点自然语言编排需要配置大模型；未配置时请按上述结构一次说明。"),
    "workflow_spec": "请说明要修改的工作流及具体改动（名称、调度、依赖或节点 SQL）。",
}


def _clean_segment(text: str) -> str:
    s = (text or "").strip(" \t\r\n，,；;。:：？?")
    while True:
        nxt = _CLEAN_LEAD_RE.sub("", s, count=1)
        if nxt == s:
            break
        s = nxt
    return s.strip(" ，,；;。:：")


def _limit(text: str, default: int = 10) -> int:
    m = re.search(r"(?:top|前)\s*(\d+)", (text or "").lower())
    return int(m.group(1)) if m else default


def _time_range(text: str) -> str:
    m = re.search(r"(最近|近|过去)\s*(\d+)\s*(天|日|周|月|年)", text or "")
    return m.group(0) if m else ""


def _subtype_explicit(text: str) -> Optional[str]:
    t = (text or "").lower()
    if re.search(r"前\s*\d+行|前\s*\d+条|样例|示例", t):
        return "sample"
    if re.search(r"top\s*\d+|前\s*\d+名", t):
        return "topn"
    if re.search(r"每天|按天|每日|趋势|走势", t):
        return "trend"
    if re.search(r"多少(行|条|个|单|订单|用户)|行数|条数|记录数|总数|总量|count", t):
        return "count"
    if re.search(r"统计|汇总|合计|平均|按.+(分组|统计)", t):
        return "aggregate"
    return None


def _subtype(text: str) -> str:
    return _subtype_explicit(text) or "sample"


def _version(text: str) -> int:
    # 只认显式版本说法，避免把任务名里的 sync_v2 误当成回滚版本。
    t = text or ""
    m = re.search(r"(?:版本|version)\s*[:：]?\s*v?\s*(\d+)", t, re.I)
    if not m:
        m = re.search(r"回滚(?:到|至)?\s*v?\s*(\d+)", t, re.I)
    if not m:
        m = re.search(r"第\s*(\d+)\s*版", t)
    return int(m.group(1)) if m else 0


def _instance_id(text: str) -> int:
    m = re.search(r"实例\s*[#＃]?\s*(\d+)", text or "")
    return int(m.group(1)) if m else 0


def _node_name(text: str) -> str:
    m = re.search(r"节点\s*[:：]?\s*([A-Za-z0-9_一-龥-]+)", text or "")
    return m.group(1) if m else ""


def _operand(router: RuleLLM, text: str) -> str:
    """提取工作流/同步任务名：优先显式「工作流 X / 任务 X」，再退回路由器规则。"""
    t = text or ""
    m = re.search(r"[「'\"]([^」'\"]+)[」'\"]", t)
    if m:
        return m.group(1).strip()
    m = re.search(r"(?:工作流|同步任务|任务)\s*[:：]?\s*([A-Za-z0-9_一-龥.-]+)", t)
    if m:
        return m.group(1)
    return (router.extract_name(t) or "").strip()


def _specific_lifecycle(seg: str, router: RuleLLM) -> Optional[tuple]:
    """生命周期动作优先于 RuleLLM 的粗粒度路由。

    RuleLLM 把「下线/重跑」统一映射到工作流暂停/重跑；若用户明确说的是
    同步任务下线或节点重跑，必须先识别为专用工具，否则会操作到伴侣工作流。
    返回 (tool, args)；参数从文本显式提取，缺失项交给 _clause_slots 追问。
    """
    t = seg or ""
    low = t.lower()
    if re.search(r"重跑节点|重试节点", t) or ("重跑" in t and "节点" in t):
        return "rerun_node", {"instance_id": _instance_id(t), "node": _node_name(t)}
    if re.search(r"下线", t) and re.search(r"同步任务|sync_|sync\b", low):
        return "offline_sync_job", {"job_name": _operand(router, t)}
    if re.search(r"删除|删掉", t) and re.search(r"同步任务|sync_", low):
        return "delete_sync_job", {"job_name": _operand(router, t)}
    if "回滚" in t and re.search(r"同步|任务|sync", low):
        return "rollback_sync_job", {"job_name": _operand(router, t),
                                     "version": _version(t)}
    # 「删除工作流 X」= 删整个工作流；出现「节点」时更可能是删节点，
    # 交给 update_workflow 追问改动，避免误触整条工作流删除。
    if re.search(r"删除|删掉", t) and "工作流" in t and \
            not re.search(r"节点|node", t, re.I):
        return "delete_workflow", {"workflow": _operand(router, t)}
    if re.search(r"查看工作流|工作流详情|看看.*工作流", t):
        return "get_workflow", {"workflow": _operand(router, t)}
    return None


def _args_from_slots(tool: str, slots: dict, base: dict = None) -> dict:
    """把槽位里提取到的名称/编号补进工具参数，供规则模式直接执行。"""
    args = dict(base or {})
    slots = slots or {}
    if tool in ("get_workflow", "update_workflow", "delete_workflow",
                "run_job", "pause_job", "resume_job", "rerun_job"):
        if slots.get("workflow"):
            args.setdefault("workflow", slots["workflow"])
    elif tool in ("offline_sync_job", "delete_sync_job", "rollback_sync_job"):
        if slots.get("job_name"):
            args.setdefault("job_name", slots["job_name"])
        if tool == "rollback_sync_job" and slots.get("version"):
            args.setdefault("version", slots["version"])
    elif tool == "rerun_node":
        if slots.get("instance_id"):
            args.setdefault("instance_id", slots["instance_id"])
        if slots.get("node"):
            args.setdefault("node", slots["node"])
    return args


def _is_help(seg: str, content: str) -> bool:
    return seg.strip() in _HELP_TEXTS or (content or "").startswith("当前未配置 LLM")


def _is_write(tool: str) -> bool:
    from .agent import TOOL_MAP  # 延迟导入：agent 在运行时已加载，避免模块循环依赖
    return bool((TOOL_MAP.get(tool) or {}).get("confirm"))


def _label(intent: str) -> str:
    return LABELS.get(intent, intent or "自由问答")


def _fallback(text: str) -> Optional[dict]:
    """规则路由无法产出工具调用时的关键词兜底（只做分类，不造可执行参数）。"""
    t = (text or "").strip()
    low = t.lower()
    if not t:
        return None
    if re.search(r"发布.*(api|接口)", low):
        return {"intent": "publish_api", "missing": []}
    if re.search(r"立即检查|执行检查|触发检查|跑一次检查", t):
        m = re.search(r"(?:立即检查|执行检查|触发检查|跑一次检查)\s*[:：]?\s*(\S+)", t)
        return {"intent": "run_monitor_check", "missing": [] if m else ["rule"]}
    if re.search(r"监控|巡检|异常规则|告警", t):
        return {"intent": "monitor_overview", "missing": []}
    if re.search(r"诊断|实例\s*[#＃]?\d+", t) and re.search(r"实例|日志|状态|详情", t):
        return {"intent": "get_instance_detail", "missing": []}
    if re.search(r"重跑节点|重试节点", t) or ("重跑" in t and "节点" in t):
        return {"intent": "rerun_node", "missing": []}
    if re.search(r"回滚", t) and re.search(r"同步|任务|sync", low):
        return {"intent": "rollback_sync_job", "missing": []}
    if re.search(r"删除|删掉", t) and re.search(r"工作流", t) and \
            not re.search(r"节点|node", t, re.I):
        return {"intent": "delete_workflow", "missing": []}
    if re.search(r"删除|删掉", t) and re.search(r"同步任务|sync_", low):
        return {"intent": "delete_sync_job", "missing": []}
    if re.search(r"下线", t) and re.search(r"同步任务|sync_|sync\b", low):
        return {"intent": "offline_sync_job", "missing": []}
    if re.search(r"重跑|重新跑", t):
        return {"intent": "rerun_job", "missing": []}
    if re.search(r"暂停|下线|停掉", t):
        return {"intent": "pause_job", "missing": []}
    if re.search(r"恢复|启用|上线", t):
        return {"intent": "resume_job", "missing": []}
    if re.search(r"介绍|字段|结构", t):
        return {"intent": "get_table_schema", "missing": ["table"]}
    if re.search(r"(有哪些|找|搜索|查找).{0,6}(表|数据)", t) and not re.search(r"查一下|统计|多少", t):
        return {"intent": "search_metadata", "missing": []}
    # 资源列表优先于「同步/创建」等泛化动作词：
    # 「列出所有同步任务」不能被当成建同步任务。
    if re.search(r"有哪些工作流|列出.*工作流|工作流列表|"
                 r"有哪些同步任务|列出.*同步任务|同步任务列表|"
                 r"有哪些实例|列出.*实例|实例列表", t):
        if re.search(r"同步任务", t):
            kind = "sync_job"
        elif re.search(r"实例", t):
            kind = "instance"
        else:
            kind = "workflow"
        return {"intent": "list_resources", "missing": [], "args": {"kind": kind}}
    # 明确提到「工作流/DAG/节点」时优先于泛化的同步关键词：
    # 「创建工作流，把 orders 同步到 ods」应按工作流编排处理。
    if re.search(r"工作流|dag|节点", low) and \
            re.search(r"创建|新建|建|编排|加节点|改|编辑|更新|调整|删除|删掉|移除", t):
        if re.search(r"改|编辑|更新|调整|加节点|删|移除", t):
            return {"intent": "update_workflow", "missing": ["workflow_spec"]}
        return {"intent": "create_workflow", "missing": ["nodes"]}
    if re.search(r"同步|导入|抽取|采集到|搬", t):
        return {"intent": "create_sync_job", "missing": ["source_table"]}
    if re.search(r"etl|做.*(dwd|明细|加工)", low):
        return {"intent": "create_etl_job", "missing": []}
    if re.search(r"查看工作流|工作流详情|看看.*工作流", t):
        return {"intent": "get_workflow", "missing": []}
    if re.search(r"对比|比对|compare", low):
        return {"intent": "compare_data", "missing": []}
    if re.search(r"趋势|走势", t) and re.search(r"任务|同步|job", low):
        return {"intent": "job_trend", "missing": []}
    if re.search(r"变更|巡检记录", t):
        return {"intent": "list_asset_changes", "missing": []}
    if re.search(r"^(查|看|统计|多少|哪些|展示|给我)|top\s*\d+|前\s*\d+行|多少|统计|查一下|看看", low):
        return {"intent": "query_data", "missing": ["table"]}
    return None


def _clause_slots(seg: str, tool: str, args: dict, ctx: dict, router: RuleLLM) -> tuple[dict, list]:
    args = args or {}
    ds = (args.get("datasource") or args.get("source_datasource")
          or args.get("target_datasource") or "")
    table = args.get("table") or args.get("source_table") or ""
    if not table and tool in ("query_data", "get_table_schema"):
        tb = router.match_table(seg, ctx)
        table = (tb or {}).get("name", "")
    if not ds:
        ds = router.match_datasource(seg, ctx) or ""
    if not ds and table:
        tb = next((x for x in ctx.get("tables", [])
                   if (x.get("name") or "").lower() == str(table).lower()), None)
        ds = (tb or {}).get("ds_name", "")
    workflow = args.get("workflow") or ""
    job_name = args.get("job_name") or ""
    if not workflow and tool in ("get_workflow", "update_workflow", "delete_workflow",
                                 "run_job", "pause_job", "resume_job", "rerun_job"):
        workflow = _operand(router, seg)
    if not job_name and tool in ("offline_sync_job", "delete_sync_job", "rollback_sync_job"):
        job_name = _operand(router, seg)
    slots = {
        "datasource": ds or "",
        "table": table or "",
        "limit": _limit(seg) if tool == "query_data" else 0,
        "time_range": _time_range(seg),
        "subtype": _subtype(seg) if tool == "query_data" else "",
        "keyword": args.get("keyword") or "",
        "workflow": workflow,
        "rule": args.get("rule_name") or "",
        "job_name": job_name,
        "instance_id": args.get("instance_id") or (
            _instance_id(seg) if tool == "rerun_node" else 0),
        "node": args.get("node") or (_node_name(seg) if tool == "rerun_node" else ""),
        "version": args.get("version") or (
            _version(seg) if tool == "rollback_sync_job" else 0),
    }
    missing = []
    if tool == "query_data" and not slots["table"]:
        missing.append("table")
    elif tool == "get_table_schema" and not slots["table"]:
        missing.append("table")
    elif tool == "create_sync_job":
        if not args.get("source_table") and not slots["table"]:
            missing.append("source_table")
        if not args.get("target_table"):
            missing.append("target")
    elif tool in ("get_workflow", "update_workflow", "delete_workflow",
                  "run_job", "pause_job", "resume_job", "rerun_job"):
        if not slots["workflow"]:
            missing.append("workflow")
    elif tool in ("offline_sync_job", "delete_sync_job", "rollback_sync_job"):
        if not slots["job_name"]:
            missing.append("job_name")
        if tool == "rollback_sync_job" and not slots["version"]:
            missing.append("version")
    elif tool == "rerun_node":
        if not slots["instance_id"]:
            missing.append("instance")
        if not slots["node"]:
            missing.append("node")
    elif tool == "run_monitor_check" and not args.get("rule_name"):
        missing.append("rule")
    elif tool == "publish_api" and not ctx.get("last_sql"):
        missing.append("query")
    elif tool in ("compare_data", "job_trend") and not args.get("job_name"):
        missing.append("job_name")
    elif tool == "get_instance_detail" and not args.get("instance_id"):
        missing.append("instance")
    return slots, missing


def _make_clause(seg: str, intent: str, tool: str = "", args: dict = None,
                 slots: dict = None, missing: list = None, confidence: float = 0.9,
                 clarify: str = "", followup: bool = False, arguments: dict = None,
                 routed: bool = False) -> dict:
    return {
        "text": seg[:200],
        "intent": intent,
        "label": _label(intent),
        "tool": tool or (intent if intent not in ("help", "unknown") else ""),
        "confidence": round(max(0.2, confidence), 2),
        "slots": slots or {},
        "missing": missing or [],
        "is_write": _is_write(intent) if intent not in ("help", "unknown") else False,
        "clarify": clarify or "",
        "followup": followup,
        # 仅规则执行/规划器使用；public_intent() 对外剥离
        "arguments": arguments or args or {},
        "routed": routed,
    }


def _classification(seg: str, ctx: dict, router: RuleLLM) -> Optional[dict]:
    # 生命周期专用动作必须先于 RuleLLM 的粗粒度「暂停/重跑」路由，
    # 否则「下线同步任务」会被误判成暂停工作流。
    life = _specific_lifecycle(seg, router)
    if life:
        tool, life_args = life
        slots, missing = _clause_slots(seg, tool, life_args, ctx, router)
        args = _args_from_slots(tool, slots, life_args)
        clarify = "；".join(_MISSING_TEXT[m] for m in missing if m in _MISSING_TEXT)
        return _make_clause(seg, tool, tool, args, slots, missing, confidence=0.9,
                            clarify=clarify, arguments=args, routed=True)
    res = router.route(seg, ctx)
    if res and res.tool_calls:
        tc = res.tool_calls[0]
        slots, missing = _clause_slots(seg, tc.name, tc.arguments or {}, ctx, router)
        return _make_clause(seg, tc.name, tc.name, tc.arguments or {}, slots, missing,
                            confidence=0.9, arguments=tc.arguments or {}, routed=True)
    if res and res.content:
        if _is_help(seg, res.content):
            return _make_clause(seg, "help", confidence=0.9, clarify=res.content)
        fb = _fallback(seg)
        if fb:
            tool = fb["intent"]
            base = fb.get("args") or {}
            slots, missing = _clause_slots(seg, tool, base, ctx, router)
            fb_args = _args_from_slots(tool, slots, base)
            # 路由给出的反问文案比模板更具体，优先沿用
            missing = list(dict.fromkeys((missing or []) + (fb.get("missing") or [])))
            return _make_clause(seg, tool, tool, fb_args, slots, missing,
                                confidence=0.6 - 0.15 * len(missing), clarify=res.content,
                                arguments=fb_args)
        return _make_clause(seg, "unknown", confidence=0.3, clarify=res.content)
    fb = _fallback(seg)
    if fb:
        tool = fb["intent"]
        base = fb.get("args") or {}
        slots, missing = _clause_slots(seg, tool, base, ctx, router)
        fb_args = _args_from_slots(tool, slots, base)
        missing = list(dict.fromkeys((missing or []) + (fb.get("missing") or [])))
        clarify = ""
        if missing:
            clarify = "；".join(_MISSING_TEXT[m] for m in missing if m in _MISSING_TEXT)
        return _make_clause(seg, tool, tool, fb_args, slots, missing,
                            confidence=0.6 - 0.15 * len(missing), clarify=clarify,
                            arguments=fb_args)
    return None


def _inheritance(last_intent: dict, raw: str) -> Optional[dict]:
    if not last_intent:
        return None
    slots = last_intent.get("slots") or {}
    table = slots.get("table") or ""
    primary = last_intent.get("primary") or ""
    if not table or primary in _WRITE_INTENTS or primary in ("help", "unknown"):
        return None
    if not re.search(r"再|继续|接着|那|按|改成|这个表|该表|它|上面|刚才|同样", raw or "") \
       and not re.search(r"查|看|统计|多少|top|前\s*\d+|趋势|按", raw or "", re.I):
        return None
    return {
        "table": table,
        "datasource": slots.get("datasource") or "",
        "subtype": slots.get("subtype") or "",
        "primary": primary,
    }


def _apply_inheritance(seg: str, ctx: dict, router: RuleLLM, inherited: dict) -> Optional[dict]:
    tb = next((x for x in ctx.get("tables", [])
               if (x.get("name") or "").lower() == inherited["table"].lower()), None)
    if not tb:
        return None
    explicit = _subtype_explicit(seg)
    inherited_subtype = inherited.get("subtype") or ""
    # 「统计一下」这类泛化措辞不应覆盖上一轮更具体的 count/topn/trend
    if inherited_subtype and explicit in (None, "aggregate"):
        subtype = inherited_subtype
    else:
        subtype = explicit or inherited_subtype or "sample"
    limit = _limit(seg)
    aug = seg
    if subtype == "count":
        aug += " 多少行"
    elif subtype == "topn":
        aug += f" Top{limit}"
    elif subtype == "trend":
        aug += " 每天"
    elif subtype == "sample":
        aug += f" 前{limit}行"
    else:
        aug += " 统计"
    sql = router.query_sql(aug, tb["name"], tb.get("columns") or [])
    args = {"datasource": tb.get("ds_name") or inherited.get("datasource") or "", "sql": sql}
    slots = {
        "datasource": args["datasource"],
        "table": tb["name"],
        "limit": limit,
        "time_range": _time_range(seg),
        "subtype": subtype,
        "keyword": "",
        "workflow": "",
        "rule": "",
        "job_name": "",
    }
    return _make_clause(seg, "query_data", "query_data", args, slots, [], confidence=0.75,
                        followup=True, arguments=args, routed=True)


def _split_segments(text: str, router: RuleLLM, ctx: dict) -> list:
    parts = [p for p in re.split(r"[；;。\n？?]+", text or "") if p.strip()]
    segs = []
    for p in parts:
        segs.extend(piece for piece in _SEQUENCE_RE.split(p) if piece and piece.strip())
    # 逗号只在两侧都能独立识别时拆开，避免拆坏「按城市,金额」这类描述
    if len(segs) == 1 and re.search(r"[，,]", segs[0]):
        cand = [_clean_segment(s) for s in re.split(r"[，,]", segs[0]) if s.strip()]
        if len(cand) > 1 and all(cand) and all(_classification(s, ctx, router) for s in cand):
            segs = cand
    return [s for s in (_clean_segment(x) for x in segs) if s]


def detect_intent(text: str, ctx: dict) -> dict:
    ctx = ctx or {}
    router = RuleLLM(lambda: ctx)
    clauses = []
    inherited = _inheritance(ctx.get("last_intent") or {}, text or "")
    for seg in _split_segments(text or "", router, ctx):
        c = _classification(seg, ctx, router)
        if c is None:
            if clauses:
                merged = f"{clauses[-1]['text']}，{seg}"
                mc = _classification(merged, ctx, router)
                if mc:
                    clauses[-1] = mc
            continue
        # 未显式提表名的追问（如「再统计一下」）优先沿用上一轮表，
        # 避免规则引擎按注释词元误匹配到另一张表
        explicit_table = any((tb.get("name") or "").lower() in seg.lower()
                             for tb in ctx.get("tables", []))
        if inherited and c["intent"] == "query_data" and not explicit_table:
            ic = _apply_inheritance(seg, ctx, router, inherited)
            if ic:
                c = ic
        clauses.append(c)

    if not clauses:
        clauses = [_make_clause(_clean_segment(text or "") or (text or ""), "unknown",
                                confidence=0.3)]

    executable = [c for c in clauses if c["tool"] and c["intent"] not in ("help", "unknown")]
    primary_clause = executable[0] if executable else clauses[0]
    intents = list(dict.fromkeys(c["intent"] for c in clauses if c["intent"] != "unknown"))
    labels = list(dict.fromkeys(_label(i) for i in intents))
    missing = list(dict.fromkeys(m for c in clauses for m in c.get("missing") or []))
    clarify = next((c.get("clarify") for c in clauses if c.get("missing") and c.get("clarify")), "")
    if not clarify and missing:
        clarify = "；".join(_MISSING_TEXT[m] for m in missing if m in _MISSING_TEXT)
    needs_clarification = any(c.get("missing") for c in clauses
                              if c["intent"] not in ("help", "unknown", "search_metadata"))
    base_conf = min((c["confidence"] for c in executable), default=primary_clause["confidence"])
    if primary_clause["intent"] in ("help", "unknown") and not executable:
        base_conf = primary_clause["confidence"]
    confidence = max(0.2, base_conf - 0.15 * len(missing))
    multi = (len(executable) >= 2
             or len({c["intent"] for c in executable}) >= 2
             or (len(clauses) >= 2 and re.search(r"然后|接着|之后|另外|同时|并且|再|并", text or ""))
             or ((text or "").count("？") + (text or "").count("?")) >= 2)
    return {
        "primary": primary_clause["intent"],
        "primary_label": _label(primary_clause["intent"]),
        "intents": intents or [primary_clause["intent"]],
        "labels": labels or [_label(primary_clause["intent"])],
        "complexity": "multi_step" if multi else "simple",
        "confidence": round(confidence, 2),
        "missing": missing,
        "needs_clarification": needs_clarification,
        "clarify": clarify,
        "followup": any(c.get("followup") for c in clauses),
        "inherited_from": inherited["primary"] if inherited and any(c.get("followup") for c in clauses) else None,
        "slots": primary_clause.get("slots") or {},
        "clauses": clauses,
        "warnings": [],
    }


def public_intent(intent: dict) -> dict:
    """对外/落库版本：去掉内部 arguments，截断子句文本。"""
    if not intent:
        return {}
    out = {k: v for k, v in intent.items() if not k.startswith("_")}
    clauses = []
    for c in out.get("clauses") or []:
        cc = {k: v for k, v in c.items() if k not in ("arguments", "routed")}
        cc["text"] = (cc.get("text") or "")[:200]
        clauses.append(cc)
    out["clauses"] = clauses
    return out
