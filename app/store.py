import json
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta

from .paths import DB_PATH, ensure_data_dir

_LOCK = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta_tables (
    db TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT,
    note TEXT,
    row_count INTEGER DEFAULT 0,
    captured_at TEXT,
    PRIMARY KEY (db, name)
);
CREATE TABLE IF NOT EXISTS meta_columns (
    db TEXT NOT NULL,
    table_name TEXT NOT NULL,
    column_name TEXT NOT NULL,
    ordinal INTEGER,
    data_type TEXT,
    max_length INTEGER,
    precision INTEGER,
    scale INTEGER,
    nullable INTEGER,
    is_pk INTEGER DEFAULT 0,
    description TEXT,
    note TEXT,
    PRIMARY KEY (db, table_name, column_name)
);
CREATE TABLE IF NOT EXISTS meta_fks (
    db TEXT NOT NULL,
    table_name TEXT NOT NULL,
    column_name TEXT NOT NULL,
    ref_table TEXT NOT NULL,
    ref_column TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    display_name TEXT,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at TEXT,
    expires_at TEXT
);
CREATE TABLE IF NOT EXISTS query_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT,
    user_id INTEGER,
    username TEXT,
    requirement TEXT,
    sql_text TEXT,
    ok INTEGER,
    error TEXT,
    elapsed_ms INTEGER,
    row_count INTEGER
);
CREATE INDEX IF NOT EXISTS idx_meta_columns_table ON meta_columns (db, table_name);
CREATE INDEX IF NOT EXISTS idx_meta_fks_table ON meta_fks (db, table_name);
CREATE TABLE IF NOT EXISTS report_cache (
    cache_key TEXT PRIMARY KEY,
    created_at TEXT,
    payload TEXT
);
CREATE TABLE IF NOT EXISTS run_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    run_id TEXT NOT NULL,
    user_id INTEGER,
    username TEXT,
    category TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'info',
    message TEXT NOT NULL DEFAULT '',
    elapsed_ms INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_run_logs_created ON run_logs (id DESC);
