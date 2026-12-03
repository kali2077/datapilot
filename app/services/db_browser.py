"""数据库对象浏览（Chat2DB 式）：库/表/字段结构实时内省。

设计要点：
- 以 SQLAlchemy Inspector **实时**读取源库结构（库 → 表/视图 → 字段），
  元数据采集表（MetaTable/MetaColumn）只用于补充注释、人工描述与行数；
  实时读取失败时自动降级到已采集元数据（source=metadata），不阻塞取数。
- 内省结果按 (ds_id, schema, table) 做进程内 TTL 缓存，避免对象树展开时反复打源库；
  `refresh=true` 可绕过缓存（前端刷新按钮）。
- 所有标识符经 SQLAlchemy dialect 的 identifier_preparer 转义后再拼 DDL/SHOW 语句，
  结构查询使用参数绑定，避免注入。
- 权限与查询工作台一致：所有登录角色可浏览结构（只读）。
"""
import threading
import time
from typing import Optional

from sqlalchemy import inspect, text

from ..models import DataSource, MetaTable, MetaColumn

# 系统库/模式默认隐藏（避免对象树被 information_schema 等淹没）
_SYSTEM_SCHEMAS = {
    "information_schema", "performance_schema", "mysql", "sys",
    "pg_catalog", "pg_toast", "system",
}
MAX_TABLES = 2000
MAX_SCHEMAS = 200
_MAX_COLS = 1000

_CACHE: dict = {}
_CACHE_LOCK = threading.Lock()
_TTL = {"schemas": 120, "objects": 60, "table": 30}


def invalidate(ds_id: Optional[int] = None):
    """清空内省缓存（数据源变更/采集后调用）。ds_id=None 时全清。"""
    with _CACHE_LOCK:
        if ds_id is None:
            _CACHE.clear()
        else:
            prefix = f"{ds_id}:"
            for k in [k for k in _CACHE if k.startswith(prefix)]:
                _CACHE.pop(k, None)


def _cached(kind: str, ds_id: int, suffix: str, refresh: bool, fn):
    key = f"{ds_id}:{kind}:{suffix}"
    now = time.time()
    if not refresh:
        with _CACHE_LOCK:
            hit = _CACHE.get(key)
            if hit and hit[0] > now:
                return hit[1]
    val = fn()  # 内省在锁外执行，避免慢源库阻塞其他请求
    ttl = 15 if val.get("error") else _TTL.get(kind, 60)  # 失败短缓存，便于快速恢复
    with _CACHE_LOCK:
        _CACHE[key] = (now + ttl, val)
    return val


def _ds_head(ds: DataSource) -> dict:
    return {"id": ds.id, "name": ds.name, "type": ds.type, "database": ds.database or ""}


def _prep(ds: DataSource):
    from .engine_registry import get_engine
    return get_engine(ds).dialect.identifier_preparer


def _quote(ds: DataSource, name: str) -> str:
    try:
        return _prep(ds).quote_identifier(name)
    except Exception:
        return name


def qualified_name(ds: DataSource, schema: str, table: str) -> str:
    """按方言转义的 schema.table（MaxCompute 用反引号语义原样拼接）。"""
    if ds.type == "maxcompute":
        return f"{schema}.{table}" if schema else table
    qt = _quote(ds, table)
    qs = _quote(ds, schema) if schema else ""
    return f"{qs}.{qt}" if qs else qt


def _default_schema(ds: DataSource, names: list) -> str:
    """推断默认库/模式。

    注意 PostgreSQL/Oracle 的 `database` 是数据库名而非 schema：
    PG 用 search_path 默认的 public，Oracle 用当前用户名（schema）。
    Trino 优先 params.schema；MySQL 系 database 即 schema。
    """
    if ds.type == "sqlite":
        return "main"
    params = ds.params if isinstance(ds.params, dict) else {}
    pref = str(params.get("schema") or "").strip()
    if pref and (not names or pref in names):
        return pref
    if ds.type == "postgres":
        if not names or "public" in names:
            return "public"
        return names[0]
    if ds.type == "oracle":
        if not names:
            return (ds.username or "").upper()
        user = (ds.username or "").upper()
        match = next((n for n in names if n.upper() == user), None)
        return match or names[0]
    if ds.type == "trino":
        return pref or (names[0] if names else "")
    if ds.type in ("hive", "spark") and ds.database:
        return ds.database if (not names or ds.database in names) else names[0]
    if ds.database:
        return ds.database
    return names[0] if names else ""


