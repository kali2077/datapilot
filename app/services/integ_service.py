"""数据集成服务：校验链、类型映射知识库、DataX JSON 渲染、内置同步执行器、试跑。"""
import datetime
import json
import re
import time
from typing import List, Optional

from sqlalchemy import text as _text
from sqlalchemy.orm import Session

from ..models import DataSource, SyncJob, SyncJobVersion, TypeMapping, Workflow, WorkflowNode, LineageEdge
from .. import config
from .engine_registry import get_engine, execute_write
from . import sqlguard

# ---------------------------------------------------------------- 类型映射

# family -> 各引擎目标类型（{n}/{p}/{s} 按源类型括号参数替换）
GENERIC_MAP = {
    "int":      {"mysql": "INT", "doris": "INT", "starrocks": "INT", "sqlite": "INTEGER",
                 "postgres": "INTEGER", "oracle": "NUMBER(10)", "clickhouse": "Int32", "mssql": "INT"},
    "bigint":   {"mysql": "BIGINT", "doris": "BIGINT", "starrocks": "BIGINT", "sqlite": "INTEGER",
                 "postgres": "BIGINT", "oracle": "NUMBER(19)", "clickhouse": "Int64", "mssql": "BIGINT"},
    "smallint": {"mysql": "SMALLINT", "doris": "SMALLINT", "starrocks": "SMALLINT", "sqlite": "INTEGER",
                 "postgres": "SMALLINT", "oracle": "NUMBER(5)", "clickhouse": "Int16", "mssql": "SMALLINT"},
    "tinyint":  {"mysql": "TINYINT", "doris": "TINYINT", "starrocks": "TINYINT", "sqlite": "INTEGER",
                 "postgres": "SMALLINT", "oracle": "NUMBER(3)", "clickhouse": "UInt8", "mssql": "TINYINT"},
    "varchar":  {"mysql": "VARCHAR({n})", "doris": "VARCHAR({n})", "starrocks": "VARCHAR({n})",
                 "sqlite": "TEXT", "postgres": "VARCHAR({n})", "oracle": "VARCHAR2({n})",
                 "clickhouse": "String"},
    "char":     {"mysql": "CHAR({n})", "doris": "CHAR({n})", "starrocks": "CHAR({n})",
                 "sqlite": "TEXT", "postgres": "CHAR({n})", "oracle": "CHAR({n})",
                 "clickhouse": "String"},
    "decimal":  {"mysql": "DECIMAL({p},{s})", "doris": "DECIMAL({p},{s})", "starrocks": "DECIMAL({p},{s})",
                 "sqlite": "NUMERIC", "postgres": "NUMERIC({p},{s})", "oracle": "NUMBER({p},{s})",
                 "clickhouse": "Decimal({p},{s})"},
    "float":    {"mysql": "DOUBLE", "doris": "DOUBLE", "starrocks": "DOUBLE", "sqlite": "REAL",
                 "postgres": "DOUBLE PRECISION", "oracle": "BINARY_DOUBLE", "clickhouse": "Float64", "mssql": "FLOAT"},
    "double":   {"mysql": "DOUBLE", "doris": "DOUBLE", "starrocks": "DOUBLE", "sqlite": "REAL",
                 "postgres": "DOUBLE PRECISION", "oracle": "BINARY_DOUBLE", "clickhouse": "Float64", "mssql": "FLOAT"},
    "datetime": {"mysql": "DATETIME", "doris": "DATETIME", "starrocks": "DATETIME", "sqlite": "TEXT",
                 "postgres": "TIMESTAMP", "oracle": "DATE", "clickhouse": "DateTime", "mssql": "DATETIME2"},
    "date":     {"mysql": "DATE", "doris": "DATE", "starrocks": "DATE", "sqlite": "TEXT",
                 "postgres": "DATE", "oracle": "DATE", "clickhouse": "Date", "mssql": "DATE"},
    "timestamp": {"mysql": "TIMESTAMP", "doris": "DATETIME", "starrocks": "DATETIME", "sqlite": "TEXT",
                  "postgres": "TIMESTAMP", "oracle": "TIMESTAMP", "clickhouse": "DateTime", "mssql": "DATETIME2"},
    "text":     {"mysql": "TEXT", "doris": "STRING", "starrocks": "STRING", "sqlite": "TEXT",
                 "postgres": "TEXT", "oracle": "CLOB", "clickhouse": "String", "mssql": "NVARCHAR(MAX)"},
    "json":     {"mysql": "TEXT", "doris": "STRING", "starrocks": "STRING", "sqlite": "TEXT",
                 "postgres": "TEXT", "oracle": "CLOB", "clickhouse": "String", "mssql": "NVARCHAR(MAX)"},
    "boolean":  {"mysql": "TINYINT", "doris": "BOOLEAN", "starrocks": "BOOLEAN", "sqlite": "INTEGER",
                 "postgres": "BOOLEAN", "oracle": "NUMBER(1)", "clickhouse": "UInt8", "mssql": "BIT"},
    "unknown":  {"mysql": "TEXT", "doris": "STRING", "starrocks": "STRING", "sqlite": "TEXT",
                 "postgres": "TEXT", "oracle": "VARCHAR2(4000)", "clickhouse": "String", "mssql": "NVARCHAR(4000)"},
}
HIVE_FAMILY = {
    "int": {"hive": "INT", "spark": "INT", "maxcompute": "INT"},
    "bigint": {"hive": "BIGINT", "spark": "BIGINT", "maxcompute": "BIGINT"},
    "smallint": {"hive": "SMALLINT", "spark": "SMALLINT", "maxcompute": "SMALLINT"},
    "tinyint": {"hive": "TINYINT", "spark": "TINYINT", "maxcompute": "TINYINT"},
    "varchar": {"hive": "VARCHAR({n})", "spark": "VARCHAR({n})", "maxcompute": "STRING"},
    "char": {"hive": "CHAR({n})", "spark": "CHAR({n})", "maxcompute": "STRING"},
    "decimal": {"hive": "DECIMAL({p},{s})", "spark": "DECIMAL({p},{s})",
                "maxcompute": "DECIMAL({p},{s})"},
    "float": {"hive": "FLOAT", "spark": "FLOAT", "maxcompute": "DOUBLE"},
    "double": {"hive": "DOUBLE", "spark": "DOUBLE", "maxcompute": "DOUBLE"},
    "datetime": {"hive": "TIMESTAMP", "spark": "TIMESTAMP", "maxcompute": "DATETIME"},
    "date": {"hive": "DATE", "spark": "DATE", "maxcompute": "DATETIME"},
    "timestamp": {"hive": "TIMESTAMP", "spark": "TIMESTAMP", "maxcompute": "DATETIME"},
    "text": {"hive": "STRING", "spark": "STRING", "maxcompute": "STRING"},
    "json": {"hive": "STRING", "spark": "STRING", "maxcompute": "STRING"},
    "boolean": {"hive": "BOOLEAN", "spark": "BOOLEAN", "maxcompute": "BOOLEAN"},
    "unknown": {"hive": "STRING", "spark": "STRING", "maxcompute": "STRING"},
}
for _fam, _m in HIVE_FAMILY.items():
    GENERIC_MAP.setdefault(_fam, {}).update(_m)