CREATE INDEX IF NOT EXISTS idx_run_logs_run ON run_logs (run_id, id);
"""


def _connect() -> sqlite3.Connection:
    ensure_data_dir()
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            conn.commit()
        finally:
            conn.close()


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def get_setting(key: str, default=None):
    conn = _connect()
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    finally:
        conn.close()
    if not row:
        return default
    try:
        return json.loads(row["value"])
    except (TypeError, ValueError):
        return default


def set_setting(key: str, value) -> None:
    conn = _connect()
    try:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )
        conn.commit()
    finally:
        conn.close()


DEFAULT_HISTORY_RETENTION_DAYS = 60
MIN_HISTORY_RETENTION_DAYS = 1
MAX_HISTORY_RETENTION_DAYS = 3650


def get_history_settings() -> dict:
    raw_days = get_setting("history_retention_days", DEFAULT_HISTORY_RETENTION_DAYS)
    try:
        days = int(raw_days)
    except (TypeError, ValueError):
        days = DEFAULT_HISTORY_RETENTION_DAYS
    days = max(MIN_HISTORY_RETENTION_DAYS, min(days, MAX_HISTORY_RETENTION_DAYS))
    return {
        "retention_days": days,
        "record_requirement": bool(get_setting("history_record_requirement", True)),
    }


def save_history_settings(retention_days: int, record_requirement: bool) -> dict:
    set_setting("history_retention_days", int(retention_days))
    set_setting("history_record_requirement", bool(record_requirement))
    purge_history()
    return get_history_settings()


def _history_cutoff(days: int) -> str:
    return (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


def purge_history() -> int:
    """删除超过保留天数的执行历史。"""
    settings = get_history_settings()
    cutoff = _history_cutoff(settings["retention_days"])
    conn = _connect()
    try:
        cur = conn.execute("DELETE FROM query_history WHERE created_at < ?", (cutoff,))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def clear_history() -> int:
    conn = _connect()
    try:
        cur = conn.execute("DELETE FROM query_history")
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def get_report_cache(cache_key: str) -> dict | None:
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT payload FROM report_cache WHERE cache_key = ?", (cache_key,)
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    try:
        data = json.loads(row["payload"])
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def set_report_cache(cache_key: str, payload: dict) -> None:
    conn = _connect()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO report_cache (cache_key, created_at, payload) VALUES (?, ?, ?)",
            (cache_key, now_text(), json.dumps(payload, ensure_ascii=False)),
        )
        conn.execute(
            "DELETE FROM report_cache WHERE cache_key NOT IN "
            "(SELECT cache_key FROM report_cache ORDER BY created_at DESC LIMIT 300)"
        )
        conn.commit()
    finally:
        conn.close()


def count_history() -> int:
    conn = _connect()
    try:
        return conn.execute("SELECT COUNT(*) AS c FROM query_history").fetchone()["c"]
    finally:
        conn.close()


def add_history(
    user: dict | None,
    requirement: str,
    sql_text: str,
    ok: bool,
    error: str,
    elapsed_ms: int,
    row_count: int,
) -> None:
    settings = get_history_settings()
    saved_requirement = (requirement or "") if settings["record_requirement"] else ""
    cutoff = _history_cutoff(settings["retention_days"])
    conn = _connect()
    try:
        conn.execute("DELETE FROM query_history WHERE created_at < ?", (cutoff,))
        conn.execute(
            "INSERT INTO query_history "
            "(created_at, user_id, username, requirement, sql_text, ok, error, elapsed_ms, row_count) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                now_text(),
                (user or {}).get("id"),
                (user or {}).get("username", ""),
                saved_requirement,
                sql_text or "",
                1 if ok else 0,
                error or "",
                elapsed_ms or 0,
                row_count or 0,
            ),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 运行日志（仅记录运行阶段与耗时，不记录业务结果数据）
# ---------------------------------------------------------------------------

MAX_RUN_LOG_ROWS = 5000


def new_run_id() -> str:
    return uuid.uuid4().hex[:12]


def add_run_log(
    run_id: str,
    user: dict | None,
    category: str,
    message: str,
    *,
    status: str = "info",
    elapsed_ms: int = 0,
) -> None:
    """追加一条运行日志；同一任务只保留最新一条 running 状态。"""
    if not run_id:
        return
    conn = _connect()
    try:
        conn.execute("UPDATE run_logs SET status = 'info' WHERE run_id = ? AND status = 'running'", (run_id,))
        conn.execute(
            "INSERT INTO run_logs "
            "(created_at, run_id, user_id, username, category, status, message, elapsed_ms) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                now_text(),
                run_id,
                (user or {}).get("id"),
                (user or {}).get("username", ""),
                category or "",
                status,
                message or "",
                int(elapsed_ms or 0),
            ),
        )
        conn.execute(
            "DELETE FROM run_logs WHERE id NOT IN "
            "(SELECT id FROM run_logs ORDER BY id DESC LIMIT ?)",
            (MAX_RUN_LOG_ROWS,),
        )
        conn.commit()
    finally:
        conn.close()


def list_run_logs(user: dict, limit: int = 200, category: str = "") -> list[dict]:
    """按权限读取运行日志：管理员可见全部，普通用户仅可见自己的记录。"""
    limit = max(1, min(int(limit or 200), 500))
    sql = (
        "SELECT id, created_at, run_id, username, category, status, message, elapsed_ms "
        "FROM run_logs WHERE 1 = 1"
    )
    params: list = []
    if (user or {}).get("role") != "admin":
        sql += " AND user_id = ?"
        params.append((user or {}).get("id"))
    if category:
        sql += " AND category = ?"
        params.append(category)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    conn = _connect()
    try:
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    now = datetime.now()
    result: list[dict] = []
    for r in rows:
        item = dict(r)
        if item["status"] == "running":
            try:
                started = datetime.strptime(item["created_at"], "%Y-%m-%d %H:%M:%S")
                item["elapsed_ms"] = max(0, int((now - started).total_seconds() * 1000))
            except (TypeError, ValueError):
                item["elapsed_ms"] = item.get("elapsed_ms") or 0
        result.append(item)
    return result


def clear_run_logs() -> int:
    conn = _connect()
    try:
        cur = conn.execute("DELETE FROM run_logs")
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def mark_interrupted_run_logs() -> int:
    """服务启动时把上次异常退出遗留的 running 日志标记为中断。"""
    conn = _connect()
    try:
        cur = conn.execute(
            "UPDATE run_logs SET status = 'error', "
            "message = message || '（服务重启，任务中断）' WHERE status = 'running'"
        )
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()