# ---------------- 元数据补充（注释/人工描述/行数） ----------------

def _meta_tables(db, ds: DataSource, schema: str) -> dict:
    """返回 {table_name: MetaTable}：按当前 schema 匹配，不跨库串用注释/行数。

    元数据采集统一把 `schema_name` 记为 ds.database（见 meta_service），
    而 PostgreSQL/Oracle 的实际默认 schema 分别是 public / 当前用户名，
    因此浏览默认 schema 时还要回退匹配 ds.database 的采集记录。
    """
    rows = (db.query(MetaTable)
              .filter(MetaTable.datasource_id == ds.id, MetaTable.dropped == False)  # noqa: E712
              .all())
    grouped: dict = {}
    for m in rows:
        grouped.setdefault(m.name, []).append(m)

    is_default = schema == _default_schema(ds, [])
    db_schema = ds.database if (is_default and ds.database and ds.database != schema) else ""
    out = {}
    for name, cands in grouped.items():
        pick = None
        for m in cands:
            if m.schema_name == schema:
                pick = m
                break
        if pick is None and db_schema:
            for m in cands:
                if m.schema_name == db_schema:
                    pick = m
                    break
        if pick is None:
            # 兼容未记录 schema 的旧元数据（默认库/模式场景）
            for m in cands:
                if not m.schema_name and schema in ("main", "default", "public", ""):
                    pick = m
                    break
        if pick is not None:
            out[name] = pick
    return out


def _meta_columns(db, table_id: int) -> dict:
    if not table_id:
        return {}
    return {c.name: c for c in
            db.query(MetaColumn)
              .filter(MetaColumn.table_id == table_id, MetaColumn.dropped == False)  # noqa: E712
              .all()}


# ---------------- 库/模式列表 ----------------

def list_schemas(db, ds: DataSource, refresh: bool = False) -> dict:
    def _load():
        error = ""
        names: list = []
        source = "live"
        if ds.type == "maxcompute":
            source = "metadata"
            names = [ds.database] if ds.database else []
        else:
            try:
                insp = inspect(_engine(ds))
                names = [str(n) for n in (insp.get_schema_names() or []) if n]
            except Exception as e:
                error = str(e)[:300]
                source = "metadata"
        if not names:  # 实时失败/无权限 → 已采集元数据 → 配置库名兜底
            source = "metadata"
            names = [r[0] for r in (db.query(MetaTable.schema_name)
                                      .filter(MetaTable.datasource_id == ds.id,
                                              MetaTable.schema_name != "")
                                      .distinct().all()) if r[0]]
        if not names:
            names = [ds.database or ("main" if ds.type == "sqlite" else "")]
        # 元数据把 schema_name 记为 ds.database；PG/Oracle 的真实 schema 名不同，
        # 降级展示时替换成实际默认 schema，避免对象树点开一个不存在的库
        if source == "metadata" and ds.type in ("postgres", "oracle") \
                and names == [ds.database]:
            names = [_default_schema(ds, [])]
        names = [n for n in names if n]
        user_names = [n for n in names if n.lower() not in _SYSTEM_SCHEMAS]
        if user_names:
            names = user_names
        names = list(dict.fromkeys(names))[:MAX_SCHEMAS]
        default = _default_schema(ds, names)
        return {
            "datasource": _ds_head(ds), "source": source, "error": error,
            "default": default,
            "schemas": [{"name": n, "is_default": n == default} for n in names],
        }

    return _cached("schemas", ds.id, "", refresh, _load)


def _engine(ds: DataSource):
    from .engine_registry import get_engine
    return get_engine(ds)


# ---------------- 表/视图列表 ----------------