TRINO_FAMILY = {
    "int": {"trino": "INTEGER"}, "bigint": {"trino": "BIGINT"},
    "smallint": {"trino": "SMALLINT"}, "tinyint": {"trino": "TINYINT"},
    "varchar": {"trino": "VARCHAR({n})", "mssql": "NVARCHAR({n})"}, "char": {"trino": "CHAR({n})", "mssql": "NCHAR({n})"},
    "decimal": {"trino": "DECIMAL({p},{s})", "mssql": "DECIMAL({p},{s})"}, "float": {"trino": "REAL"},
    "double": {"trino": "DOUBLE"}, "datetime": {"trino": "TIMESTAMP"},
    "date": {"trino": "DATE"}, "timestamp": {"trino": "TIMESTAMP"},
    "text": {"trino": "VARCHAR"}, "json": {"trino": "JSON"},
    "boolean": {"trino": "BOOLEAN"}, "unknown": {"trino": "VARCHAR"},
}
for _fam, _m in TRINO_FAMILY.items():
    GENERIC_MAP.setdefault(_fam, {}).update(_m)

FAMILY_PATTERNS = [
    (r"^(bigint|long)", "bigint"), (r"^(tinyint)", "tinyint"), (r"^(smallint|short)", "smallint"),
    (r"^(int|integer)", "int"), (r"^(decimal|numeric)", "decimal"), (r"^(double)", "double"),
    (r"^(float|real)", "float"), (r"^(datetime)", "datetime"), (r"^(timestamp)", "timestamp"),
    (r"^(date)", "date"), (r"^(n?varchar|character varying)", "varchar"), (r"^(n?char)", "char"),
    (r"^(text|string)", "text"), (r"^(json)", "json"), (r"^(bool|boolean)", "boolean"),
]


def dtype_family(dtype: str) -> str:
    d = (dtype or "").lower()
    for pat, fam in FAMILY_PATTERNS:
        if re.match(pat, d):
            return fam
    return "unknown"


def _extract_paren(dtype: str):
    m = re.search(r"\(([^)]*)\)", dtype or "")
    if not m:
        return {}
    parts = [p.strip() for p in m.group(1).split(",")]
    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
        return {"p": parts[0], "s": parts[1]}
    if parts and parts[0].isdigit():
        return {"n": parts[0], "p": parts[0], "s": 0}
    return {}


def map_dtype(db: Session, source_dtype: str, target_engine: str) -> str:
    """知识库优先（前缀匹配），否则内置通用映射；模板参数 {n}/{p}/{s} 按源类型替换。
    starrocks 复用 doris 知识库行（MySQL 协议同族）。"""
    fam = dtype_family(source_dtype)
    kb_engine = "doris" if target_engine == "starrocks" else target_engine
    rows = (db.query(TypeMapping)
              .filter(TypeMapping.target_engine == kb_engine).all())
    d = source_dtype.lower()
    out = None
    for r in rows:
        if d.startswith(r.source_dtype.lower()):
            out = r.target_dtype
            break
    if out is None:
        fam_map = GENERIC_MAP.get(fam, GENERIC_MAP["unknown"])
        out = fam_map.get(target_engine) or fam_map.get("mysql", "TEXT")
    params = _extract_paren(source_dtype)
    for k, v in params.items():
        out = out.replace("{%s}" % k, str(v))
    return out.replace("{n}", "255").replace("{p}", "20").replace("{s}", "0")


def auto_columns(db: Session, job: SyncJob) -> List[dict]:
    """未显式指定列时，从源库实时拉取列并生成映射。"""
    ds = db.get(DataSource, job.source_datasource_id)
    eng = get_engine(ds)
    cols = []
    if job.source_query:
        rs = eng.execute(_text(f"SELECT * FROM ({job.source_query}) _probe LIMIT 1"))
        for c in rs.keys():
            cols.append({"source": c, "target": c, "source_type": "unknown"})
    else:
        from sqlalchemy import inspect as sa_inspect
        insp = sa_inspect(eng)
        for col in insp.get_columns(job.source_table):
            cols.append({"source": col["name"], "target": col["name"],
                         "source_type": str(col.get("type"))})
    target_ds = db.get(DataSource, job.target_datasource_id)
    for c in cols:
        c["target_type"] = map_dtype(db, c.get("source_type", ""), target_ds.type)
    return cols


# ---------------------------------------------------------------- 校验链

def validate_job(db: Session, job: SyncJob, trial: bool = False) -> List[dict]:
    """返回问题列表；level=error 会阻止发布，warning 仅提示。"""
    issues: List[dict] = []
    src = db.get(DataSource, job.source_datasource_id)
    dst = db.get(DataSource, job.target_datasource_id)
    if not src:
        issues.append({"level": "error", "message": "源数据源不存在"})
        return issues
    if not dst:
        issues.append({"level": "error", "message": "目标数据源不存在"})
        return issues
    if src.id == dst.id and job.source_table == job.target_table and not job.source_query:
        issues.append({"level": "error", "message": "源表与目标表相同"})
    for ds, tag in ((src, "源"), (dst, "目标")):
        try:
            from .engine_registry import test_connection
            test_connection(ds)
        except Exception as e:
            issues.append({"level": "error", "message": f"{tag}数据源连接失败: {e}"})
    # 列
    cols = (job.config or {}).get("columns") or []
    if not cols:
        try:
            if src.type == "maxcompute":
                from . import mc_client
                cols = [{"source": n, "target": n, "source_type": tp,
                         "target_type": map_dtype(db, tp, dst.type)}
                        for n, tp in mc_client.columns(src, job.source_table)]
            else:
                cols = auto_columns(db, job)
            job.config = dict(job.config or {})
            job.config["columns"] = cols
            db.commit()
            issues.append({"level": "info", "message": f"未指定列映射，已自动读取 {len(cols)} 列"})
        except Exception as e:
            issues.append({"level": "error", "message": f"读取源表结构失败: {e}"})
            return issues
    if not job.source_query:
        try:
            if src.type == "maxcompute":
                from . import mc_client
                live = {n for n, _ in mc_client.columns(src, job.source_table)}
            else:
                live = {c["name"] for c in __import__("sqlalchemy").inspect(
                    get_engine(src)).get_columns(job.source_table)}
            missing = [c["source"] for c in cols if c["source"] not in live]
            if missing:
                issues.append({"level": "error", "message": f"源表缺少列: {', '.join(missing)}"})
        except Exception as e:
            issues.append({"level": "error", "message": f"读取源表失败: {e}"})
    if not job.target_table:
        issues.append({"level": "error", "message": "目标表未填写"})
    # 目标表存在性
    if job.target_table:
        try:
            if dst.type == "maxcompute":
                from . import mc_client
                exists = job.target_table in mc_client.table_names(dst)
            else:
                from sqlalchemy import inspect as sa_inspect
                insp = sa_inspect(get_engine(dst))
                exists = job.target_table in (
                    insp.get_table_names() + insp.get_view_names())
            if not exists:
                issues.append({"level": "warning",
                               "message": f"目标表 {job.target_table} 不存在，执行时将按映射自动创建"})
        except Exception:
            pass
    # 类型映射检查
    for c in cols:
        st = c.get("source_type", "")
        tt = c.get("target_type") or map_dtype(db, st, dst.type)
        if dtype_family(st) == "unknown" and st:
            issues.append({"level": "warning",
                           "message": f"列 {c['source']} 类型 {st} 未收录，将按 TEXT 映射"})
        c["target_type"] = tt
    # 增量配置
    inc = (job.config or {}).get("increment") or {}
    if inc.get("enabled") and not job.source_query:
        if not inc.get("column"):
            issues.append({"level": "error", "message": "启用增量但未指定增量列"})
        mode = inc.get("mode", "max_value")
        if mode == "time_range" and not inc.get("expr"):
            issues.append({"level": "error",
                           "message": "增量模式=按表达式 但未填写时间表达式（如 ${bizdate}）；"
                                      "留空将按断点续传执行"})
        elif mode == "max_value":
            issues.append({"level": "info",
                           "message": f"增量模式=断点续传：首次自动全量，此后只同步 {inc['column']} 大于目标当前最大值的数据"})
    wm = (job.config or {}).get("write_mode", "append")
    if wm not in ("append", "truncate_insert", "replace"):
        issues.append({"level": "error", "message": f"未知写入模式: {wm}"})
    # 合并键（upsert）
    keys = (job.config or {}).get("upsert_keys") or []
    if keys:
        known = {c["target"] for c in cols}
        unknown = [k for k in keys if k not in known]
        if unknown:
            issues.append({"level": "error",
                           "message": f"合并键不在目标列中: {', '.join(unknown)}"})
        if wm in ("truncate_insert", "replace"):
            issues.append({"level": "warning",
                           "message": "合并键对 truncate_insert/replace 无意义（每次全量重写），建议改用 append"})
        if dst.type in ("doris", "starrocks", "clickhouse"):
            issues.append({"level": "info",
                           "message": f"{dst.type} 合并在建表时落定（UNIQUE KEY/ReplacingMergeTree），已有表不自动改模型"})
        elif dst.type not in ("mysql", "postgres"):
            issues.append({"level": "info",
                           "message": f"{dst.type} 走通用兜底合并（先删本批同键行再插入）"})
    # cron 在调度层校验
    return issues


