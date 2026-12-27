import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from . import auth, export, llm, metadata, odbc, security, sql_generator, sql_guard, store

router = APIRouter()

MAX_CACHE_ITEMS = 20
_RESULT_CACHE: "OrderedDict[str, dict]" = OrderedDict()
_CACHE_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# 依赖与配置读写
# ---------------------------------------------------------------------------

def get_current_user(request: Request) -> dict:
    return auth.current_user(request)


def require_admin(user: dict = Depends(get_current_user)) -> dict:
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


def load_odbc_cfg() -> dict:
    raw = store.get_setting("odbc") or {}
    return {
        "driver": raw.get("driver") or odbc.default_driver(),
        "server": raw.get("server", ""),
        "database": raw.get("database", ""),
        "username": raw.get("username", ""),
        "password": security.decrypt_text(raw.get("password_enc", "")),
        "trusted_connection": bool(raw.get("trusted_connection")),
    }


def save_odbc_cfg(record: dict) -> None:
    store.set_setting("odbc", record)


def odbc_record_from_body(body: "OdbcBody") -> dict:
    saved = store.get_setting("odbc") or {}
    password = body.password if body.password else security.decrypt_text(saved.get("password_enc", ""))
    return {
        "driver": (body.driver or odbc.default_driver()).strip(),
        "server": (body.server or "").strip(),
        "database": (body.database or "").strip(),
        "username": (body.username or "").strip(),
        "trusted_connection": bool(body.trusted_connection),
        "password_enc": security.encrypt_text(password) if password else "",
    }


def odbc_runtime_cfg(record: dict) -> dict:
    return {
        "driver": record["driver"],
        "server": record["server"],
        "database": record["database"],
        "username": record["username"],
        "password": security.decrypt_text(record.get("password_enc", "")),
        "trusted_connection": record["trusted_connection"],
    }


def load_llm_cfg() -> dict:
    raw = store.get_setting("llm") or {}
    return {
        "base_url": raw.get("base_url") or llm.DEFAULT_BASE_URL,
        "api_key": security.decrypt_text(raw.get("api_key_enc", "")),
        "model": raw.get("model") or llm.DEFAULT_MODEL,
        "temperature": raw.get("temperature", 0.0),
    }


def llm_record_from_body(body: "LLMBody") -> dict:
    saved = store.get_setting("llm") or {}
    api_key = body.api_key if body.api_key else security.decrypt_text(saved.get("api_key_enc", ""))
    return {
        "base_url": (body.base_url or llm.DEFAULT_BASE_URL).strip(),
        "model": (body.model or llm.DEFAULT_MODEL).strip(),
        "temperature": float(body.temperature) if body.temperature is not None else None,
        "api_key_enc": security.encrypt_text(api_key) if api_key else "",
    }


def llm_runtime_cfg(record: dict) -> dict:
    return {
        "base_url": record["base_url"],
        "model": record["model"],
        "temperature": record["temperature"],
        "api_key": security.decrypt_text(record.get("api_key_enc", "")),
    }


def _fail(exc: Exception, status_code: int = 400) -> HTTPException:
    return HTTPException(status_code=status_code, detail=str(exc))


def _elapsed_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------

class LoginBody(BaseModel):
    username: str
    password: str


class ChangePasswordBody(BaseModel):
    old_password: str
    new_password: str


class UserCreateBody(BaseModel):
    username: str
    password: str
    role: str = "user"
    display_name: str = ""


class UserUpdateBody(BaseModel):
    password: str | None = None
    role: str | None = None
    is_active: bool | None = None
    display_name: str | None = None


class OdbcBody(BaseModel):
    driver: str | None = None
    server: str | None = None
    database: str | None = None
    username: str | None = None
    password: str | None = None
    trusted_connection: bool = False
    allow_writable: bool = False
    auto_readonly: bool = True
    ro_username: str = ""
    ro_password: str = ""


class CreateReadonlyUserBody(BaseModel):
    username: str = ""
    password: str = ""
    switch: bool = True


class SwitchRoleBody(BaseModel):
    role: str


DEFAULT_RO_PASSWORD = "K3Ro#ReadOnly2026!"


def _derive_active_role(raw: dict) -> str:
    role = raw.get("active_role")
    if role in ("admin", "readonly"):
        return role
    cur = (raw.get("username") or "").strip().lower()
    ro = (raw.get("ro_username") or "").strip().lower()
    if cur and ro and cur == ro:
        return "readonly"
    return "admin" if cur else ""


def _is_setup_locked(raw: dict) -> bool:
    flag = raw.get("setup_locked")
    if isinstance(flag, bool):
        return flag
    return (
        _derive_active_role(raw) == "readonly"
        and bool((raw.get("ro_username") or "").strip())
        and bool(raw.get("ro_password_enc"))
    )