def list_objects(db, ds: DataSource, schema: str = "", refresh: bool = False) -> dict:
    schema = schema or _default_schema(ds, [])
    key_suffix = schema

    def _load():
        meta_map = _meta_tables(db, ds, schema)
        source, error = "live", ""
        items: list = []
        if ds.type == "maxcompute":
            source = "metadata"
            try:
                from . import mc_client
                o = mc_client.get_odps(ds)
                for t in o.list_tables():
                    name = getattr(t, "name", str(t))
                    m = meta_map.get(name)
                    comment = getattr(t, "comment", "") or (m.comment if m else "") \
                        or (m.manual_desc if m else "")
                    items.append({"name": name, "type": "table", "comment": comment,
                                  "row_count": m.row_count if m else -1,
                                  "has_meta": bool(m)})
            except Exception as e:
                error = str(e)[:300]
                source = "metadata"
        else:
            try:
                insp = inspect(_engine(ds))
                sch = schema or None
                table_names = [str(n) for n in (insp.get_table_names(schema=sch) or [])]
                try:
                    view_names = [str(n) for n in (insp.get_view_names(schema=sch) or [])]
                except Exception:
                    view_names = []
                view_set = set(view_names)
                for name in list(dict.fromkeys(table_names + view_names)):
                    m = meta_map.get(name)
                    items.append({
                        "name": name,
                        "type": "view" if name in view_set else "table",
                        "comment": (m.comment if m else "") or (m.manual_desc if m else ""),
                        "row_count": m.row_count if m else -1,
                        "has_meta": bool(m),
                    })
            except Exception as e:
                error = str(e)[:300]
                source = "metadata"
        if source == "metadata" or not items:
            if not items and meta_map:
                source = "metadata"  # 实时为空（无权限/方言不支持）→ 已采集元数据兜底
            seen = {it["name"] for it in items}
            for name, m in meta_map.items():
                if name in seen:
                    continue
                items.append({"name": name, "type": m.table_type or "table",
                              "comment": m.comment or m.manual_desc,
                              "row_count": m.row_count or -1, "has_meta": True})
        truncated = len(items) > MAX_TABLES
        items = items[:MAX_TABLES]
        for it in items:
            it["schema"] = schema
            it["qualified"] = qualified_name(ds, schema, it["name"])
        items.sort(key=lambda x: (x["type"] != "table", x["name"].lower()))
        return {"datasource_id": ds.id, "schema": schema, "source": source,
                "error": error, "truncated": truncated, "tables": items}

    return _cached("objects", ds.id, key_suffix, refresh, _load)


# ---------------- 表结构详情 ----------------