def suggest_target_ddl(db: Session, job: SyncJob, cols: Optional[List[dict]] = None) -> str:
    """目标表不存在时的自动建表 DDL 建议（按目标引擎方言生成）。

    配置了 upsert_keys（合并键）时按引擎生成合并友好的表模型：
    mysql/sqlite/postgres -> PRIMARY KEY；doris/starrocks -> UNIQUE KEY 模型；
    clickhouse -> ReplacingMergeTree（后台合并去重）。
    """
    dst = db.get(DataSource, job.target_datasource_id)
    cols = cols if cols else ((job.config or {}).get("columns") or [])
    if not cols:
        return ""
    t = dst.type if dst else "mysql"
    q = '"' if t in ("trino", "postgres", "oracle") else "`"
    keys = [k for k in ((job.config or {}).get("upsert_keys") or [])
            if k in {c["target"] for c in cols}]
    defs = []
    for c in cols:
        tt = c.get("target_type") or ("STRING" if t in ("hive", "spark", "maxcompute") else "TEXT")
        defs.append(f"  {q}{c['target']}{q} {tt}")
    if keys and t in ("mysql", "sqlite", "postgres"):
        kq = ", ".join(f"{q}{k}{q}" for k in keys)
        defs.append(f"  PRIMARY KEY ({kq})")
    name = f"{q}{job.target_table}{q}"
    ddl = f"CREATE TABLE IF NOT EXISTS {name} (\n" + ",\n".join(defs) + "\n)"
    if keys and t in ("doris", "starrocks"):
        kq = ", ".join(f"`{k}`" for k in keys)
        ddl += f" UNIQUE KEY ({kq}) DISTRIBUTED BY HASH(`{keys[0]}`)"
    if t == "mysql":
        ddl += " DEFAULT CHARSET=utf8mb4"
    if t == "clickhouse":
        if keys:
            kq = ", ".join(f"`{k}`" for k in keys)
            ddl += f" ENGINE = ReplacingMergeTree ORDER BY ({kq})"
        else:
            ddl += " ENGINE = MergeTree ORDER BY tuple()"
    if t in ("hive", "spark"):
        ddl += " STORED AS PARQUET"
    if t == "maxcompute":
        ddl += " LIFECYCLE 36500"
    if t == "oracle":
        ddl = ddl.replace(" IF NOT EXISTS", "")  # Oracle 无该语义
    if (job.config or {}).get("partition_col"):
        ddl += f"\n-- 建议分区列: {job.config['partition_col']}（Doris/Hive 建议按天分区）"
    return ddl


# ---------------------------------------------------------------- DataX 渲染

def _jdbc(ds: DataSource) -> str:
    if ds.type == "mysql":
        return f"jdbc:mysql://{ds.host}:{ds.port or 3306}/{ds.database}?useUnicode=true&characterEncoding=utf8"
    if ds.type == "doris":
        return f"jdbc:mysql://{ds.host}:{ds.port or 9030}/{ds.database}?useUnicode=true&characterEncoding=utf8"
    if ds.type == "starrocks":
        return f"jdbc:mysql://{ds.host}:{ds.port or 9030}/{ds.database}?useUnicode=true&characterEncoding=utf8"
    if ds.type == "oracle":
        return f"jdbc:oracle:thin:@//{ds.host}:{ds.port or 1521}/{ds.database}"
    if ds.type == "clickhouse":
        return f"jdbc:clickhouse://{ds.host}:{ds.port or 8123}/{ds.database}"
    if ds.type == "postgres":
        return f"jdbc:postgresql://{ds.host}:{ds.port or 5432}/{ds.database}"
    if ds.type == "trino":
        cat = (ds.params or {}).get("catalog", "")
        return f"jdbc:trino://{ds.host}:{ds.port or 8080}" + (f"/{cat}" if cat else "")
    if ds.type in ("hive", "spark"):
        return f"jdbc:hive2://{ds.host}:{ds.port or (10000 if ds.type == 'hive' else 10001)}/{ds.database}"
    if ds.type == "mssql":
        return f"jdbc:sqlserver://{ds.host}:{ds.port or 1433};databaseName={ds.database};encrypt=false"
    return f"jdbc:sqlite:{(ds.params or {}).get('path', '')}"


def _driver(ds: DataSource) -> str:
    return {
        "mysql": "com.mysql.cj.jdbc.Driver",
        "doris": "com.mysql.cj.jdbc.Driver",
        "starrocks": "com.mysql.cj.jdbc.Driver",
        "oracle": "oracle.jdbc.OracleDriver",
        "clickhouse": "com.clickhouse.jdbc.ClickHouseDriver",
        "postgres": "org.postgresql.Driver",
        "trino": "io.trino.jdbc.TrinoDriver",
        "hive": "org.apache.hive.jdbc.HiveDriver",
        "spark": "org.apache.hive.jdbc.HiveDriver",
        "mssql": "com.microsoft.sqlserver.jdbc.SQLServerDriver",
        "sqlite": "org.sqlite.JDBC",
    }.get(ds.type, "")


def _pwd(ds: DataSource, mask: bool = False) -> str:
    """DataX JSON 里的口令（库内 Fernet 密文）。mask=True 时仅返回占位符，供落库/展示。"""
    if not ds.password_enc:
        return ""
    if mask:
        return "******"
    from ..security import decrypt_secret
    try:
        return decrypt_secret(ds.password_enc)
    except Exception:
        return ""