def _save_permission_check(permission: dict) -> None:
    if permission:
        store.set_setting(
            "odbc_ro_check",
            {"checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), **permission},
        )


class LLMBody(BaseModel):
    base_url: str | None = None
    api_key: str | None = None
    model: str | None = None
    temperature: float | None = None


class NoteBody(BaseModel):
    note: str = ""


class GenerateBody(BaseModel):
    requirement: str
    hints: list[str] = Field(default_factory=list)
    force: bool = False
    base_sql: str = ""
    plan: dict | None = None
    clarifications: list[dict] | str = Field(default_factory=list)


class FindTablesBody(BaseModel):
    fields: str = ""
    limit: int = 30


class FixBody(BaseModel):
    requirement: str = ""
    sql: str
    error: str
    tables: list[str] = Field(default_factory=list)


class ExecuteBody(BaseModel):
    sql: str
    requirement: str = ""
    max_rows: int = 50000
    timeout: int = 600


class HistorySettingsBody(BaseModel):
    retention_days: int = store.DEFAULT_HISTORY_RETENTION_DAYS
    record_requirement: bool = True


# ---------------------------------------------------------------------------
# 认证
# ---------------------------------------------------------------------------

def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=auth.COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=auth.SESSION_DAYS * 86400,
        path="/",
    )


@router.post("/auth/login")
def login(body: LoginBody, response: Response):
    user = auth.verify_login(body.username, body.password)
    if not user:
        raise HTTPException(status_code=401, detail="用户名或密码错误，或账号已停用")
    token = auth.create_session(user["id"])
    _set_session_cookie(response, token)
    return {"user": user}


@router.post("/auth/logout")
def logout(request: Request, response: Response):
    auth.delete_session(auth.request_token(request) or "")
    response.delete_cookie(auth.COOKIE_NAME, path="/")
    return {"ok": True}


@router.get("/auth/me")
def me(user: dict = Depends(get_current_user)):
    return {"user": user}


@router.post("/auth/change-password")
def change_password(body: ChangePasswordBody, response: Response, user: dict = Depends(get_current_user)):
    record = auth.get_user_by_id(user["id"])
    if not record or not auth.verify_password(body.old_password, record["password_hash"]):
        raise HTTPException(status_code=400, detail="原密码不正确")
    if len(body.new_password) < 6:
        raise HTTPException(status_code=400, detail="新密码至少 6 位")
    try:
        auth.update_user(user["id"], password=body.new_password)
    except ValueError as exc:
        raise _fail(exc)
    token = auth.create_session(user["id"])
    _set_session_cookie(response, token)
    return {"ok": True}


# ---------------------------------------------------------------------------
# 用户管理（管理员）
# ---------------------------------------------------------------------------

@router.get("/users")
def users_list(_: dict = Depends(require_admin)):
    return {"users": auth.list_users()}


@router.post("/users")
def users_create(body: UserCreateBody, _: dict = Depends(require_admin)):
    try:
        user = auth.create_user(body.username, body.password, body.role, body.display_name)
    except ValueError as exc:
        raise _fail(exc)
    return {"user": user}


@router.patch("/users/{user_id}")
def users_update(user_id: int, body: UserUpdateBody, admin: dict = Depends(require_admin)):
    if user_id == admin["id"] and (
        (body.role is not None and body.role != "admin") or body.is_active is False
    ):
        raise HTTPException(status_code=400, detail="不能降级或停用当前登录的管理员账号")
    try:
        user = auth.update_user(
            user_id,
            password=body.password,
            role=body.role,
            is_active=body.is_active,
            display_name=body.display_name,
        )
    except ValueError as exc:
        raise _fail(exc)
    return {"user": user}


@router.delete("/users/{user_id}")
def users_delete(user_id: int, admin: dict = Depends(require_admin)):
    if user_id == admin["id"]:
        raise HTTPException(status_code=400, detail="不能删除当前登录的账号")
    try:
        auth.delete_user(user_id)
    except ValueError as exc:
        raise _fail(exc)
    return {"ok": True}


# ---------------------------------------------------------------------------
# 系统配置（管理员）
# ---------------------------------------------------------------------------

@router.get("/config")
def config_get(_: dict = Depends(require_admin)):
    raw_odbc = store.get_setting("odbc") or {}
    raw_llm = store.get_setting("llm") or {}
    return {
        "odbc": {
            "driver": raw_odbc.get("driver") or odbc.default_driver(),
            "server": raw_odbc.get("server", ""),
            "database": raw_odbc.get("database", ""),
            "username": raw_odbc.get("username", ""),
            "trusted_connection": bool(raw_odbc.get("trusted_connection")),
            "has_password": bool(raw_odbc.get("password_enc")),
            "auto_readonly": bool(raw_odbc.get("auto_readonly", True)),
            "ro_username": raw_odbc.get("ro_username", ""),
            "ro_has_password": bool(raw_odbc.get("ro_password_enc")),
            "admin_username": raw_odbc.get("admin_username", ""),
            "admin_has_password": bool(raw_odbc.get("admin_password_enc")),
            "active_role": _derive_active_role(raw_odbc),
            "setup_locked": _is_setup_locked(raw_odbc),
            "default_ro_password": DEFAULT_RO_PASSWORD,
        },
        "permission": store.get_setting("odbc_ro_check"),
        "llm": {
            "base_url": raw_llm.get("base_url") or llm.DEFAULT_BASE_URL,
            "model": raw_llm.get("model") or llm.DEFAULT_MODEL,
            "temperature": raw_llm.get("temperature", 0.0),
            "has_api_key": bool(raw_llm.get("api_key_enc")),
        },
    }


