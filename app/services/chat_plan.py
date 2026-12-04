"""多步执行计划：计划模型、规则规划器、LLM 规划器与运行时步骤跟踪。

约束：
- 计划最多 6 步；规则模式最多 4 步，且最多一个写操作（confirm 工具）并置于最后。
- 写操作仍只产确认卡，由用户确认后执行；计划在写步骤返回 confirm_token 后停住。
- 规划是一次性前置步骤；执行阶段 Agent loop 仍可按工具结果/错误调整，不做动态重规划。
"""
import json
from dataclasses import dataclass, field
from typing import List, Optional

from .chat_intent import LABELS

STATUSES = ("pending", "running", "success", "error", "skipped", "waiting_confirm")
PLAN_STATUSES = ("pending", "running", "success", "partial", "failed", "skipped",
                 "waiting_confirm", "cancelled")


def _tool_spec(name: str) -> dict:
    from .agent import TOOL_MAP  # 延迟导入，避免 agent <-> chat_plan 循环依赖
    return TOOL_MAP.get(name) or {}


@dataclass
class PlanStep:
    id: str
    title: str
    tool: str
    intent: str = ""
    is_write: bool = False
    arguments: dict = field(default_factory=dict)  # 仅规则规划器使用，不对外暴露
    hint: str = ""
    status: str = "pending"  # pending/running/success/error/skipped/waiting_confirm
    summary: str = ""
    error: bool = False
    duration_ms: Optional[int] = None
    card: Optional[dict] = None  # 只读步骤结果卡；confirm 卡只保留在顶层 meta.card


@dataclass
class Plan:
    source: str  # rule | llm
    reason: str
    steps: List[PlanStep] = field(default_factory=list)
    title: str = "执行计划"
    status: str = "pending"
    warnings: List[str] = field(default_factory=list)
    version: int = 1


def _step_dict(step: PlanStep) -> dict:
    d = {
        "id": step.id,
        "title": step.title,
        "tool": step.tool,
        "intent": step.intent or step.tool,
        "label": LABELS.get(step.intent or step.tool, step.tool),
        "is_write": step.is_write,
        "hint": step.hint,
        "status": step.status,
        "summary": step.summary,
        "error": step.error,
        "duration_ms": step.duration_ms,
    }
    if step.card:
        d["card"] = step.card
    return d


def step_snapshot(step: PlanStep) -> dict:
    return _step_dict(step)


def progress_of(steps: List[dict]) -> dict:
    cnt = {"total": len(steps), "done": 0, "failed": 0, "skipped": 0,
           "pending": 0, "running": 0, "waiting_confirm": 0}
    for s in steps:
        st = s.get("status")
        if st == "success":
            cnt["done"] += 1
        elif st == "error":
            cnt["failed"] += 1
        elif st == "skipped":
            cnt["skipped"] += 1
        elif st == "running":
            cnt["running"] += 1
        elif st == "waiting_confirm":
            cnt["waiting_confirm"] += 1
        else:
            cnt["pending"] += 1
    return cnt


def _derive_status(steps: List[dict], started: bool = False) -> str:
    statuses = [s.get("status") for s in steps]
    if "waiting_confirm" in statuses:
        return "waiting_confirm"
    if "running" in statuses:
        return "running"
    if "pending" in statuses:
        return "running" if started else "pending"
    if "error" in statuses:
        return "partial" if "success" in statuses else "failed"
    if "skipped" in statuses:
        # 部分步骤执行成功后剩余步骤被跳过：不能标成完整 success
        return "partial" if "success" in statuses else "skipped"
    if "success" in statuses:
        return "success"
    return "pending"


def public_plan(plan: Plan) -> dict:
    steps = [_step_dict(s) for s in plan.steps]
    return {
        "version": plan.version,
        "source": plan.source,
        "title": plan.title,
        "reason": plan.reason,
        "status": plan.status,
        "warnings": list(plan.warnings),
        "steps": steps,
        "progress": progress_of(steps),
    }