def _datax_creds(ds: DataSource, mask: bool = False):
    """DataX rdbms 插件要求 username/password 非空；SQLite 驱动实际忽略，补占位值。"""
    user = ds.username or ("datax" if ds.type == "sqlite" else "")
    pw = _pwd(ds, mask)
    if ds.type == "sqlite" and not pw:
        pw = "******" if mask else "datax"
    return user, pw


def render_datax_json(job: SyncJob, src: DataSource, dst: DataSource, cols: List[dict],
                      mask_secrets: bool = False, where_clause: str = "") -> str:
    """渲染 DataX JSON。

    mask_secrets=True 用于落库/页面展示（口令占位 ******）；执行时必须 False。
    where_clause 为增量条件（仅 reader where，source_query 任务忽略）。
    """
    # MaxCompute：阿里官方 odpsreader/odpswriter（非 JDBC 结构）
    if src.type == "maxcompute" or dst.type == "maxcompute":
        def _odps_plugin(ds: DataSource, direction: str) -> dict:
            base = {
                "accessId": ds.username,
                "accessKey": _pwd(ds, mask_secrets),
                "project": ds.database,
                "endpoint": (ds.params or {}).get("endpoint", ""),
                "column": [c["source" if direction == "reader" else "target"] for c in cols],
            }
            tbl = job.source_table if direction == "reader" else job.target_table
            base["table"] = tbl
            if direction == "reader" and where_clause and not job.source_query:
                base["where"] = where_clause
            part = (ds.params or {}).get("partition", "")
            if part:
                base["partition"] = part
            return {"name": f"odps{direction}", "parameter": base}
        return json.dumps({"job": {
            "setting": {"speed": {"channel": 2}, "errorLimit": {"record": 100}},
            "content": [{"reader": _odps_plugin(src, "reader"), "writer": _odps_plugin(dst, "writer")}],
        }}, ensure_ascii=False, indent=2)

    columns = [c["source"] for c in cols]
    tcolumns = [c["target"] for c in cols]
    if src.type == "mysql":
        reader = {"name": "mysqlreader", "parameter": {
            "username": src.username, "password": _pwd(src, mask_secrets),
            "column": columns,
            "connection": [{"jdbcUrl": [_jdbc(src)], "table": [job.source_table]}]}}
    elif src.type == "doris":
        reader = {"name": "rdbmsreader", "parameter": {
            "username": src.username, "password": _pwd(src, mask_secrets),
            "column": columns, "driverClassName": "com.mysql.cj.jdbc.Driver",
            "connection": [{"jdbcUrl": [_jdbc(src)], "table": [job.source_table]}]}}
    else:
        _su, _sp = _datax_creds(src, mask_secrets)
        reader = {"name": "rdbmsreader", "parameter": {
            "username": _su, "password": _sp,
            "column": columns, "driverClassName": _driver(src),
            "connection": [{"jdbcUrl": [_jdbc(src)], "table": [job.source_table]}]}}
    q = job.source_query
    if q:
        reader["parameter"]["querySql"] = [q]
        reader["parameter"].pop("column", None)
        reader["parameter"].pop("connection", None)
        reader["parameter"]["connection"] = [{"jdbcUrl": [_jdbc(src)]}]
    elif where_clause:
        reader["parameter"]["where"] = where_clause

    if dst.type == "doris":
        writer = {"name": "doriswriter", "parameter": {
            "username": dst.username, "password": _pwd(dst, mask_secrets),
            "column": tcolumns,
            "connection": [{"jdbcUrl": _jdbc(dst), "table": [job.target_table],
                            "database": dst.database}]}}
    elif dst.type == "mysql":
        writer = {"name": "mysqlwriter", "parameter": {
            "username": dst.username, "password": _pwd(dst, mask_secrets),
            "column": tcolumns,
            "connection": [{"jdbcUrl": _jdbc(dst), "table": [job.target_table]}]}}
    else:
        _du, _dp = _datax_creds(dst, mask_secrets)
        writer = {"name": "rdbmswriter", "parameter": {
            "username": _du, "password": _dp,
            "column": tcolumns, "driverClassName": _driver(dst),
            # rdbmswriter 的 jdbcUrl 是字符串（reader 才是数组）；写成数组 DataX 会把
            # JSON 数组文本当 URL，报 No suitable driver。
            "connection": [{"jdbcUrl": _jdbc(dst), "table": [job.target_table]}]}}
    jobjson = {
        "job": {
            "setting": {"speed": {"channel": 2}, "errorLimit": {"record": 100}},
            "content": [{"reader": reader, "writer": writer}],
        }
    }
    return json.dumps(jobjson, ensure_ascii=False, indent=2)


def mask_datax_json(text: str) -> str:
    """把已渲染 DataX JSON 中的口令/accessKey 替换为占位符（历史版本落库清洗/查询兜底）。"""
    if not text:
        return text
    return re.sub(r'("(?:password|accessKey)"\s*:\s*")[^"]*(")',
                  r"\1******\2", text)


def scrub_datax_versions(db: Session) -> int:
    """启动时清洗历史版本里可能残留的明文口令；返回清洗行数。"""
    n = 0
    rows = (db.query(SyncJobVersion)
              .filter(SyncJobVersion.rendered_datax_json != "").all())
    for v in rows:
        masked = mask_datax_json(v.rendered_datax_json)
        if masked != v.rendered_datax_json:
            v.rendered_datax_json = masked
            n += 1
    if n:
        db.commit()
    return n


def _sql_lit(v) -> str:
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, datetime.datetime):
        return "'" + v.strftime("%Y-%m-%d %H:%M:%S") + "'"
    if isinstance(v, datetime.date):
        return "'" + v.isoformat() + "'"
    return "'" + str(v).replace("'", "''") + "'"


def build_datax_where(db: Session, job: SyncJob,
                      logical_date: Optional[datetime.datetime] = None) -> str:
    """增量条件转成 DataX reader 可用的 WHERE 子句（字面量，无绑定参数）。

    与内置执行器的 build_source_sql 语义保持一致：time_range 用表达式，max_value
    以目标表当前最大值为断点；自定义 source_query 不叠加。
    """
    inc = (job.config or {}).get("increment") or {}
    if not inc.get("enabled") or not inc.get("column") or job.source_query:
        return ""
    src = db.get(DataSource, job.source_datasource_id)
    dst = db.get(DataSource, job.target_datasource_id)
    if not src or not dst:
        return ""
    col = _qi(src.type, inc["column"])
    mode = inc.get("mode", "max_value")
    if mode == "time_range" and inc.get("expr"):
        val = _resolve_increment(inc["expr"], logical_date or datetime.datetime.now())
        return f"{col} >= {_sql_lit(val)}"
    try:
        with get_engine(dst).connect() as conn:
            mx = conn.execute(_text(
                f"SELECT MAX({_qi(dst.type, inc['column'])}) "
                f"FROM {_qi(dst.type, job.target_table)}")).scalar()
        if mx is not None:
            return f"{col} > {_sql_lit(mx)}"
    except Exception:
        pass
    return ""


def datax_compatible(job: SyncJob) -> bool:
    """任务配置是否能被当前 DataX JSON 渲染完整表达。

    DataX 渲染只覆盖 append 写入；truncate/replace、合并键 upsert、pre/post SQL
    由内置执行器实现，这些任务即使配置了 DATAX_HOME 也回退内置执行器，避免语义丢失。
    """
    cfg = job.config or {}
    return ((cfg.get("write_mode", "append") == "append")
            and not cfg.get("upsert_keys")
            and not (cfg.get("pre_sql") or "").strip()
            and not (cfg.get("post_sql") or "").strip())


