import re
import time
from decimal import Decimal
from datetime import date, datetime, time as dt_time

import pyodbc

DEFAULT_DRIVER = "ODBC Driver 17 for SQL Server"
LOGIN_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


class OdbcError(RuntimeError):
    pass


def available_drivers() -> list[str]:
    try:
        drivers = pyodbc.drivers()
    except Exception:
        return []
    sql_drivers = [d for d in drivers if "sql server" in d.lower()]
    return sorted(sql_drivers, reverse=True) or drivers


def default_driver() -> str:
    drivers = available_drivers()
    for d in drivers:
        if "ODBC Driver" in d:
            return d
    return drivers[0] if drivers else DEFAULT_DRIVER


def build_conn_str(cfg: dict) -> str:
    driver = cfg.get("driver") or DEFAULT_DRIVER
    parts = [
        f"DRIVER={{{driver}}}",
        f"SERVER={cfg.get('server', '').strip()}",
    ]
    database = (cfg.get("database") or "").strip()
    if database:
        parts.append(f"DATABASE={database}")
    if cfg.get("trusted_connection"):
        parts.append("Trusted_Connection=yes")
    else:
        parts.append(f"UID={cfg.get('username', '').strip()}")
        parts.append(f"PWD={cfg.get('password', '')}")
    parts.append("TrustServerCertificate=yes")
    parts.append("Encrypt=no")
    return ";".join(parts) + ";"


def connect(cfg: dict, *, timeout: int = 10, readonly: bool = True) -> pyodbc.Connection:
    if not (cfg.get("server") or "").strip():
        raise OdbcError("尚未配置 ODBC 服务器地址")
    try:
        return pyodbc.connect(
            build_conn_str(cfg),
            timeout=timeout,
            readonly=readonly,
            autocommit=True,
        )
    except pyodbc.Error as exc:
        raise OdbcError(f"ODBC 连接失败: {exc}")


PERMISSION_CHECK_SQL = (
    "SELECT SUSER_SNAME() AS login_name, DB_NAME() AS database_name, "
    "IS_MEMBER('db_datareader') AS in_datareader, "
    "IS_MEMBER('db_datawriter') AS in_datawriter, "
    "IS_MEMBER('db_ddladmin') AS in_ddladmin, "
    "IS_MEMBER('db_owner') AS in_db_owner, "
    "IS_SRVROLEMEMBER('sysadmin') AS in_sysadmin, "
    "HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'INSERT') AS can_insert, "
    "HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'UPDATE') AS can_update, "
    "HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'DELETE') AS can_delete, "
    "HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'CREATE TABLE') AS can_create_table, "
    "HAS_PERMS_BY_NAME('tempdb', 'DATABASE', 'CREATE TABLE') AS can_create_temp"
)

OBJECT_WRITE_GRANTS_SQL = (
    "SELECT TOP 20 OBJECT_SCHEMA_NAME(p.major_id) + '.' + OBJECT_NAME(p.major_id) AS object_name, "
    "p.permission_name AS permission_name "
    "FROM sys.database_permissions p "
    "WHERE p.state IN ('G', 'W', 'A') AND p.class = 1 "
    "AND p.permission_name IN ('INSERT', 'UPDATE', 'DELETE', 'ALTER', 'CONTROL', 'TAKE OWNERSHIP') "
    "AND p.grantee_principal_id IN ("
    "SELECT DATABASE_PRINCIPAL_ID() "
    "UNION "
    "SELECT m.role_principal_id FROM sys.database_role_members m "
    "WHERE m.member_principal_id = DATABASE_PRINCIPAL_ID())"
)


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return False


