"""数据查询工作台：只读即席查询 + 历史 + 保存查询。

权限：所有登录角色可执行只读查询（与智能问数 query_data 一致）；
写入类 SQL 由 sqlguard 白名单拦截。
"""
import datetime
import time
import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import delete, desc, func
from sqlalchemy.orm import Session

from .. import config
from ..db import get_db
from ..deps import current_user, client_ip
from ..models import User, DataSource, SavedQuery, QueryHistory
from ..services import audit as audit_svc
from ..services import sqlguard
from ..services import agent, llm as llm_mod
from ..services import db_browser
from ..services.engine_registry import run_query

router = APIRouter(prefix="/api/query", tags=["query"])

HISTORY_KEEP = 200


class RunReq(BaseModel):
    datasource_id: int
    sql: str
    limit: int = 500


class SaveReq(BaseModel):
    name: str
    datasource_id: int
    sql: str


class SaveUpdateReq(BaseModel):
    name: Optional[str] = None
    datasource_id: Optional[int] = None
    sql: Optional[str] = None


class AssistReq(BaseModel):
    datasource_id: int = 0
    text: str


def _extract_sql(content: str) -> str:
    """从 LLM 回复中提取 SQL：优先取 ``` 代码块，否则取正文；剥掉 markdown 修饰。"""
    text = (content or "").strip()
    m = re.search(r"```(?:sql)?\s*\n(.+?)\n?```", text, re.S | re.I)
    if m:
        text = m.group(1).strip()
    # 去掉行内首尾的 ``` 残留与末尾分号
    text = text.replace("```", "").strip().rstrip(";").strip()
    return text


@router.post("/assist")
def assist(req: AssistReq, request: Request, user: User = Depends(current_user),
           db: Session = Depends(get_db)):
    """AI 助写：自然语言 → 只读 SQL，只生成不执行（人审后手动运行，HITL）。

    LLM 模式：上下文注入（元数据/术语/样例）+ 只输出 SQL 的提示词；
    规则引擎模式：复用 RuleLLM 的查数路由提取 SQL；
    生成结果强制过 sqlguard 只读校验（纵深防御，执行路径还有一层）。
    """
    text = (req.text or "").strip()
    if not text:
        raise HTTPException(400, "请描述要查询的内容")
    ds = db.get(DataSource, req.datasource_id) if req.datasource_id else None
    system, ctx = agent.build_context(db, user, text, session_id=0, page="/query")
    provider = llm_mod.get_llm()
    provider_tag = llm_mod.provider_name()
    if provider:
        messages = [
            {"role": "system", "content": system + "\n"
             "你是只读 SQL 生成器：根据用户问题生成一条可直接执行的查询 SQL。"
             "只输出 SQL 本身，不要解释、不要 markdown 代码块、不要分号结尾。"
             "只允许 SELECT/WITH/SHOW/EXPLAIN；不确定字段时先查用户问题涉及的表结构再写。"},
            {"role": "user", "content": text},
        ]
        try:
            result = provider.chat(messages, [])
        except Exception as e:
            raise HTTPException(400, f"LLM 调用失败: {e}")
        sql_out = _extract_sql(result.content)
        if not sql_out:
            raise HTTPException(400, "未能生成 SQL，请换个描述或手写查询")
    else:
        rule = llm_mod.RuleLLM(lambda: ctx)
        res = rule.chat([{"role": "user", "content": text}], [])
        if res.tool_calls and res.tool_calls[0].name == "query_data":
            sql_out = (res.tool_calls[0].arguments or {}).get("sql", "")
        else:
            raise HTTPException(400, "规则引擎未能生成该查询的 SQL（可配置 LLM 后重试，或手写查询）")
        if not sql_out:
            raise HTTPException(400, "未能生成 SQL，请换个描述或手写查询")
    # 只读校验（执行路径还会再校验一次）
    dialect = sqlguard.dialect_of(ds.type) if ds else "sqlite"
    ok, msg = sqlguard.check_readonly(sql_out, dialect)
    if not ok:
        raise HTTPException(400, f"生成的 SQL 未通过只读校验: {msg}")
    audit_svc.log(db, user, "query.assist", "datasource", ds.id if ds else 0,
                  {"text": text[:200], "provider": provider_tag}, ip=client_ip(request))
    return {"sql": sql_out, "provider": provider_tag,
            "datasource": ds.name if ds else ""}