@router.get("/config/drivers")
def config_drivers(_: dict = Depends(require_admin)):
    return {"drivers": odbc.available_drivers(), "default": odbc.DEFAULT_DRIVER}


@router.put("/config/odbc")
def config_save_odbc(body: OdbcBody, _: dict = Depends(require_admin)):
    if not (body.server or "").strip():
        raise HTTPException(status_code=400, detail="请填写服务器地址")
    prev = store.get_setting("odbc") or {}
    record = odbc_record_from_body(body)
    check = odbc.test_connection(odbc_runtime_cfg(record))
    if not check.get("ok"):
        raise HTTPException(
            status_code=400,
            detail=f"连接测试未通过，配置未保存：{check.get('error', '未知错误')}",
        )
    permission = check.get("permission") or {}
    writable = bool(permission) and not permission.get("readonly", False)

    if body.ro_password and len(body.ro_password) < 8:
        raise HTTPException(status_code=400, detail="只读账号密码至少 8 位（留空沿用已保存密码或使用默认密码）")
    ro_username = (body.ro_username or "").strip() or (prev.get("ro_username") or "").strip() or "k3_report_ro"
    ro_pass = body.ro_password or security.decrypt_text(prev.get("ro_password_enc", ""))

    # 用管理员账号保存：后台自动创建/校验只读账号并切换为只读连接（默认行为）
    if writable and body.auto_readonly:
        used_default = False
        if not ro_pass:
            ro_pass = DEFAULT_RO_PASSWORD
            used_default = True
        submitted_username = record["username"]
        submitted_password_enc = record["password_enc"]
        try:
            auto_result = odbc.create_readonly_account(odbc_runtime_cfg(record), ro_username, ro_pass)
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"自动创建只读账号失败，连接配置未保存：{exc}。"
                    "请确认管理员账号具备建登录名/建用户权限（如 sa、sysadmin、db_owner）。"
                ),
            )
        steps = list(auto_result.get("steps") or [])
        if used_default and ro_pass == DEFAULT_RO_PASSWORD:
            steps.append(f"未填写只读账号密码，已使用默认密码 {DEFAULT_RO_PASSWORD}")
        permission = auto_result["permission"]
        record = {
            "driver": record["driver"],
            "server": record["server"],
            "database": record["database"],
            "username": ro_username,
            "trusted_connection": False,
            "password_enc": security.encrypt_text(ro_pass),
            "ro_username": ro_username,
            "ro_password_enc": security.encrypt_text(ro_pass),
            "admin_username": submitted_username,
            "admin_password_enc": submitted_password_enc,
            "active_role": "readonly",
            "auto_readonly": True,
            "setup_locked": True,
            "allow_writable_ack": False,
        }
        save_odbc_cfg(record)
        _save_permission_check(permission)
        return {
            "ok": True,
            "permission": permission,
            "setup_locked": True,
            "readonly_username": ro_username,
            "steps": steps,
            "auto_readonly": {"enabled": True, "steps": steps, "switched": True},
        }

    # 兼容：API 显式关闭自动只读时，沿用可写确认逻辑（界面不提供该开关）
    if writable and not body.allow_writable:
        reasons = "、".join(permission.get("writable_reasons") or []) or "具备写权限"
        raise HTTPException(
            status_code=409,
            detail=(
                f"当前数据库账号具备写权限（{reasons}）。建议改用专用只读账号（db_datareader）；"
                "如确需继续使用该账号，请确认风险后重试。"
            ),
        )
    record["allow_writable_ack"] = bool(writable and body.allow_writable)
    record["auto_readonly"] = bool(body.auto_readonly)
    admin_username = (prev.get("admin_username") or "").strip()
    admin_password_enc = prev.get("admin_password_enc") or ""
    if writable:
        admin_username = record["username"]
        admin_password_enc = record["password_enc"]
        record["active_role"] = "admin"
        record["setup_locked"] = False
    else:
        record["active_role"] = "readonly"
        cur_u = (record.get("username") or "").strip()
        cur_pwd_enc = record.get("password_enc", "")
        if cur_u:
            ro_username = cur_u
            record["ro_username"] = ro_username
            record["ro_password_enc"] = cur_pwd_enc
        else:
            record["ro_username"] = ro_username
            if prev.get("ro_password_enc") and (prev.get("ro_username") or "") == ro_username:
                record["ro_password_enc"] = prev["ro_password_enc"]
        record["setup_locked"] = True
    record["admin_username"] = admin_username
    record["admin_password_enc"] = admin_password_enc
    if ro_username and "ro_username" not in record:
        record["ro_username"] = ro_username
    if not writable and "ro_password_enc" not in record and prev.get("ro_password_enc"):
        record["ro_password_enc"] = prev["ro_password_enc"]

    save_odbc_cfg(record)
    _save_permission_check(permission)
    return {
        "ok": True,
        "permission": permission,
        "setup_locked": _is_setup_locked(record),
        "readonly_username": record.get("ro_username") if not writable else "",
        "steps": [],
        "auto_readonly": {
            "enabled": bool(body.auto_readonly),
            "steps": [],
            "switched": not writable,
        },
    }