def _collect_permission(cur) -> dict:
    """在当前连接上执行权限体检，判断该账号对账套库是否只读。"""
    cur.execute(PERMISSION_CHECK_SQL)
    names = [d[0] for d in (cur.description or [])]
    row = cur.fetchone()
    raw = dict(zip(names, row)) if row else {}

    grants: list[dict] = []
    try:
        cur.execute(OBJECT_WRITE_GRANTS_SQL)
        gnames = [d[0] for d in (cur.description or [])]
        for grows in cur.fetchall():
            item = dict(zip(gnames, grows))
            grants.append(
                {
                    "object": str(item.get("object_name") or ""),
                    "permission": str(item.get("permission_name") or ""),
                }
            )
    except pyodbc.Error:
        grants = []

    roles = {
        "sysadmin": _as_bool(raw.get("in_sysadmin")),
        "db_owner": _as_bool(raw.get("in_db_owner")),
        "db_datawriter": _as_bool(raw.get("in_datawriter")),
        "db_ddladmin": _as_bool(raw.get("in_ddladmin")),
        "db_datareader": _as_bool(raw.get("in_datareader")),
    }
    # tempdb 建临时表权限用实际探测判断：HAS_PERMS_BY_NAME 跨库查询 tempdb 对普通登录名不准确
    temp_allowed = False
    try:
        cur.execute("CREATE TABLE #k3_perm_probe (id int)")
        cur.execute("DROP TABLE #k3_perm_probe")
        temp_allowed = True
    except pyodbc.Error:
        temp_allowed = False

    perms = {
        "insert": _as_bool(raw.get("can_insert")),
        "update": _as_bool(raw.get("can_update")),
        "delete": _as_bool(raw.get("can_delete")),
        "create_table": _as_bool(raw.get("can_create_table")),
        "create_temp_table": temp_allowed,
    }

    reasons: list[str] = []
    if roles["sysadmin"]:
        reasons.append("sysadmin 服务器角色")
    if roles["db_owner"]:
        reasons.append("db_owner 数据库角色")
    if roles["db_datawriter"]:
        reasons.append("db_datawriter 数据库角色")
    if roles["db_ddladmin"]:
        reasons.append("db_ddladmin 数据库角色")
    for key, label in (
        ("insert", "INSERT"),
        ("update", "UPDATE"),
        ("delete", "DELETE"),
        ("create_table", "CREATE TABLE"),
    ):
        if perms[key]:
            reasons.append(f"账套库具备 {label} 权限")
    if grants:
        sample = "、".join(f"{g['object']}({g['permission']})" for g in grants[:5])
        shown = sample + ("……" if len(grants) > 5 else "")
        reasons.append(f"存在对象级写授权：{shown}")

    return {
        "login": str(raw.get("login_name") or ""),
        "database": str(raw.get("database_name") or ""),
        "readonly": not reasons,
        "writable_reasons": reasons,
        "roles": roles,
        "permissions": perms,
        "object_write_grants": grants,
        "temp_table_allowed": perms["create_temp_table"],
    }


def check_account_permissions(cfg: dict) -> dict:
    """单独执行账号权限体检（只读查询）。"""
    conn = connect(cfg, timeout=8, readonly=True)
    try:
        return _collect_permission(conn.cursor())
    except pyodbc.Error as exc:
        raise OdbcError(str(exc))
    finally:
        conn.close()