def _record_history(db: Session, user_id: int, ds: DataSource, sql: str,
                    status: str, cost_ms: int, row_count: int):
    db.add(QueryHistory(user_id=user_id, datasource_id=ds.id if ds else 0,
                        datasource_name=ds.name if ds else "", sql=sql[:8000],
                        status=status, cost_ms=cost_ms, row_count=row_count))
    db.commit()
    # 每用户只保留最近 HISTORY_KEEP 条
    cnt = db.query(func.count(QueryHistory.id)).filter(QueryHistory.user_id == user_id).scalar()
    if cnt and cnt > HISTORY_KEEP:
        sub = (db.query(QueryHistory.id)
                 .filter(QueryHistory.user_id == user_id)
                 .order_by(desc(QueryHistory.id))
                 .offset(HISTORY_KEEP).subquery())
        db.execute(delete(QueryHistory)
                   .where(QueryHistory.id.in_(db.query(sub.c.id))))
        db.commit()


@router.post("/run")
def run(req: RunReq, request: Request, user: User = Depends(current_user),
        db: Session = Depends(get_db)):
    ds = db.get(DataSource, req.datasource_id)
    if not ds:
        raise HTTPException(404, "数据源不存在")
    dialect = sqlguard.dialect_of(ds.type)
    ok, msg = sqlguard.check_readonly(req.sql, dialect)
    if not ok:
        _record_history(db, user.id, ds, req.sql, "error", 0, 0)
        raise HTTPException(400, msg)
    limit = max(1, min(int(req.limit or 500), config.QUERY_MAX_ROWS))
    wrapped = sqlguard.ensure_limit(req.sql.strip().rstrip(";"), limit, dialect)
    t0 = time.time()
    try:
        cols, rows, truncated = run_query(ds, wrapped, max_rows=limit,
                                          timeout_s=config.QUERY_TIMEOUT_S)
        from ..services import mask_service
        cols, rows, masked = mask_service.apply(db, ds, cols, rows)
    except Exception as e:
        _record_history(db, user.id, ds, req.sql, "error", int((time.time() - t0) * 1000), 0)
        raise HTTPException(400, f"查询执行失败: {e}")
    cost_ms = int((time.time() - t0) * 1000)
    _record_history(db, user.id, ds, req.sql, "ok", cost_ms, len(rows))
    audit_svc.log(db, user, "query.run", "datasource", ds.id,
                  {"rows": len(rows), "cost_ms": cost_ms, "sql": req.sql[:200]},
                  ip=client_ip(request))
    return {"columns": cols, "rows": rows, "row_count": len(rows),
            "truncated": truncated, "cost_ms": cost_ms, "sql": wrapped,
            "datasource": ds.name, "masked_columns": masked}


# ---------------- 库/表/字段结构浏览（Chat2DB 式对象树） ----------------

@router.get("/schemas/{ds_id}")
def schemas(ds_id: int, refresh: bool = False,
            user: User = Depends(current_user), db: Session = Depends(get_db)):
    """数据源下的库/模式列表（实时内省，失败降级已采集元数据）。"""
    ds = db.get(DataSource, ds_id)
    if not ds:
        raise HTTPException(404, "数据源不存在")
    return db_browser.list_schemas(db, ds, refresh=refresh)


@router.get("/objects/{ds_id}")
def objects(ds_id: int, schema: str = "", refresh: bool = False,
            user: User = Depends(current_user), db: Session = Depends(get_db)):
    """指定库/模式下的表与视图清单（含注释/行数/方言转义后的限定名）。"""
    ds = db.get(DataSource, ds_id)
    if not ds:
        raise HTTPException(404, "数据源不存在")
    return db_browser.list_objects(db, ds, schema=schema, refresh=refresh)