@router.post("/config/odbc/create-readonly-user")
def config_create_readonly_user(body: CreateReadonlyUserBody, _: dict = Depends(require_admin)):
    raw = store.get_setting("odbc") or {}
    if not raw.get("server") or not raw.get("database"):
        raise HTTPException(status_code=400, detail="请先保存数据库连接配置，再创建只读账号")
    if body.password and len(body.password) < 8:
        raise HTTPException(status_code=400, detail="只读账号密码至少 8 位（留空使用默认密码）")

    # 优先使用已保存的管理员账号凭据执行创建；没有时回退到当前活动账号
    saved_admin_user = (raw.get("admin_username") or "").strip()
    saved_admin_pass_enc = raw.get("admin_password_enc") or ""
    if saved_admin_user and saved_admin_pass_enc:
        priv_cfg = odbc_runtime_cfg(
            {
                "driver": raw["driver"],
                "server": raw["server"],
                "database": raw["database"],
                "username": saved_admin_user,
                "password_enc": saved_admin_pass_enc,
                "trusted_connection": False,
            }
        )
        using_saved_admin = True
    else:
        priv_cfg = load_odbc_cfg()
        using_saved_admin = False

    priv_check = odbc.test_connection(priv_cfg)
    if not priv_check.get("ok"):
        raise HTTPException(
            status_code=400,
            detail=f"管理员连接测试未通过：{priv_check.get('error', '未知错误')}",
        )
    priv_perm = priv_check.get("permission") or {}
    if priv_perm.get("readonly"):
        raise HTTPException(
            status_code=400,
            detail=(
                "当前用于创建的账号是只读账号，不能创建登录名/用户。"
                "请在上方连接表单用管理员账号（如 sa）保存一次（密码会加密保存），"
                "之后点“创建只读账号”会自动使用该管理员账号，无需再输入管理员密码。"
            ),
        )

    ro_username = (body.username or "").strip() or (raw.get("ro_username") or "").strip() or "k3_report_ro"
    custom_password = bool(body.password)
    if body.password:
        ro_password = body.password
    elif ro_username.lower() == (raw.get("ro_username") or "").lower() and raw.get("ro_password_enc"):
        ro_password = security.decrypt_text(raw["ro_password_enc"])
    else:
        ro_password = DEFAULT_RO_PASSWORD

    try:
        result = odbc.create_readonly_account(priv_cfg, ro_username, ro_password)
    except Exception as exc:
        raise _fail(exc)
    permission = result["permission"]
    steps = list(result["steps"])
    if not custom_password and ro_password == DEFAULT_RO_PASSWORD:
        steps.append(f"未填写只读账号密码，已使用默认密码 {DEFAULT_RO_PASSWORD}")
    elif not custom_password:
        steps.append("未填写只读账号密码，已沿用已保存的只读账号密码")

    record = dict(raw)
    if not using_saved_admin:
        record["admin_username"] = priv_cfg["username"]
        record["admin_password_enc"] = security.encrypt_text(priv_cfg["password"])
    record["ro_username"] = ro_username
    record["ro_password_enc"] = security.encrypt_text(ro_password)
    switched = False
    if body.switch:
        record.update(
            {
                "username": ro_username,
                "password_enc": security.encrypt_text(ro_password),
                "trusted_connection": False,
                "active_role": "readonly",
                "setup_locked": True,
            }
        )
        record.pop("allow_writable_ack", None)
        switched = True
    elif not record.get("active_role"):
        record["active_role"] = _derive_active_role(raw)
    save_odbc_cfg(record)
    _save_permission_check(permission)
    return {
        "ok": True,
        "steps": steps,
        "permission": permission,
        "switched": switched,
        "used_default_password": (not custom_password) and ro_password == DEFAULT_RO_PASSWORD,
        "username": ro_username,
    }