# ---------------------------------------------------------------- 内置执行器

def _resolve_increment(expr: str, logical_date: datetime.datetime) -> str:
    return (expr or "").replace("${bizdate}", logical_date.strftime("%Y-%m-%d")) \
                       .replace("${bizdate_nodash}", logical_date.strftime("%Y%m%d"))


def ensure_target_table(db: Session, job: SyncJob, cols: List[dict], log) -> bool:
    dst = db.get(DataSource, job.target_datasource_id)
    if dst.type == "maxcompute":
        from . import mc_client
        if job.target_table not in mc_client.table_names(dst):
            ddl = suggest_target_ddl(db, job, cols=cols).split("\n--")[0]
            log(f"[ddl] 目标表不存在，自动建表:\n{ddl}")
            mc_client.create_table(dst, ddl)
            return True
        return False
    from sqlalchemy import inspect as sa_inspect
    insp = sa_inspect(get_engine(dst))
    if job.target_table in insp.get_table_names():
        return False
    if dst.type == "oracle":
        raise ValueError("Oracle 目标表不存在——Oracle 不支持 IF NOT EXISTS 自动建表，请先手工建表")
    ddl = suggest_target_ddl(db, job, cols=cols).split("\n--")[0]
    log(f"[ddl] 目标表不存在，自动建表:\n{ddl}")
    eng = get_engine(dst)
    with eng.begin() as conn:
        conn.execute(_text(ddl))
    return True


def build_source_sql(db: Session, job: SyncJob, limit: Optional[int] = None,
                     logical_date: Optional[datetime.datetime] = None):
    ds = db.get(DataSource, job.source_datasource_id)
    cfg = job.config or {}
    cols = cfg.get("columns") or auto_columns(db, job)
    collist = ", ".join(f'`{c["source"]}`' for c in cols)
    if job.source_query:
        sql = f"SELECT * FROM ({job.source_query}) _src"
        params = {}
    else:
        sql = f"SELECT {collist} FROM `{job.source_table}`"
        params = {}
        inc = cfg.get("increment") or {}
        if inc.get("enabled") and inc.get("column"):
            col = inc["column"]
            mode = inc.get("mode", "max_value")
            if mode == "time_range" and inc.get("expr"):
                sql += f" WHERE `{col}` >= :_inc_expr"
                params["_inc_expr"] = _resolve_increment(inc["expr"], logical_date or datetime.datetime.now())
            else:  # max_value
                dst = db.get(DataSource, job.target_datasource_id)
                try:
                    with get_engine(dst).connect() as conn:
                        mx = conn.execute(_text(f'SELECT MAX(`{col}`) FROM `{job.target_table}`')).scalar()
                    if mx is not None:
                        sql += f" WHERE `{col}` > :_inc_max"
                        params["_inc_max"] = str(mx)
                except Exception:
                    pass
    if limit:
        if ds.type == "sqlite":
            sql += f" LIMIT {int(limit)}"
        else:
            sql += f" LIMIT {int(limit)}"
    return ds, sql, params, cols


def run_sync(db: Session, job: SyncJob, limit: Optional[int] = None, log=print,
             logical_date: Optional[datetime.datetime] = None,
             dry_run: bool = False) -> dict:
    """内置执行器：SQLAlchemy 跨源复制（增量/全量/写入模式/自动建表）。MaxCompute 走 pyodps 通道。

    dry_run=True（试跑校验模式）：读源取样本行但**不写目标、不执行 pre/post_sql、
    不清理目标数据** —— 目标表仍会自动创建（空表不影响 max_value 断点），
    用于发布前验证列映射与 SQL，且不污染增量断点。
    """
    src0 = db.get(DataSource, job.source_datasource_id)
    dst0 = db.get(DataSource, job.target_datasource_id)
    if (src0 and src0.type == "maxcompute") or (dst0 and dst0.type == "maxcompute"):
        if dry_run:
            log("[trial] MaxCompute 通道暂不支持校验模式，本次按真实执行")
        return _run_sync_mc(db, job, limit=limit, log=log, logical_date=logical_date)
    t0 = time.time()
    src, sql, params, cols = build_source_sql(db, job, limit=limit, logical_date=logical_date)
    # 自动读取的列映射落库，保证后续（DDL/发布/重跑）一致
    job.config = dict(job.config or {})
    if job.config.get("columns") != cols:
        job.config["columns"] = cols
        db.commit()
    dst = db.get(DataSource, job.target_datasource_id)
    cfg = job.config or {}
    write_mode = cfg.get("write_mode", "append")
    log(f"[job] {job.name} 源={src.name} 目标={dst.name}.{job.target_table} 模式={write_mode}"
        + ("（校验模式，不写入）" if dry_run else ""))
    src_eng = get_engine(src)
    created = ensure_target_table(db, job, cols, log)
    dst_eng = get_engine(dst)
    total = 0

    if dry_run:
        # 校验模式：只读源取样本，目标侧零写入（pre_sql/post_sql 均不执行）
        with src_eng.connect().execution_options(stream_results=True) as sconn:
            result = sconn.execute(_text(sql), params)
            cols_name = list(result.keys())
            rows = result.fetchmany(min(limit or 100, 100))
            preview = [[None if v is None else (str(v) if isinstance(v, (dict, list)) else v)
                        for v in r] for r in rows]
        dur = int((time.time() - t0) * 1000)
        log(f"[done] 校验模式：读取 {len(preview)} 行样本（未写入目标），耗时 {dur}ms")
        return {"read_rows": len(preview), "written_rows": 0, "duration_ms": dur,
                "auto_created": created, "dry_run": True,
                "preview_cols": cols_name, "preview_rows": preview}

    # pre_sql：写入前在目标库执行（如清史/建中间表）
    if (cfg.get("pre_sql") or "").strip():
        with dst_eng.begin() as dconn:
            dconn.execute(_text(cfg["pre_sql"]))
        log("[pre_sql] 执行完成")

    with src_eng.connect().execution_options(stream_results=True) as sconn:
        result = sconn.execute(_text(sql), params)
        # 目标列映射：按 columns 配置对齐
        tgt_cols = [c["target"] for c in cols]

        def chunk_iter(size=2000):
            while True:
                rows = result.fetchmany(size)
                if not rows:
                    break
                yield rows

        with dst_eng.begin() as dconn:
            if write_mode == "truncate_insert" and limit is None:
                dconn.execute(_text(f'DELETE FROM `{job.target_table}`'))
                log("[write] truncate_insert: 已清空目标表")
            if write_mode == "replace" and limit is None:
                pcol = cfg.get("partition_col")
                if pcol:
                    dconn.execute(_text(f'DELETE FROM `{job.target_table}` WHERE `{pcol}` = :_p'),
                                  {"_p": _resolve_increment("${bizdate}", logical_date or datetime.datetime.now())})
                    log(f"[write] replace: 已清理分区 {_resolve_increment('${bizdate}', logical_date or datetime.datetime.now())}")
                else:
                    dconn.execute(_text(f'DELETE FROM `{job.target_table}`'))
                    log("[write] replace: 已清空目标表（未配置分区列）")
            # 合并键（upsert）：按引擎选写入策略 —— 同键数据合并而非追加
            #   mysql -> ON DUPLICATE KEY UPDATE | postgres -> ON CONFLICT DO UPDATE
            #   其余（sqlite/oracle/mssql/hive/trino...）-> 分批先删本批键再插（兜底）；
            #   doris/starrocks（UNIQUE KEY 模型）与 clickhouse（ReplacingMergeTree）在建表时落定，写法不变
            upsert_keys = [k for k in (cfg.get("upsert_keys") or []) if k in tgt_cols]
            q = '"' if dst.type in ("postgres", "oracle", "trino") else "`"
            ph = ", ".join(f":c{i}" for i in range(len(tgt_cols)))
            collist = ", ".join(f"{q}{c}{q}" for c in tgt_cols)
            ins_sql = f"INSERT INTO {q}{job.target_table}{q} ({collist}) VALUES ({ph})"
            del_sql = ""
            if upsert_keys:
                nonkey = [c for c in tgt_cols if c not in upsert_keys]
                if dst.type == "mysql":
                    if nonkey:
                        upd = ", ".join(f"`{c}`=VALUES(`{c}`)" for c in nonkey)
                        ins_sql += f" ON DUPLICATE KEY UPDATE {upd}"
                    else:
                        ins_sql = ins_sql.replace("INSERT INTO", "INSERT IGNORE INTO", 1)
                elif dst.type == "postgres":
                    kq = ", ".join(f'"{k}"' for k in upsert_keys)
                    if nonkey:
                        upd = ", ".join(f'"{c}"=EXCLUDED."{c}"' for c in nonkey)
                        ins_sql += f" ON CONFLICT ({kq}) DO UPDATE SET {upd}"
                    else:
                        ins_sql += f" ON CONFLICT ({kq}) DO NOTHING"
                else:
                    where = " AND ".join(f"{q}{k}{q} = :uk{i}" for i, k in enumerate(upsert_keys))
                    del_sql = f"DELETE FROM {q}{job.target_table}{q} WHERE {where}"
                log(f"[write] 合并键（upsert）生效: {upsert_keys}（{dst.type}）")
            key_idx = [tgt_cols.index(k) for k in upsert_keys] if upsert_keys else []
            for rows in chunk_iter():
                batch = []
                for r in rows:
                    d = {}
                    for i, v in enumerate(r):
                        d[f"c{i}"] = None if v is None else (str(v) if isinstance(v, (dict, list)) else v)
                    batch.append(d)
                if del_sql:  # 兜底策略：先删本批同键行再插（幂等合并）
                    dconn.execute(_text(del_sql),
                                  [{f"uk{i}": d[f"c{key_idx[i]}"] for i in range(len(key_idx))}
                                   for d in batch])
                dconn.execute(_text(ins_sql), batch)
                total += len(batch)
                if total % 20000 < len(batch):
                    log(f"[progress] 已写入 {total} 行")
    # pre/post SQL
    for key in ("post_sql",):
        if (cfg.get(key) or "").strip():
            with dst_eng.begin() as dconn:
                dconn.execute(_text(cfg[key]))
            log(f"[{key}] 执行完成")
    dur = int((time.time() - t0) * 1000)
    log(f"[done] 写入 {total} 行，耗时 {dur}ms，自动建表={created}")
    return {"read_rows": total, "written_rows": total, "duration_ms": dur, "auto_created": created}