@router.get("/table/{ds_id}")
def table_structure(ds_id: int, table: str, schema: str = "", refresh: bool = False,
                    user: User = Depends(current_user), db: Session = Depends(get_db)):
    """表结构详情：字段（类型/主键/可空/默认值/注释）+ 索引 + 外键 + DDL。"""
    ds = db.get(DataSource, ds_id)
    if not ds:
        raise HTTPException(404, "数据源不存在")
    if not (table or "").strip():
        raise HTTPException(400, "缺少表名")
    return db_browser.table_detail(db, ds, schema=schema, table=table.strip(),
                                   refresh=refresh)


@router.get("/history")
def history(limit: int = 30, user: User = Depends(current_user),
            db: Session = Depends(get_db)):
    rows = (db.query(QueryHistory).filter(QueryHistory.user_id == user.id)
              .order_by(QueryHistory.id.desc()).limit(min(limit, 100)).all())
    return [{"id": r.id, "datasource_id": r.datasource_id,
             "datasource": r.datasource_name, "sql": r.sql, "status": r.status,
             "cost_ms": r.cost_ms, "row_count": r.row_count, "ts": str(r.ts)}
            for r in rows]


@router.delete("/history")
def clear_history(user: User = Depends(current_user), db: Session = Depends(get_db)):
    db.query(QueryHistory).filter(QueryHistory.user_id == user.id).delete()
    db.commit()
    return {"ok": True}


@router.get("/saved")
def list_saved(user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = (db.query(SavedQuery).filter(SavedQuery.user_id == user.id)
              .order_by(func.coalesce(SavedQuery.updated_at, SavedQuery.created_at).desc(),
                        SavedQuery.id.desc()).all())
    return [{"id": r.id, "name": r.name, "datasource_id": r.datasource_id,
             "sql": r.sql, "created_at": str(r.created_at),
             "updated_at": str(r.updated_at) if r.updated_at else ""} for r in rows]


@router.post("/saved")
def save(req: SaveReq, request: Request, user: User = Depends(current_user),
         db: Session = Depends(get_db)):
    name = (req.name or "").strip()[:128]
    if not name:
        raise HTTPException(400, "名称不能为空")
    if not (req.sql or "").strip():
        raise HTTPException(400, "SQL 不能为空")
    if not db.get(DataSource, req.datasource_id):
        raise HTTPException(400, "数据源不存在")
    s = SavedQuery(user_id=user.id, name=name,
                   datasource_id=req.datasource_id, sql=req.sql,
                   updated_at=datetime.datetime.now())
    db.add(s)
    db.commit()
    audit_svc.log(db, user, "query.save", "saved_query", s.id, {"name": s.name},
                  ip=client_ip(request))
    return {"id": s.id}


@router.put("/saved/{sid}")
def update_saved(sid: int, req: SaveUpdateReq, request: Request,
                 user: User = Depends(current_user), db: Session = Depends(get_db)):
    """更新已保存查询（改名 / 换数据源 / 改 SQL），仅本人可操作。"""
    s = db.get(SavedQuery, sid)
    if not s or s.user_id != user.id:
        raise HTTPException(404, "保存的查询不存在")
    data = req.dict(exclude_unset=True)
    if "datasource_id" in data:
        if not db.get(DataSource, data["datasource_id"]):
            raise HTTPException(400, "数据源不存在")
        s.datasource_id = data["datasource_id"]
    if "name" in data:
        name = (data["name"] or "").strip()[:128]
        if not name:
            raise HTTPException(400, "名称不能为空")
        s.name = name
    if "sql" in data:
        sql_text = data["sql"] or ""
        if not sql_text.strip():
            raise HTTPException(400, "SQL 不能为空")
        s.sql = sql_text
    s.updated_at = datetime.datetime.now()
    db.commit()
    audit_svc.log(db, user, "query.saved.update", "saved_query", s.id,
                  {"name": s.name}, ip=client_ip(request))
    return {"id": s.id, "updated_at": str(s.updated_at)}


@router.delete("/saved/{sid}")
def delete_saved(sid: int, user: User = Depends(current_user),
                 db: Session = Depends(get_db)):
    s = db.get(SavedQuery, sid)
    if not s or s.user_id != user.id:
        raise HTTPException(404, "保存的查询不存在")
    db.delete(s)
    db.commit()
    return {"ok": True}