@router.post("/config/odbc/switch")
def config_switch_role(body: SwitchRoleBody, _: dict = Depends(require_admin)):
    raw = store.get_setting("odbc") or {}
    if not raw.get("server") or not raw.get("database"):
        raise HTTPException(status_code=400, detail="请先保存数据库连接配置")
    role = (body.role or "").strip().lower()
    if role not in ("admin", "readonly"):
        raise HTTPException(status_code=400, detail="role 只能为 admin 或 readonly")

    if role == "readonly":
        target_username = (raw.get("ro_username") or "").strip()
        target_password_enc = raw.get("ro_password_enc") or ""
        if not target_username or not target_password_enc:
            raise HTTPException(
                status_code=400,
                detail="尚未保存只读账号凭据，请先创建只读账号（或在上方连接表单以只读账号保存一次）",
            )
    else:
        target_username = (raw.get("admin_username") or "").strip()
        target_password_enc = raw.get("admin_password_enc") or ""
        if not target_username or not target_password_enc:
            raise HTTPException(
                status_code=400,
                detail=(
                    "尚未保存管理员账号凭据。请在上方连接表单用管理员账号（如 sa）保存一次"
                    "（会要求确认可写风险，密码将加密保存）；保存后即可在此一键切换，无需再输入密码。"
                ),
            )

    target_record = dict(raw)
    target_record.update(
        {
            "username": target_username,
            "password_enc": target_password_enc,
            "trusted_connection": False,
        }
    )
    check = odbc.test_connection(odbc_runtime_cfg(target_record))
    if not check.get("ok"):
        raise HTTPException(
            status_code=400,
            detail=f"切换到{'管理员' if role == 'admin' else '只读'}账号失败：{check.get('error', '未知错误')}",
        )
    permission = check.get("permission") or {}
    if role == "readonly" and not permission.get("readonly"):
        raise HTTPException(
            status_code=400,
            detail=f"已保存的只读账号 {target_username} 当前不是只读账号，已取消切换",
        )
    if role == "admin" and permission.get("readonly"):
        raise HTTPException(
            status_code=400,
            detail=f"已保存的管理员账号 {target_username} 当前是只读账号，无需切换到管理员",
        )

    target_record["active_role"] = role
    if role == "readonly":
        target_record.pop("allow_writable_ack", None)
    save_odbc_cfg(target_record)
    _save_permission_check(permission)
    return {
        "ok": True,
        "role": role,
        "username": target_username,
        "permission": permission,
    }


@router.post("/config/odbc/restore-setup")
def config_restore_setup(_: dict = Depends(require_admin)):
    """恢复为初次设置状态：清除已保存的管理员账号凭据，解锁表单重新录入管理员账号与密码。"""
    raw = store.get_setting("odbc") or {}
    if not raw:
        return {"ok": True, "setup_locked": False}
    record = dict(raw)
    record["setup_locked"] = False
    record.pop("admin_username", None)
    record.pop("admin_password_enc", None)
    record.pop("allow_writable_ack", None)
    save_odbc_cfg(record)
    return {"ok": True, "setup_locked": False}


@router.post("/config/odbc/test")
def config_test_odbc(body: OdbcBody, _: dict = Depends(require_admin)):
    cfg = odbc_runtime_cfg(odbc_record_from_body(body))
    return odbc.test_connection(cfg)


@router.post("/config/odbc/databases")
def config_list_databases(body: OdbcBody, _: dict = Depends(require_admin)):
    cfg = odbc_runtime_cfg(odbc_record_from_body(body))
    try:
        return {"databases": odbc.list_databases(cfg)}
    except Exception as exc:
        raise _fail(exc)


@router.put("/config/llm")
def config_save_llm(body: LLMBody, _: dict = Depends(require_admin)):
    save_llm_cfg_record(body)
    return {"ok": True}


def save_llm_cfg_record(body: LLMBody) -> None:
    store.set_setting("llm", llm_record_from_body(body))


@router.post("/config/llm/test")
def config_test_llm(body: LLMBody, _: dict = Depends(require_admin)):
    cfg = llm_runtime_cfg(llm_record_from_body(body))
    return llm.test_llm(cfg)


@router.get("/history/settings")
def history_settings_get(_: dict = Depends(require_admin)):
    data = store.get_history_settings()
    data["history_count"] = store.count_history()
    return data


@router.put("/history/settings")
def history_settings_save(body: HistorySettingsBody, _: dict = Depends(require_admin)):
    if not (store.MIN_HISTORY_RETENTION_DAYS <= body.retention_days <= store.MAX_HISTORY_RETENTION_DAYS):
        raise HTTPException(
            status_code=400,
            detail=f"保留天数需在 {store.MIN_HISTORY_RETENTION_DAYS} ~ {store.MAX_HISTORY_RETENTION_DAYS} 之间",
        )
    data = store.save_history_settings(body.retention_days, body.record_requirement)
    data["history_count"] = store.count_history()
    return data


@router.delete("/history")
def history_clear(_: dict = Depends(require_admin)):
    return {"deleted": store.clear_history()}


# ---------------------------------------------------------------------------
# 运行日志
# ---------------------------------------------------------------------------

@router.get("/logs")
def logs_list(limit: int = 200, category: str = "", user: dict = Depends(get_current_user)):
    rows = store.list_run_logs(user, limit=limit, category=category.strip())
    return {"logs": rows, "count": len(rows)}


@router.delete("/logs")
def logs_clear(_: dict = Depends(require_admin)):
    return {"deleted": store.clear_run_logs()}