class PlanTracker:
    """把运行时工具调用映射到计划步骤，并同步步骤/整体状态。"""

    def __init__(self, plan: Plan):
        self.plan = plan
        self._started = True
        plan.status = "running"

    def start_for_tool(self, tool_name: str) -> PlanStep:
        step = next((s for s in self.plan.steps
                     if s.tool == tool_name and s.status == "pending"), None)
        if step is None:
            spec = _tool_spec(tool_name)
            step = PlanStep(
                id=f"s{len(self.plan.steps) + 1}",
                title=f"补充步骤：{LABELS.get(tool_name, tool_name)}",
                tool=tool_name,
                intent=tool_name,
                is_write=bool(spec.get("confirm")),
                hint="模型在执行中追加的步骤",
            )
            self.plan.steps.append(step)
            self.plan.warnings.append(f"执行中追加了未规划步骤：{tool_name}")
        step.status = "running"
        self.plan.status = "running"
        return step

    def complete(self, step: PlanStep, tool_out: dict, duration_ms: int):
        out = tool_out or {}
        step.duration_ms = max(0, int(duration_ms or 0))
        step.summary = (out.get("summary") or "")[:200]
        step.error = bool(out.get("error"))
        if out.get("confirm_token") and step.is_write:
            step.status = "waiting_confirm"
            step.card = None  # confirm 卡只保留顶层一份
        elif step.error:
            step.status = "error"
        else:
            step.status = "success"
            card = out.get("card")
            if card and not step.is_write and (card.get("type") != "confirm"):
                step.card = card
        self._refresh()

    def skip_unfinished(self, reason: str = "") -> List[PlanStep]:
        changed = []
        for step in self.plan.steps:
            if step.status in ("pending", "running"):
                step.status = "skipped"
                if reason:
                    step.summary = reason[:200]
                changed.append(step)
        self._refresh()
        return changed

    def _refresh(self):
        self.plan.status = _derive_status([_step_dict(s) for s in self.plan.steps],
                                          started=self._started)

    def snapshot(self) -> dict:
        return public_plan(self.plan)


# ---------------------------------------------------------------- 规则规划器

def _step_title(clause: dict) -> str:
    tool = clause.get("intent") or clause.get("tool") or ""
    slots = clause.get("slots") or {}
    table = slots.get("table") or ""
    subtype = slots.get("subtype") or ""
    limit = slots.get("limit") or 10
    if tool == "query_data":
        if subtype == "count":
            return f"统计 {table} 行数" if table else "统计数据行数"
        if subtype == "topn":
            return f"统计 {table} Top{limit}" if table else f"统计 Top{limit}"
        if subtype == "trend":
            return f"统计 {table} 趋势" if table else "统计趋势"
        if subtype == "aggregate":
            return f"统计 {table}" if table else "统计数据"
        return f"查询 {table} 前{limit}行" if table else "查询数据"
    if tool == "search_metadata":
        kw = slots.get("keyword") or ""
        return f"搜索元数据：{kw}" if kw else "列出数据表"
    if tool == "get_table_schema":
        return f"查看表结构 {table}" if table else "查看表结构"
    if tool == "create_sync_job":
        return "创建同步任务草稿"
    if tool == "create_etl_job":
        return "创建 ETL 任务草稿"
    if tool == "run_job":
        return "触发工作流"
    if tool == "pause_job":
        return "暂停工作流"
    if tool == "resume_job":
        return "恢复工作流"
    if tool == "rerun_job":
        return "重跑工作流实例"
    if tool == "get_instance_detail":
        return "查看实例详情"
    if tool == "publish_api":
        return "发布数据 API"
    if tool == "monitor_overview":
        return "查看监控概览"
    if tool == "run_monitor_check":
        return "执行监控检查"
    if tool == "compare_data":
        return "比对源/目标数据"
    if tool == "job_trend":
        return "查看任务运行趋势"
    if tool == "list_asset_changes":
        return "查看资产变更"
    if tool == "reset_target_table":
        return "重置目标表"
    if tool == "create_monitor_rule":
        return "创建监控规则草稿"
    return f"执行 {tool or '操作'}"