def _quote_ident(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def _quote_str(value: str) -> str:
    return "N'" + value.replace("'", "''") + "'"


def create_readonly_account(cfg: dict, login_name: str, password: str) -> dict:
    """用当前已保存的连接账号，自动创建专用只读登录名并授予 db_datareader。

    需要当前账号具备建登录名/建用户权限（如 sa、sysadmin、db_owner）。
    已存在同名登录名时不修改其密码，只补齐数据库用户与只读角色；
    创建/补齐完成后用新账号做一次权限体检，必须为只读才返回成功。
    """
    login = (login_name or "").strip()
    if not LOGIN_NAME_RE.match(login):
        raise OdbcError("登录名只能由字母、数字、下划线组成，且以字母或下划线开头（最长 64 位）")
    if len(password or "") < 8:
        raise OdbcError("只读账号密码至少 8 位，且需满足 SQL Server 密码复杂度要求")
    db = (cfg.get("database") or "").strip()
    if not db:
        raise OdbcError("尚未配置数据库实体")

    steps: list[str] = []
    conn = connect(cfg, timeout=15)
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM sys.server_principals WHERE name = ?", (login,))
        login_exists = int(cur.fetchone()[0] or 0) > 0
        if not login_exists:
            cur.execute(
                f"CREATE LOGIN {_quote_ident(login)} WITH PASSWORD = {_quote_str(password)}, "
                "CHECK_POLICY = ON, CHECK_EXPIRATION = OFF"
            )
            steps.append(f"已创建登录名 {login}")
        else:
            steps.append(f"登录名 {login} 已存在（不修改其密码），继续补齐用户与只读角色")

        cur.execute("SELECT COUNT(*) FROM sys.database_principals WHERE name = ?", (login,))
        user_exists = int(cur.fetchone()[0] or 0) > 0
        if not user_exists:
            cur.execute(
                f"CREATE USER {_quote_ident(login)} FOR LOGIN {_quote_ident(login)} WITH DEFAULT_SCHEMA = dbo"
            )
            steps.append(f"已在数据库 {db} 创建用户")
        else:
            cur.execute(
                "SELECT COUNT(*) FROM sys.database_principals dp "
                "JOIN sys.server_principals sp ON dp.sid = sp.sid "
                "WHERE dp.name = ? AND sp.name = ?",
                (login, login),
            )
            if int(cur.fetchone()[0] or 0) == 0:
                raise OdbcError(
                    f"数据库中已存在同名用户 {login}，但它未映射到服务器登录名 {login}，请手工处理"
                )
            steps.append(f"数据库用户 {login} 已存在，跳过创建")

        cur.execute("SELECT IS_ROLEMEMBER('db_datareader', ?)", (login,))
        row = cur.fetchone()
        in_role = row[0] if row else None
        if in_role != 1:
            cur.execute(f"ALTER ROLE db_datareader ADD MEMBER {_quote_ident(login)}")
            steps.append("已加入 db_datareader 只读角色")
        else:
            steps.append("已处于 db_datareader 只读角色中")
    except pyodbc.Error as exc:
        raise OdbcError(f"创建只读账号失败: {exc}")
    finally:
        conn.close()

    new_cfg = {**cfg, "username": login, "password": password, "trusted_connection": False}
    try:
        permission = check_account_permissions(new_cfg)
    except OdbcError as exc:
        raise OdbcError(
            f"只读账号已创建/已存在，但用该密码登录验证失败（若登录名是已存在的，请更换登录名）：{exc}"
        )
    if not permission.get("readonly"):
        reasons = "、".join(permission.get("writable_reasons") or []) or "具备写权限"
        raise OdbcError(f"账号 {login} 体检未通过只读要求（{reasons}），未切换")
    return {"permission": permission, "steps": steps}


def test_connection(cfg: dict) -> dict:
    conn = None
    try:
        conn = connect(cfg, timeout=8)
        cur = conn.cursor()
        cur.execute("SELECT @@VERSION, DB_NAME(), @@SERVERNAME")
        row = cur.fetchone()
        version = str(row[0]).splitlines()[0].strip() if row and row[0] else ""
        permission = {}
        try:
            permission = _collect_permission(cur)
        except Exception:
            permission = {}
        return {
            "ok": True,
            "version": version,
            "database": row[1] if row else "",
            "server": row[2] if row else "",
            "permission": permission,
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        if conn is not None:
            conn.close()


def list_databases(cfg: dict) -> list[str]:
    conn = connect({**cfg, "database": "master"}, timeout=8)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT name FROM sys.databases "
            "WHERE database_id > 4 AND state = 0 ORDER BY name"
        )
        return [r[0] for r in cur.fetchall()]
    finally:
        conn.close()


def _serialize(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, dt_time):
        return value.strftime("%H:%M:%S")
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    return str(value)


def execute_query(cfg: dict, sql: str, *, max_rows: int = 50000, timeout: int = 60, progress=None) -> dict:
    started = time.perf_counter()

    def notify(message: str) -> None:
        if not progress:
            return
        try:
            progress(message)
        except Exception:
            pass

    notify("正在连接数据库…")
    conn = connect(cfg, timeout=10, readonly=True)
    try:
        conn.timeout = timeout
        cur = conn.cursor()
        notify(f"已连接数据库，正在提交 SQL（超时 {timeout} 秒）…")
        notify("SQL 已提交数据库，正在执行，等待返回结果…")
        cur.execute(sql)
        notify("数据库执行完成，正在获取结果集…")
        # 批次脚本（建 # 临时表 → 灌数 → 查询）中前几条语句不返回结果集，跳过直到最后一条 SELECT
        while cur.description is None:
            if not cur.nextset():
                break
        description = cur.description
        if not description:
            notify("脚本执行完成，没有返回结果集")
            return {
                "columns": [],
                "rows": [],
                "row_count": 0,
                "truncated": False,
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
            }
        columns = [{"name": d[0]} for d in description]
        notify("正在读取查询结果…")
        raw_rows = cur.fetchmany(max_rows + 1)
        truncated = len(raw_rows) > max_rows
        rows = [[_serialize(v) for v in r] for r in raw_rows[:max_rows]]
        notify(f"数据读取完成，共读取 {len(rows)} 行" + ("（超过上限已截断）" if truncated else ""))
        return {
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "truncated": truncated,
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
        }
    except pyodbc.Error as exc:
        raise OdbcError(str(exc))
    finally:
        conn.close()