def table_detail(db, ds: DataSource, schema: str, table: str,
                 refresh: bool = False) -> dict:
    schema = schema or _default_schema(ds, [])

    def _load():
        meta_map = _meta_tables(db, ds, schema)
        mt = meta_map.get(table)
        mcols = _meta_columns(db, mt.id if mt else 0)
        source, error = "live", ""
        columns: list = []
        indexes: list = []
        fks: list = []
        comment = (mt.comment if mt else "") or (mt.manual_desc if mt else "")
        row_count = mt.row_count if mt else -1
        table_type = (mt.table_type if mt else "table") or "table"
        is_view = table_type == "view"

        if ds.type == "maxcompute":
            source = "metadata"
            try:
                from . import mc_client
                columns = [{
                    "name": cname, "type": ctype, "nullable": None, "default": None,
                    "is_pk": bool(mcols.get(cname) and mcols[cname].is_pk),
                    "ordinal": i,
                    "comment": (mcols[cname].comment or mcols[cname].manual_desc)
                    if cname in mcols else "",
                } for i, (cname, ctype) in enumerate(mc_client.columns(ds, table))]
            except Exception as e:
                error = str(e)[:300]
                source = "metadata"
        else:
            try:
                insp = inspect(_engine(ds))
                sch = schema or None
                try:
                    if table in {str(n) for n in (insp.get_view_names(schema=sch) or [])}:
                        is_view = True
                        table_type = "view"
                except Exception:
                    pass
                raw_cols = insp.get_columns(table, schema=sch) or []
                pk_cols: set = set()
                try:
                    pk = insp.get_pk_constraint(table, schema=sch) or {}
                    pk_cols = set(pk.get("constrained_columns") or [])
                except Exception:
                    pass
                for i, c in enumerate(raw_cols):
                    cname = c.get("name")
                    mc = mcols.get(cname)
                    columns.append({
                        "name": cname,
                        "type": str(c.get("type") or ""),
                        "nullable": c.get("nullable"),
                        "default": _str_or_none(c.get("default")),
                        "is_pk": cname in pk_cols or bool(mc and mc.is_pk),
                        "ordinal": i,
                        "comment": (c.get("comment") or "")
                        or (mc.comment if mc else "") or (mc.manual_desc if mc else ""),
                    })
                try:
                    comment = (insp.get_table_comment(table, schema=sch) or {}).get("text") \
                        or comment
                except Exception:
                    pass
                try:
                    for ix in insp.get_indexes(table, schema=sch) or []:
                        indexes.append({"name": ix.get("name") or "",
                                        "columns": list(ix.get("column_names") or []),
                                        "unique": bool(ix.get("unique"))})
                except Exception:
                    pass
                try:
                    for fk in insp.get_foreign_keys(table, schema=sch) or []:
                        fks.append({"name": fk.get("name") or "",
                                    "columns": list(fk.get("constrained_columns") or []),
                                    "referred_table": fk.get("referred_table") or "",
                                    "referred_columns": list(fk.get("referred_columns") or [])})
                except Exception:
                    pass
            except Exception as e:
                error = str(e)[:300]
                source = "metadata"
                for mc in sorted(mcols.values(), key=lambda x: x.ordinal):
                    columns.append({
                        "name": mc.name, "type": mc.data_type, "nullable": None,
                        "default": None, "is_pk": bool(mc.is_pk), "ordinal": mc.ordinal,
                        "comment": mc.comment or mc.manual_desc,
                    })
        if source == "metadata" and not columns:  # 实时与补充都无数据时再兜底一次
            for mc in sorted(mcols.values(), key=lambda x: x.ordinal):
                columns.append({
                    "name": mc.name, "type": mc.data_type, "nullable": None,
                    "default": None, "is_pk": bool(mc.is_pk), "ordinal": mc.ordinal,
                    "comment": mc.comment or mc.manual_desc,
                })
        columns = columns[:_MAX_COLS]
        if not table_type and source == "live":
            table_type = "table"
        ddl, ddl_source = _fetch_ddl(ds, schema, table), "live"
        if not ddl:
            if is_view:
                # 视图不伪造 CREATE TABLE DDL（方言不支持取原始定义时宁可留空）
                ddl, ddl_source = "", ""
            else:
                ddl = _generate_ddl(ds, schema, table, columns)
                ddl_source = "generated"
        return {
            "datasource_id": ds.id, "schema": schema, "table": table,
            "qualified": qualified_name(ds, schema, table),
            "type": table_type, "comment": comment, "row_count": row_count,
            "source": source, "error": error,
            "columns": columns, "indexes": indexes, "foreign_keys": fks,
            "ddl": ddl, "ddl_source": ddl_source,
        }

    return _cached("table", ds.id, f"{schema}:{table}", refresh, _load)


def _str_or_none(v):
    if v is None:
        return None
    try:
        return str(v)
    except Exception:
        return None


def _fetch_ddl(ds: DataSource, schema: str, table: str) -> str:
    """尽力获取源库原始 DDL；不支持/无权限时返回空串（由生成 DDL 兜底）。"""
    try:
        eng = _engine(ds)
        if ds.type == "sqlite":
            with eng.connect() as conn:
                row = conn.execute(
                    text("SELECT sql FROM sqlite_master "
                         "WHERE name=:n AND type IN ('table','view')"), {"n": table}
                ).fetchone()
            return (row[0] or "") if row else ""
        if ds.type in ("mysql", "doris", "starrocks", "clickhouse"):
            qn = qualified_name(ds, schema, table)
            with eng.connect() as conn:
                rows = conn.execute(text(f"SHOW CREATE TABLE {qn}")).fetchall()
            if rows:
                row = rows[0]
                # MySQL: (Table, Create Table)；ClickHouse: (statement,) / 部分驱动仅一列
                return str(row[1] if len(row) > 1 else row[0]) or ""
    except Exception:
        return ""
    return ""


def _generate_ddl(ds: DataSource, schema: str, table: str, columns: list) -> str:
    if not columns:
        return ""
    qn = qualified_name(ds, schema, table)
    lines = []
    for c in columns:
        seg = f"  {_quote(ds, c['name'])} {c['type'] or 'TEXT'}"
        if c.get("is_pk"):
            seg += " PRIMARY KEY"
        if c.get("nullable") is False:
            seg += " NOT NULL"
        if c.get("default") not in (None, ""):
            seg += f" DEFAULT {c['default']}"
        lines.append(seg)
    return f"CREATE TABLE {qn} (\n" + ",\n".join(lines) + "\n)"
