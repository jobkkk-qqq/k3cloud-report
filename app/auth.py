"""本地用户认证与权限控制（管理员 / 普通用户）。"""

import hashlib
import secrets
from datetime import datetime, timedelta

from fastapi import HTTPException, Request

from . import store

COOKIE_NAME = "k3r_session"
SESSION_DAYS = 7
PBKDF2_ITERATIONS = 200_000
ROLES = ("admin", "user")

DEFAULT_ADMIN_USERNAME = "admin"
DEFAULT_ADMIN_PASSWORD = "admin123"


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iterations, salt_hex, digest_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
        return secrets.compare_digest(digest.hex(), digest_hex)
    except (ValueError, AttributeError):
        return False


def _row_to_user(row) -> dict:
    return {
        "id": row["id"],
        "username": row["username"],
        "display_name": row["display_name"] or row["username"],
        "role": row["role"],
        "is_active": bool(row["is_active"]),
        "created_at": row["created_at"],
    }


def get_user_by_username(username: str):
    conn = store._connect()
    try:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def get_user_by_id(user_id: int):
    conn = store._connect()
    try:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def list_users() -> list[dict]:
    conn = store._connect()
    try:
        rows = conn.execute("SELECT * FROM users ORDER BY id").fetchall()
    finally:
        conn.close()
    return [_row_to_user(r) for r in rows]


def create_user(username: str, password: str, role: str = "user", display_name: str = "") -> dict:
    username = username.strip()
    if not username or len(username) < 2:
        raise ValueError("用户名至少 2 个字符")
    if len(password) < 6:
        raise ValueError("密码至少 6 位")
    if role not in ROLES:
        raise ValueError("角色只能是 admin 或 user")
    if get_user_by_username(username):
        raise ValueError("用户名已存在")
    conn = store._connect()
    try:
        cur = conn.execute(
            "INSERT INTO users (username, display_name, password_hash, role, is_active, created_at) "
            "VALUES (?, ?, ?, ?, 1, ?)",
            (username, display_name.strip() or username, hash_password(password), role, store.now_text()),
        )
        conn.commit()
        user_id = cur.lastrowid
    finally:
        conn.close()
    return _row_to_user(get_user_by_id(user_id))


def update_user(user_id: int, *, password: str | None = None, role: str | None = None,
                is_active: bool | None = None, display_name: str | None = None) -> dict:
    target = get_user_by_id(user_id)
    if not target:
        raise ValueError("用户不存在")
    fields, values = [], []
    if password is not None:
        if len(password) < 6:
            raise ValueError("密码至少 6 位")
        fields.append("password_hash = ?")
        values.append(hash_password(password))
    if role is not None:
        if role not in ROLES:
            raise ValueError("角色只能是 admin 或 user")
        fields.append("role = ?")
        values.append(role)
    if is_active is not None:
        fields.append("is_active = ?")
        values.append(1 if is_active else 0)
    if display_name is not None:
        fields.append("display_name = ?")
        values.append(display_name.strip() or target["username"])
    if fields:
        values.append(user_id)
        conn = store._connect()
        try:
            conn.execute(f"UPDATE users SET {', '.join(fields)} WHERE id = ?", values)
            conn.commit()
        finally:
            conn.close()
    if password is not None or is_active is False:
        revoke_user_sessions(user_id)
    return _row_to_user(get_user_by_id(user_id))


def delete_user(user_id: int) -> None:
    target = get_user_by_id(user_id)
    if not target:
        raise ValueError("用户不存在")
    if target["role"] == "admin":
        admins = [u for u in list_users() if u["role"] == "admin" and u["is_active"]]
        if len(admins) <= 1:
            raise ValueError("至少保留一个启用的管理员账号")
    conn = store._connect()
    try:
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        conn.commit()
    finally:
        conn.close()


def verify_login(username: str, password: str):
    row = get_user_by_username((username or "").strip())
    if not row or not row["is_active"]:
        return None
    if not verify_password(password or "", row["password_hash"]):
        return None
    return _row_to_user(row)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    created = datetime.now()
    expires = created + timedelta(days=SESSION_DAYS)
    conn = store._connect()
    try:
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (created.strftime("%Y-%m-%d %H:%M:%S"),))
        conn.execute(
            "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (
                _token_hash(token),
                user_id,
                created.strftime("%Y-%m-%d %H:%M:%S"),
                expires.strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return token


def delete_session(token: str) -> None:
    if not token:
        return
    conn = store._connect()
    try:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))
        conn.commit()
    finally:
        conn.close()


def revoke_user_sessions(user_id: int) -> None:
    conn = store._connect()
    try:
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        conn.commit()
    finally:
        conn.close()


def user_from_token(token: str | None) -> dict | None:
    if not token:
        return None
    conn = store._connect()
    try:
        row = conn.execute("SELECT * FROM sessions WHERE token_hash = ?", (_token_hash(token),)).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    if row["expires_at"] < datetime.now().strftime("%Y-%m-%d %H:%M:%S"):
        delete_session(token)
        return None
    user_row = get_user_by_id(row["user_id"])
    if not user_row or not user_row["is_active"]:
        return None
    return _row_to_user(user_row)


def request_token(request: Request) -> str | None:
    token = request.cookies.get(COOKIE_NAME)
    if token:
        return token
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None


def current_user(request: Request) -> dict:
    user = user_from_token(request_token(request))
    if not user:
        raise HTTPException(status_code=401, detail="未登录或登录已过期")
    return user


def bootstrap_admin() -> dict | None:
    """首次启动且没有任何用户时，创建默认管理员。"""
    import os

    conn = store._connect()
    try:
        count = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
    finally:
        conn.close()
    if count > 0:
        return None
    password = os.environ.get("K3R_ADMIN_PASSWORD") or DEFAULT_ADMIN_PASSWORD
    user = create_user(DEFAULT_ADMIN_USERNAME, password, role="admin", display_name="系统管理员")
    return {"username": user["username"], "password": password}