def _dedupe_key(tool: str, args: dict) -> str:
    try:
        body = json.dumps(args or {}, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        body = str(args)
    return f"{tool}|{body}"


def plan_rule(text: str, ctx: dict, intent: dict, user=None) -> Optional[Plan]:
    """规则规划器：仅串行执行独立的只读子句 + 可选最后一步写操作。"""
    clauses = [c for c in (intent.get("clauses") or [])
               if c.get("tool") and c.get("intent") not in ("help", "unknown")
               and not c.get("missing")]
    steps, seen = [], set()
    truncated = False
    for c in clauses:
        tool = c.get("tool") or c.get("intent")
        args = c.get("arguments") or {}
        key = _dedupe_key(tool, args)
        if key in seen:
            continue
        seen.add(key)
        spec = _tool_spec(tool)
        is_write = bool(c.get("is_write") if "is_write" in c else spec.get("confirm"))
        steps.append(PlanStep(
            id=f"s{len(steps) + 1}",
            title=_step_title(c),
            tool=tool,
            intent=c.get("intent") or tool,
            is_write=is_write,
            arguments=args,
            hint=(c.get("slots") or {}).get("table") or "",
        ))
        if is_write and len(steps) < len(clauses):
            # 写操作之后的内容不能在本轮静默执行，留给用户确认后继续
            truncated = True
            break
        if len(steps) >= 4:
            break
    if len(steps) < 2:
        return None
    warnings = []
    if truncated:
        warnings.append("变更后的步骤需确认后再执行")
    writes = [s for s in steps if s.is_write]
    if len(writes) > 1:
        idx = steps.index(writes[1])
        steps = steps[:idx]
        warnings.append("本轮最多执行一个写操作，后续变更请分步确认")
    if len(steps) < 2:
        return None
    for i, s in enumerate(steps, 1):
        s.id = f"s{i}"
    return Plan(source="rule", reason="按问题中的顺序执行独立步骤",
                title="执行计划", warnings=warnings, steps=steps)


# ---------------------------------------------------------------- LLM 规划器

_PLAN_PROMPT = """你是数据平台的执行规划器。根据用户问题与上下文，把任务拆成 2~6 个可执行步骤。
只输出严格 JSON（不要 markdown 围栏），格式二选一：
{"title":"计划标题","reason":"拆解理由","steps":[{"title":"步骤标题","tool":"工具名","hint":"给执行模型的提示"}]}
或缺少关键信息时：
{"clarify":"需要用户补充的一个最关键问题"}

约束：
1. tool 必须来自「可用工具」列表，不要编造。
2. 只读步骤在前；最多一个 confirm=True 的写操作，且必须是最后一步。
3. 不要生成依赖前一步查询结果才能确定的参数；参数由执行模型决定。
4. 步骤标题用中文、不超过 40 字。"""


def _extract_json(text: str) -> Optional[dict]:
    if not text:
        return None
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _build_plan_prompt(text: str, ctx: dict) -> str:
    ds = "、".join(ctx.get("datasources") or []) or "（无）"
    tables = []
    for t in (ctx.get("tables") or [])[:8]:
        cols = "、".join(f"{c.get('name')}({c.get('type')})"
                         for c in (t.get("columns") or [])[:20])
        tables.append(f"- {t.get('ds_name', '')}.{t.get('name')}: {t.get('desc', '')}"
                      + (f" 字段: {cols}" if cols else ""))
    last_intent = ctx.get("last_intent") or {}
    last = ""
    if last_intent:
        last = (f"\n上一轮意图: {last_intent.get('primary')} "
                f"槽位: {json.dumps(last_intent.get('slots') or {}, ensure_ascii=False)}")
    if ctx.get("last_sql"):
        last += f"\n上一轮SQL: {ctx['last_sql']}"
    import datetime
    return (f"用户问题：{text}\n今天日期：{datetime.date.today().isoformat()}\n"
            f"平台数据源：{ds}\n相关表：\n" + ("\n".join(tables) or "（暂无）") + last)


def plan_llm(provider, system: str, text: str, ctx: dict,
             allowed_tools: list) -> tuple[Optional[Plan], str]:
    """调用一次非流式 LLM 生成计划。返回 (plan, clarify)；失败/非法返回 (None, "")。"""
    if provider is None or not hasattr(provider, "chat"):
        return None, ""
    allowed = {t.get("name"): t for t in (allowed_tools or []) if t.get("name")}
    tools_txt = "\n".join(
        f"- {name}: {t.get('description', '')[:160]}" for name, t in allowed.items())
    messages = [
        {"role": "system", "content": _PLAN_PROMPT},
        {"role": "user", "content": _build_plan_prompt(text, ctx)
         + f"\n可用工具：\n{tools_txt}"},
    ]
    try:
        result = provider.chat(messages, [])
    except Exception:
        return None, ""
    data = _extract_json(getattr(result, "content", "") or "")
    if not data:
        return None, ""
    clarify = str(data.get("clarify") or "").strip()
    if clarify:
        return None, clarify[:300]
    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list):
        return None, ""
    steps, warnings = [], []
    for s in raw_steps:
        if not isinstance(s, dict):
            continue
        tool = str(s.get("tool") or "")
        if tool not in allowed:
            continue
        title = str(s.get("title") or "").strip()[:60] or f"执行 {tool}"
        spec = _tool_spec(tool)
        steps.append(PlanStep(
            id=f"s{len(steps) + 1}", title=title, tool=tool, intent=tool,
            is_write=bool(spec.get("confirm")),
            hint=str(s.get("hint") or "").strip()[:200],
        ))
    if len(steps) < 2:
        return None, ""
    if len(steps) > 6:
        steps = steps[:6]
        warnings.append("计划超过 6 步，已截断")
    first_write = next((i for i, s in enumerate(steps) if s.is_write), None)
    if first_write is not None and first_write < len(steps) - 1:
        steps = steps[:first_write + 1]
        warnings.append("写操作必须是最后一步，已截断其后的步骤")
    if len(steps) < 2:
        return None, ""
    for i, s in enumerate(steps, 1):
        s.id = f"s{i}"
    title = str(data.get("title") or "执行计划").strip()[:60] or "执行计划"
    reason = str(data.get("reason") or "").strip()[:200]
    return Plan(source="llm", reason=reason, title=title, steps=steps,
                warnings=warnings), ""


# ---------------------------------------------------------------- 确认回写

def resolve_plan_confirm(plan: dict, ok, summary: str = "") -> dict:
    """确认/取消后更新落库计划里的 waiting_confirm 步骤与整体状态。"""
    if not isinstance(plan, dict):
        return plan
    steps = plan.get("steps") or []
    target = next((s for s in steps if s.get("status") == "waiting_confirm"), None)
    if target:
        if ok is True:
            target["status"] = "success"
            target["error"] = False
            target["summary"] = (summary or target.get("summary") or "")[:200]
        elif ok is False:
            target["status"] = "error"
            target["error"] = True
            target["summary"] = (summary or target.get("summary") or "")[:200]
        else:
            target["status"] = "skipped"
            target["summary"] = "用户已取消"
    if ok is True:
        # 计划里其他只读步骤失败过时，不能因写操作确认成功就把整体标成 success
        plan["status"] = "partial" if any(s.get("status") == "error" for s in steps) else "success"
    elif ok is False:
        plan["status"] = "failed"
    else:
        plan["status"] = "cancelled"
    plan["progress"] = progress_of(steps)
    return plan