# ---------------------------------------------------------------------------
# 数据字典
# ---------------------------------------------------------------------------

@router.get("/metadata/status")
def metadata_status(_: dict = Depends(get_current_user)):
    cfg = load_odbc_cfg()
    db = metadata.source_key(cfg)
    stat = metadata.status(db, cfg.get("database", ""))
    stat["configured"] = bool(cfg.get("server") and cfg.get("database"))
    stat["server"] = cfg.get("server", "")
    return stat


@router.get("/metadata/sources")
def metadata_sources(_: dict = Depends(get_current_user)):
    cfg = load_odbc_cfg()
    current = metadata.source_key(cfg)
    sources = metadata.list_sources()
    for item in sources:
        item["is_current"] = item["key"] == current
    return {"sources": sources, "current_key": current}


@router.delete("/metadata/sources")
def metadata_source_delete(key: str, _: dict = Depends(require_admin)):
    if not key:
        raise HTTPException(status_code=400, detail="缺少账套标识")
    deleted = metadata.delete_source(key)
    if not deleted:
        raise HTTPException(status_code=404, detail="该账套字典不存在")
    return {"deleted": deleted, "key": key}


@router.post("/metadata/refresh")
def metadata_refresh(user: dict = Depends(require_admin)):
    cfg = load_odbc_cfg()
    if not cfg.get("database"):
        raise HTTPException(status_code=400, detail="请先在「系统配置」中选择数据库实体")
    run_id = store.new_run_id()
    started = time.perf_counter()
    store.add_run_log(
        run_id, user, "数据字典",
        f"开始采集账套 {cfg.get('database', '')} 的数据字典（含中文说明补全）…",
        status="running",
    )
    try:
        result = metadata.capture_metadata(cfg)
    except Exception as exc:
        store.add_run_log(
            run_id, user, "数据字典", f"数据字典采集失败：{exc}",
            status="error", elapsed_ms=_elapsed_ms(started),
        )
        raise _fail(exc)
    elapsed = _elapsed_ms(started)
    message = (
        f"数据字典采集完成：{result.get('table_count', 0)} 张表，"
        f"{result.get('column_count', 0)} 个字段"
    )
    if result.get("enrich_error"):
        message += f"；中文说明补全失败：{result['enrich_error']}"
    else:
        message += (
            f"；补全中文说明 {result.get('table_descriptions', 0)} 张表、"
            f"{result.get('column_descriptions', 0)} 个字段"
        )
    store.add_run_log(run_id, user, "数据字典", message, status="success", elapsed_ms=elapsed)
    return result


@router.get("/metadata/tables")
def metadata_tables(q: str = "", _: dict = Depends(get_current_user)):
    db = metadata.source_key(load_odbc_cfg())
    if not db:
        return {"tables": [], "count": 0}
    tables = metadata.list_tables(db, q=q)
    return {"tables": tables, "count": len(tables)}


@router.get("/metadata/tables/{table_name}")
def metadata_table_detail(table_name: str, _: dict = Depends(get_current_user)):
    db = metadata.source_key(load_odbc_cfg())
    detail = metadata.table_detail(db, table_name) if db else None
    if not detail:
        raise HTTPException(status_code=404, detail="表不存在或数据字典尚未采集")
    return detail


@router.patch("/metadata/tables/{table_name}")
def metadata_table_note(table_name: str, body: NoteBody, _: dict = Depends(require_admin)):
    db = metadata.source_key(load_odbc_cfg())
    try:
        metadata.update_table_note(db, table_name, body.note)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"ok": True}


@router.patch("/metadata/columns/{table_name}/{column_name}")
def metadata_column_note(table_name: str, column_name: str, body: NoteBody, _: dict = Depends(require_admin)):
    db = metadata.source_key(load_odbc_cfg())
    try:
        metadata.update_column_note(db, table_name, column_name, body.note)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"ok": True}


@router.post("/metadata/find-tables")
def metadata_find_tables(body: FindTablesBody, _: dict = Depends(get_current_user)):
    """按字段清单确定性匹配包含全部字段的表（不调用大模型）。"""
    cfg = load_odbc_cfg()
    db = metadata.source_key(cfg)
    if not db:
        raise HTTPException(status_code=400, detail="管理员尚未配置数据库实体")
    try:
        result = metadata.find_tables_by_fields(db, body.fields, limit=max(1, min(int(body.limit or 30), 100)))
        if isinstance(result, dict) and "database" in result:
            result["database"] = cfg.get("database", "")
        return result
    except Exception as exc:
        raise _fail(exc)


# ---------------------------------------------------------------------------
# SQL 生成 / 修复
# ---------------------------------------------------------------------------