def _run_sync_mc(db: Session, job: SyncJob, limit=None, log=print,
                 logical_date: Optional[datetime.datetime] = None) -> dict:
    """含 MaxCompute 端的同步：pyodps 读/写 + 非 MC 端走 SQLAlchemy。当前 MC 目标仅支持 append。"""
    from . import mc_client
    from .engine_registry import run_query as _rq, get_engine as _ge
    t0 = time.time()
    src = db.get(DataSource, job.source_datasource_id)
    dst = db.get(DataSource, job.target_datasource_id)
    cfg = job.config or {}
    cols = cfg.get("columns") or []
    # 补列：mc 源用 pyodps schema，非 mc 源沿用实时探测
    if not cols:
        if src.type == "maxcompute":
            cols = [{"source": n, "target": n, "source_type": tp,
                     "target_type": map_dtype(db, tp, dst.type)}
                    for n, tp in mc_client.columns(src, job.source_table)]
        else:
            cols = auto_columns(db, job)
        cfg["columns"] = cols
        db.commit()
    for c in cols:
        c["target_type"] = c.get("target_type") or map_dtype(db, c.get("source_type", ""), dst.type)
    log(f"[job] {job.name} 源={src.name}({src.type}) 目标={dst.name}({dst.type}).{job.target_table} "
        f"模式={cfg.get('write_mode', 'append')}")
    write_mode = cfg.get("write_mode", "append")
    if dst.type == "maxcompute" and write_mode in ("truncate_insert", "replace"):
        raise ValueError("MaxCompute 目标当前仅支持 append 写入模式（truncate/replace 请使用 INSERT OVERWRITE 脚本节点）")

    # 1) 读全部行
    if src.type == "maxcompute":
        collist = ", ".join(c["source"] for c in cols)
        sql = f"SELECT {collist} FROM {job.source_table}"
        inc = cfg.get("increment") or {}
        if inc.get("enabled") and inc.get("column") and not job.source_query:
            sql += f" WHERE {inc['column']} > " + mc_client._sql_lit(
                _resolve_increment(inc.get("expr") or "", logical_date or datetime.datetime.now()))
        if limit:
            sql += f" LIMIT {int(limit)}"
        rows = mc_client.fetch_rows(src, sql)
        read_n = len(rows)
    else:
        if job.source_query:
            sql = f"SELECT * FROM ({job.source_query}) _src"
        else:
            collist = ", ".join(f'`{c["source"]}`' for c in cols) \
                if src.type not in ("trino", "postgres", "oracle") \
                else ", ".join(f'"{c["source"]}"' for c in cols)
            sql = f"SELECT {collist} FROM {_qi(src.type, job.source_table)}"
            inc = cfg.get("increment") or {}
            if inc.get("enabled") and inc.get("column") and not job.source_query:
                sql += f" WHERE {inc['column']} > '{_resolve_increment(inc.get('expr') or '', logical_date or datetime.datetime.now())}'"
        if limit:
            sql += f" LIMIT {int(limit)}"
        _, _rows, _ = _rq(src, sql, max_rows=limit or 10_000_000, timeout_s=600)
        rows = [tuple(r) for r in _rows]
        read_n = len(rows)
    log(f"[read] 读取 {read_n} 行")

    # 2) 自动建表（目标端）
    if dst.type == "maxcompute":
        if job.target_table not in mc_client.table_names(dst):
            ddl = suggest_target_ddl(db, job, cols=cols).split("\n--")[0]
            log(f"[ddl] 自动建表:\n{ddl}")
            mc_client.create_table(dst, ddl)
            log("[ddl] 完成")
    else:
        from sqlalchemy import inspect as _sa_i
        if job.target_table not in _sa_i(_ge(dst)).get_table_names():
            ddl = suggest_target_ddl(db, job, cols=cols).split("\n--")[0]
            log(f"[ddl] 自动建表:\n{ddl}")
            execute_write(dst, ddl)

    # 3) 写入
    tgt_cols = [c["target"] for c in cols]
    written = 0
    if dst.type == "maxcompute":
        written = mc_client.insert_rows(dst, job.target_table, tgt_cols, rows)
    else:
        dst_eng = _ge(dst)
        with dst_eng.begin() as dconn:
            if write_mode in ("truncate_insert", "replace") and limit is None:
                dconn.execute(_text(f'DELETE FROM `{job.target_table}`'))
                log("[write] 已清空目标表")
            ph = ", ".join(f":c{i}" for i in range(len(tgt_cols)))
            ins_sql = (f'INSERT INTO `{job.target_table}` (' +
                       ", ".join(f'`{c}`' for c in tgt_cols) + f") VALUES ({ph})")
            for i in range(0, len(rows), 2000):
                chunk = rows[i:i + 2000]
                batch = [{f"c{j}": v for j, v in enumerate(r)} for r in chunk]
                dconn.execute(_text(ins_sql), batch)
                written += len(chunk)
    if (cfg.get("post_sql") or "").strip():
        if dst.type == "maxcompute":
            mc_client.execute_write(dst, cfg["post_sql"])
        else:
            execute_write(dst, cfg["post_sql"])
        log("[post_sql] 执行完成")
    dur = int((time.time() - t0) * 1000)
    log(f"[done] 写入 {written} 行，耗时 {dur}ms")
    return {"read_rows": read_n, "written_rows": written, "duration_ms": dur,
            "auto_created": False}


