"""调度服务凭证：Airflow 回调平台使用的长期服务 token。

背景：原先 factory DAG 携带的是人工从浏览器 localStorage 复制的用户 JWT（默认 12h 过期），
生产不可用。现改为：
1. PLATFORM_SERVICE_TOKEN 直填（最高优先级）；
2. PLATFORM_SERVICE_TOKEN_FILE 指定文件；
3. AIRFLOW_DAGS_DIR/.datapilot_api_token —— 平台启动时自动生成并写入与 airflow 共享的
   dags 卷，factory_dag.py 每次回调时读取，无需任何人工配置。

token 只用于 /api/sched/airflow/run|fail（调度回调），不用于常规用户接口。
"""
import hmac
import os
import secrets
import threading

from .. import config

TOKEN_FILENAME = ".datapilot_api_token"
_cache = {"token": ""}
_lock = threading.Lock()


def _token_path() -> str:
    if config.PLATFORM_SERVICE_TOKEN_FILE:
        return config.PLATFORM_SERVICE_TOKEN_FILE
    if config.AIRFLOW_DAGS_DIR:
        return os.path.join(config.AIRFLOW_DAGS_DIR, TOKEN_FILENAME)
    return ""


def reset_cache():
    with _lock:
        _cache["token"] = ""
        _cache["env_synced"] = False


def _write_token_file(path: str, tok: str):
    """原子写入共享卷（airflow 容器以非 root 运行，需要可读，故 0644）。"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(tok)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def get_service_token() -> str:
    """返回服务 token；未配置且无共享目录时返回空串（回调退化为 JWT 鉴权）。"""
    if config.PLATFORM_SERVICE_TOKEN:
        # 显式配置时同步到共享卷，factory 无需重复配置同一个环境变量
        path = _token_path()
        if path and not _cache["env_synced"]:
            with _lock:
                if not _cache["env_synced"]:
                    try:
                        _write_token_file(path, config.PLATFORM_SERVICE_TOKEN)
                    except OSError:
                        pass  # 共享卷不可写时，平台侧校验仍可用，factory 需自行配置 token
                    _cache["env_synced"] = True
        return config.PLATFORM_SERVICE_TOKEN
    path = _token_path()
    if not path:
        return ""
    with _lock:
        if _cache["token"]:
            return _cache["token"]
        try:
            with open(path, encoding="utf-8") as f:
                tok = f.read().strip()
            if tok:
                _cache["token"] = tok
                return tok
        except OSError:
            pass
        # 生成并原子写入共享卷
        tok = secrets.token_urlsafe(48)
        try:
            _write_token_file(path, tok)
            # 多 worker 并发首启时以落盘值为准
            try:
                with open(path, encoding="utf-8") as f:
                    tok = f.read().strip() or tok
            except OSError:
                pass
        except OSError:
            return ""
        _cache["token"] = tok
        return tok


def verify_service_token(token: str) -> bool:
    expected = get_service_token()
    return bool(expected) and bool(token) and hmac.compare_digest(expected, token)