@router.post("/sql/plan")
def sql_plan(body: GenerateBody, user: dict = Depends(get_current_user)):
    """口径确认阶段：先核对表结构并输出口径方案，用户确认后再生成 SQL。"""
    db_cfg = load_odbc_cfg()
    llm_cfg = load_llm_cfg()
    hints = [h.strip() for h in body.hints if h.strip()]
    run_id = store.new_run_id()
    started = time.perf_counter()
    store.add_run_log(run_id, user, "口径确认", "开始分析口径并核对数据字典…", status="running")
    try:
        result = sql_generator.plan_report(
            llm_cfg,
            db_cfg,
            body.requirement,
            hints or None,
            force=body.force,
            base_sql=body.base_sql,
            clarifications=body.clarifications,
        )
    except Exception as exc:
        store.add_run_log(
            run_id, user, "口径确认", f"口径分析失败：{exc}",
            status="error", elapsed_ms=_elapsed_ms(started),
        )
        raise _fail(exc)
    elapsed = _elapsed_ms(started)
    tables = result.get("tables") or result.get("schema_tables") or []
    suffix = "（命中缓存）" if result.get("cached") else ""
    if result.get("need_clarification"):
        questions = result.get("questions") or []
        message = f"日期字段待用户确认，已生成 {len(questions)} 个日期问题"
    else:
        message = f"口径方案已生成{suffix}" + (f"，涉及表：{', '.join(tables[:12])}" if tables else "")
    store.add_run_log(run_id, user, "口径确认", message, status="success", elapsed_ms=elapsed)
    return result


@router.post("/sql/generate")
def sql_generate(body: GenerateBody, user: dict = Depends(get_current_user)):
    db_cfg = load_odbc_cfg()
    llm_cfg = load_llm_cfg()
    hints = [h.strip() for h in body.hints if h.strip()]
    run_id = store.new_run_id()
    started = time.perf_counter()
    store.add_run_log(run_id, user, "SQL生成", "开始生成 SQL（选表、核对字典与校验）…", status="running")
    try:
        result = sql_generator.generate_report(
            llm_cfg,
            db_cfg,
            body.requirement,
            hints or None,
            force=body.force,
            base_sql=body.base_sql,
            plan=body.plan,
            clarifications=body.clarifications,
        )
    except Exception as exc:
        store.add_run_log(
            run_id, user, "SQL生成", f"SQL 生成失败：{exc}",
            status="error", elapsed_ms=_elapsed_ms(started),
        )
        raise _fail(exc)
    elapsed = _elapsed_ms(started)
    tables = result.get("tables") or result.get("schema_tables") or []
    suffix = "（命中缓存）" if result.get("cached") else ""
    message = f"SQL 生成完成{suffix}" + (f"，涉及表：{', '.join(tables[:12])}" if tables else "")
    store.add_run_log(run_id, user, "SQL生成", message, status="success", elapsed_ms=elapsed)
    return result


@router.post("/sql/fix")
def sql_fix(body: FixBody, user: dict = Depends(get_current_user)):
    db_cfg = load_odbc_cfg()
    llm_cfg = load_llm_cfg()
    run_id = store.new_run_id()
    started = time.perf_counter()
    store.add_run_log(run_id, user, "SQL修复", "开始修复 SQL 并核对数据字典…", status="running")
    try:
        result = sql_generator.fix_report(
            llm_cfg, db_cfg, body.requirement, body.sql, body.error, body.tables
        )
    except Exception as exc:
        store.add_run_log(
            run_id, user, "SQL修复", f"SQL 修复失败：{exc}",
            status="error", elapsed_ms=_elapsed_ms(started),
        )
        raise _fail(exc)
    elapsed = _elapsed_ms(started)
    tables = result.get("tables") or result.get("schema_tables") or []
    message = "SQL 修复完成" + (f"，涉及表：{', '.join(tables[:12])}" if tables else "")
    store.add_run_log(run_id, user, "SQL修复", message, status="success", elapsed_ms=elapsed)
    return result


# ---------------------------------------------------------------------------
# 查询执行与导出
# ---------------------------------------------------------------------------

def _cache_put(query_id: str, payload: dict) -> None:
    with _CACHE_LOCK:
        _RESULT_CACHE[query_id] = payload
        _RESULT_CACHE.move_to_end(query_id)
        while len(_RESULT_CACHE) > MAX_CACHE_ITEMS:
            _RESULT_CACHE.popitem(last=False)


def _cache_get(query_id: str) -> dict | None:
    with _CACHE_LOCK:
        item = _RESULT_CACHE.get(query_id)
        if item:
            _RESULT_CACHE.move_to_end(query_id)
        return item