def _qi(ds_type: str, name: str) -> str:
    return f'"{name}"' if ds_type in ("trino", "postgres", "oracle") else f"`{name}`"


def trial_run(db: Session, job: SyncJob, limit: int = 100, log=print,
              dry_run: bool = True) -> dict:
    """试跑 N 行，返回样本与统计；不改动状态。

    默认 dry_run=True（校验模式）：只读源不写目标 —— 不污染 max_value 增量断点；
    dry_run=False（真实写入）：走完整写入链路，验证 INSERT 对齐与写入模式。
    """
    from .engine_registry import run_query
    stats = run_sync(db, job, limit=limit, log=log, dry_run=dry_run)
    if stats.get("dry_run"):
        return {"stats": stats, "columns": stats.get("preview_cols") or [],
                "rows": [ [str(v) if v is not None else None for v in r]
                          for r in (stats.get("preview_rows") or [])[:10]]}
    dst = db.get(DataSource, job.target_datasource_id)
    try:
        sample_cols, sample_rows, _ = run_query(dst, f'SELECT * FROM {_qi(dst.type, job.target_table)} LIMIT 10',
                                                max_rows=10, timeout_s=15)
        return {"stats": stats, "columns": sample_cols,
                "rows": [[str(v) if v is not None else None for v in r] for r in sample_rows]}
    except Exception:
        # 部分引擎（如 oracle 无 LIMIT 语法）sample 失败不影响试跑结论
        return {"stats": stats, "columns": [], "rows": []}


# ---------------------------------------------------------------- 发布（联动调度）

def publish_job(db: Session, job: SyncJob, user, cron: str = "", depends_on=None) -> Workflow:
    """草稿 -> 发布：固化版本 + 渲染 DataX JSON + 创建/更新单节点工作流。"""
    from . import sched_service
    cols = (job.config or {}).get("columns") or auto_columns(db, job)
    job.config = dict(job.config or {})
    job.config["columns"] = cols
    src = db.get(DataSource, job.source_datasource_id)
    dst = db.get(DataSource, job.target_datasource_id)
    # 落库/页面只保留脱敏 JSON（明文口令不持久化；执行时按当前配置实时渲染）
    rendered = render_datax_json(job, src, dst, cols, mask_secrets=True)
    job.current_version += 1
    ver = SyncJobVersion(job_id=job.id, version=job.current_version,
                         config=json.loads(json.dumps(job.config, ensure_ascii=False)),
                         rendered_datax_json=rendered,
                         created_by=getattr(user, "username", "system"))
    db.add(ver)
    job.status = "published"
    wf = db.query(Workflow).filter(Workflow.sync_job_id == job.id).first()
    if not wf:
        # 工作流属主 = 同步任务属主；否则 owner_id 落 0，发布者（非 admin）无法再编辑/删除
        wf = Workflow(name=job.name, job_type="sync", sync_job_id=job.id,
                      owner_id=job.owner_id or getattr(user, "id", 0) or 0)
        db.add(wf)
        db.flush()
        node = WorkflowNode(workflow_id=wf.id, name=f"{job.name}_datax",
                            node_type="datax", config={"sync_job_id": job.id}, ordinal=0)
        db.add(node)
        db.flush()
    elif not wf.owner_id:
        # 兼容历史数据：早期发布的工作流 owner_id=0，重新发布时补上属主
        wf.owner_id = job.owner_id or getattr(user, "id", 0) or 0
    wf.schedule_cron = cron or wf.schedule_cron or ""
    wf.enabled = True
    wf.depends_on = depends_on or wf.depends_on or []
    db.commit()
    sched_service.apply_schedule(db, wf)
    # 血缘
    db.query(LineageEdge).filter(LineageEdge.job_type == "sync", LineageEdge.job_id == job.id).delete()
    db.add(LineageEdge(source_datasource_id=job.source_datasource_id, source_table=job.source_table,
                       target_datasource_id=job.target_datasource_id, target_table=job.target_table,
                       job_type="sync", job_id=job.id, workflow_id=wf.id))
    db.commit()
    # 发布即刷新目标数据源元数据（试跑自动建的表立刻进资产/地图）
    try:
        from . import meta_service
        meta_service.collect_datasource(db, dst)
        meta_service.meta_index.invalidate()
    except Exception:
        pass
    return wf


def offline_job(db: Session, job: SyncJob):
    from . import sched_service
    job.status = "offline"
    wf = db.query(Workflow).filter(Workflow.sync_job_id == job.id).first()
    if wf:
        wf.enabled = False
        db.commit()
        sched_service.apply_schedule(db, wf)
    db.commit()


def rollback_job(db: Session, job: SyncJob, version: int) -> dict:
    """回滚到指定版本配置。仅 draft/offline 任务可回滚（published 需先下线）。"""
    if job.status == "published":
        raise ValueError("已发布任务不可回滚，请先下线")
    ver = (db.query(SyncJobVersion)
             .filter(SyncJobVersion.job_id == job.id, SyncJobVersion.version == version)
             .first())
    if not ver:
        raise ValueError(f"版本 v{version} 不存在")
    import json as _json
    job.config = _json.loads(_json.dumps(ver.config, ensure_ascii=False))
    db.commit()
    return {"ok": True, "version": version, "config": job.config}


def delete_job(db: Session, job: SyncJob) -> dict:
    """删除任务：仅 draft/offline；随任务清理版本/血缘；无实例的伴随工作流一并删除。

    有实例的工作流保留（供历史实例查看），但必须切断 sync_job_id 关联并让出任务名——
    否则新任务复用被删任务的 id（SQLite rowid 复用/同 id 新建）时，
    publish_job 的 sync_job_id 查找会命中残留工作流，把新任务绑到旧工作流上。
    """
    if job.status == "published":
        raise ValueError("已发布任务不可删除，请先下线")
    from ..models import TaskInstance
    wf = db.query(Workflow).filter(Workflow.sync_job_id == job.id).first()
    wf_info = None
    if wf:
        has_instances = db.query(TaskInstance).filter(
            TaskInstance.workflow_id == wf.id).count() > 0
        if has_instances:
            wf.enabled = False
            wf.sync_job_id = 0  # 切断与已删任务的关联（防 id 复用错绑）
            wf.name = f"{wf.name[:117]}_deleted_{wf.id}"  # 让出任务名（防超 128 上限），新任务可重建同名工作流
            wf_info = {"workflow_id": wf.id, "kept": "已有运行实例，工作流保留并停用（已解除关联）"}
        else:
            db.query(WorkflowNode).filter(WorkflowNode.workflow_id == wf.id).delete()
            db.delete(wf)
            wf_info = {"workflow_id": wf.id, "deleted": True}
    db.query(SyncJobVersion).filter(SyncJobVersion.job_id == job.id).delete()
    db.query(LineageEdge).filter(LineageEdge.job_type == "sync",
                                 LineageEdge.job_id == job.id).delete()
    name = job.name
    db.delete(job)
    db.commit()
    return {"ok": True, "name": name, "workflow": wf_info}