def _result_warnings(requirement: str, columns: list[dict], rows: list) -> list[str]:
    """结果自检：0 行提示、名称列疑似内码、重复列名等。"""
    warnings: list[str] = []
    req = requirement or ""
    if not rows:
        warnings.append("查询返回 0 行：请核对日期范围、单据状态（已审核/未作废）、组织等过滤条件是否正确。")
        return warnings

    # 重复列名
    seen: dict[str, int] = {}
    for col in columns:
        label = str(col.get("label") or col.get("name") or "")
        seen[label] = seen.get(label, 0) + 1
    dup = [label for label, cnt in seen.items() if cnt > 1 and label]
    if dup:
        warnings.append("结果存在重复列名：" + "、".join(dup) + "，请确认是否重复输出了同一字段。")

    # 需求要“名称”，但该列样例值全是数字：疑似输出了内码
    if "名称" in req or "名字" in req:
        for idx, col in enumerate(columns):
            label = str(col.get("label") or "")
            if "名称" not in label:
                continue
            samples = [r[idx] for r in rows[:50] if idx < len(r) and r[idx] not in (None, "")]
            if not samples:
                continue
            numeric = True
            for v in samples:
                if isinstance(v, bool):
                    numeric = False
                    break
                if isinstance(v, (int, float)):
                    continue
                if isinstance(v, str) and v.strip().isdigit():
                    continue
                numeric = False
                break
            if numeric:
                warnings.append(
                    f'列「{label}」的样例值全部是数字，疑似输出的是内码而非名称，'
                    "请检查是否关联多语言表（如 T_BD_CUSTOMER_L / T_BD_MATERIAL_L）取 FNAME。"
                )
    return warnings


@router.post("/query/execute")
def query_execute(body: ExecuteBody, user: dict = Depends(get_current_user)):
    cfg = load_odbc_cfg()
    db = cfg.get("database", "")
    if not cfg.get("server") or not db:
        raise HTTPException(status_code=400, detail="管理员尚未完成数据库配置")
    max_rows = max(1, min(int(body.max_rows or 50000), 200000))
    timeout = max(5, min(int(body.timeout or 600), 1800))
    run_id = store.new_run_id()
    started = time.perf_counter()
    store.add_run_log(
        run_id, user, "查询执行",
        f"收到查询请求，SQL 长度 {len(body.sql or '')} 字符",
        status="running",
    )
    sql_text = ""
    try:
        sql_text = sql_guard.validate_script(body.sql)
        store.add_run_log(run_id, user, "查询执行", "SQL 安全校验通过", status="info")

        def progress(message: str) -> None:
            store.add_run_log(run_id, user, "查询执行", message, status="running")

        result = odbc.execute_query(
            cfg, sql_text, max_rows=max_rows, timeout=timeout, progress=progress
        )
    except sql_guard.SqlGuardError as exc:
        elapsed = _elapsed_ms(started)
        store.add_run_log(
            run_id, user, "查询执行", f"SQL 安全校验未通过：{exc}",
            status="error", elapsed_ms=elapsed,
        )
        store.add_history(user, body.requirement, body.sql, False, str(exc), elapsed, 0)
        raise _fail(exc)
    except Exception as exc:
        elapsed = _elapsed_ms(started)
        store.add_run_log(
            run_id, user, "查询执行", f"查询失败：{exc}",
            status="error", elapsed_ms=elapsed,
        )
        store.add_history(user, body.requirement, body.sql, False, str(exc), elapsed, 0)
        raise _fail(exc)

    labels = metadata.column_label_map(metadata.source_key(cfg), [c["name"] for c in result["columns"]])
    columns = [
        {"name": c["name"], "label": labels.get(c["name"]) or c["name"]}
        for c in result["columns"]
    ]
    elapsed = _elapsed_ms(started)
    done_message = f"查询完成：共 {result['row_count']} 行，耗时 {elapsed / 1000:.1f} 秒"
    if result["truncated"]:
        done_message += "，结果超过行数上限已截断"
    store.add_run_log(
        run_id, user, "查询执行", done_message, status="success", elapsed_ms=elapsed
    )
    store.add_history(
        user, body.requirement, sql_text, True, "", result["elapsed_ms"], result["row_count"]
    )
    warnings = _result_warnings(body.requirement, columns, result["rows"])
    query_id = uuid.uuid4().hex
    _cache_put(
        query_id,
        {
            "user_id": user["id"],
            "columns": columns,
            "rows": result["rows"],
            "requirement": body.requirement,
        },
    )
    return {
        "query_id": query_id,
        "columns": columns,
        "rows": result["rows"],
        "row_count": result["row_count"],
        "truncated": result["truncated"],
        "elapsed_ms": result["elapsed_ms"],
        "sql": sql_text,
        "warnings": warnings,
    }


@router.get("/export/{query_id}")
def export_result(query_id: str, format: str = "excel", user: dict = Depends(get_current_user)):
    item = _cache_get(query_id)
    if not item:
        raise HTTPException(status_code=404, detail="查询结果已过期，请重新执行查询后再导出")
    if item["user_id"] != user["id"] and user["role"] != "admin":
        raise HTTPException(status_code=403, detail="无权导出他人的查询结果")

    if format == "csv":
        content = export.to_csv(item["columns"], item["rows"])
        media_type = "text/csv; charset=utf-8"
        filename = f"报表_{query_id[:8]}.csv"
    else:
        content = export.to_excel(item["columns"], item["rows"])
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        filename = f"报表_{query_id[:8]}.xlsx"

    headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"}
    return StreamingResponse(iter([content]), media_type=media_type, headers=headers)