def reset_target_impl(db: Session, job: SyncJob, drop: bool = False) -> dict:
    """重置目标表：TRUNCATE（不支持则退化 DELETE）；drop=True 连结构删（下次自动重建）。

    供 reset_target 路由与 Agent reset_target_table 工具共用；失败抛 ValueError。
    """
    dst = db.get(DataSource, job.target_datasource_id)
    if not dst or not job.target_table:
        raise ValueError("任务无目标表，无需重置")
    from .engine_registry import get_engine
    from sqlalchemy import text as _t
    eng = get_engine(dst)
    q = _qi(dst.type, job.target_table)
    mode = "drop" if drop else "truncate"
    try:
        stmt = (f"DROP TABLE IF EXISTS {q}" if drop else f"TRUNCATE TABLE {q}")
        with eng.begin() as conn:
            conn.execute(_t(stmt))
    except Exception:
        try:
            with eng.begin() as conn:
                conn.execute(_t(f"DELETE FROM {q}"))
            mode = "delete"
        except Exception as e:
            raise ValueError(f"重置目标表失败: {e}")
    return {"ok": True, "mode": mode, "table": job.target_table, "datasource": dst.name}


def job_trend_items(db: Session, wf: Workflow, limit: int = 12) -> list:
    """最近 N 次实例的状态/触发/耗时/写入行数（断流检测与趋势图数据源）。"""
    from ..models import TaskInstance, NodeRun
    insts = (db.query(TaskInstance)
               .filter(TaskInstance.workflow_id == wf.id)
               .order_by(TaskInstance.id.desc())
               .limit(max(1, min(limit, 50))).all())
    items = []
    for i in insts:
        rows = -1
        for r in db.query(NodeRun).filter(NodeRun.instance_id == i.id,
                                          NodeRun.rows_written >= 0).all():
            rows = max(rows, r.rows_written)
        dur_ms = 0
        if i.started_at and i.finished_at:
            dur_ms = int((i.finished_at - i.started_at).total_seconds() * 1000)
        items.append({"instance_id": i.id, "status": i.status,
                      "trigger_type": i.trigger_type,
                      "finished_at": str(i.finished_at or ""),
                      "duration_ms": dur_ms, "rows_written": rows})
    return list(reversed(items))


def compare_impl(db: Session, job: SyncJob, sample_rows: int = 200,
                 mode: str = "sample") -> dict:
    """数据比对核心（路由与 Agent compare_data 工具共用）。

    sample：行数 + 抽样元组差集；chunk：按合并键/增量列分 10 块逐块计数定位差异区间。
    失败抛 ValueError（路由转 400）。
    """
    from collections import Counter
    from .engine_registry import run_query
    if not job.source_table and not job.source_query:
        raise ValueError("任务无源表，无法比对")
    if mode == "chunk" and not job.source_table:
        raise ValueError("自定义查询任务无源表键列，仅支持抽样比对")
    src = db.get(DataSource, job.source_datasource_id)
    dst = db.get(DataSource, job.target_datasource_id)
    if not src or not dst:
        raise ValueError("源/目标数据源不存在")
    n = max(10, min(sample_rows, 5000))

    def count(ds, table, where=""):
        cols, rows, _ = run_query(ds, f"SELECT COUNT(*) AS c FROM {_qi(ds.type, table)}{where}",
                                  max_rows=1, timeout_s=120)
        return int(rows[0][0])

    src_cnt = count(src, job.source_table)
    dst_cnt = count(dst, job.target_table)
    out = {
        "source": {"datasource": src.name, "table": job.source_table, "rows": src_cnt},
        "target": {"datasource": dst.name, "table": job.target_table, "rows": dst_cnt},
        "row_diff": src_cnt - dst_cnt,
        "mode": mode,
    }
    consistent = src_cnt == dst_cnt

    if mode == "chunk" and job.source_table:
        cfg = job.config or {}
        key = next((k for k in (cfg.get("upsert_keys") or [])
                    if k in {c["target"] for c in (cfg.get("columns") or [])}), None)
        key = key or (cfg.get("increment") or {}).get("column") \
            or ((cfg.get("columns") or [{}])[0].get("target"))
        if not key:
            raise ValueError("无可用键列（合并键/增量列/列映射均空），无法分块比对")
        _, s_minmax, _ = run_query(src, f"SELECT MIN({_qi(src.type, key)}), MAX({_qi(src.type, key)})"
                                        f" FROM {_qi(src.type, job.source_table)}", max_rows=1, timeout_s=120)
        lo, hi = s_minmax[0][0], s_minmax[0][1]
        chunks, chunk_diffs, ok_chunks = 10, [], 0
        try:
            step = (int(hi) - int(lo) + 1) / chunks
        except (ValueError, TypeError):
            raise ValueError(f"键列 {key} 需为数值类型才能分块比对")
        for i in range(chunks):
            a = int(lo) + int(i * step)
            b = int(lo) + int((i + 1) * step) - (1 if i < chunks - 1 else 0)
            w = f" WHERE {_qi(src.type, key)} BETWEEN {a} AND {b}"
            sc_i = count(src, job.source_table, w)
            dc_i = count(dst, job.target_table, w.replace(_qi(src.type, key), _qi(dst.type, key)))
            if sc_i == dc_i:
                ok_chunks += 1
            else:
                chunk_diffs.append({"range": f"[{a}, {b}]", "source": sc_i, "target": dc_i})
        out.update({"chunk_key": key, "chunks_total": chunks, "chunks_ok": ok_chunks,
                    "chunk_diffs": chunk_diffs})
        consistent = consistent and not chunk_diffs

    _, s_rows, _ = run_query(src, f"SELECT * FROM {_qi(src.type, job.source_table)} LIMIT {n}",
                             max_rows=n, timeout_s=120)
    _, d_rows, _ = run_query(dst, f"SELECT * FROM {_qi(dst.type, job.target_table)} LIMIT {n}",
                             max_rows=n, timeout_s=120)
    sc, dc = Counter(tuple(str(v) for v in r) for r in s_rows), \
        Counter(tuple(str(v) for v in r) for r in d_rows)
    only_src = list((sc - dc).elements())
    only_dst = list((dc - sc).elements())
    out["sample"] = {"rows": n, "only_in_source": len(only_src), "only_in_target": len(only_dst),
                     "src_examples": [list(r)[:6] for r in only_src[:5]],
                     "dst_examples": [list(r)[:6] for r in only_dst[:5]]}
    out["consistent"] = consistent and not only_src and not only_dst
    return out
