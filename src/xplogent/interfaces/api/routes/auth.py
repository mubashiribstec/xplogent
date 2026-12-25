"""Signing in, people's logins and the shared key."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from xplogent.core import accounts
from xplogent.core.accounts import AccountError
from xplogent.interfaces.api import deps, throttle

router = APIRouter()

# Checking a password is slow on purpose. Two at a time, on their own threads: a flood of
# tries can't take the processor away from live calls or fill the shared thread pool.
_HASHING = ThreadPoolExecutor(max_workers=2, thread_name_prefix="xpl-password")
_MAX_WAITING = 20
_waiting = {"n": 0}


class LoginBody(BaseModel):
    username: str = Field("", max_length=200)
    password: str = Field("", max_length=1000)
    key: str = Field("", max_length=1000)


class PasswordBody(BaseModel):
    current: str = Field("", max_length=1000)
    new: str = Field("", max_length=1000)


class UserBody(BaseModel):
    username: str = Field("", max_length=200)
    name: str = Field("", max_length=200)
    role: str = "staff"
    password: str = Field("", max_length=1000)


class UserPatch(BaseModel):
    name: str | None = Field(None, max_length=200)
    role: str | None = None
    active: bool | None = None


class SharedKeyBody(BaseModel):
    on: bool


async def _slowly(fn, *args: Any) -> Any:
    if _waiting["n"] >= _MAX_WAITING:
        raise AccountError("too many people are signing in at once: try again in a moment")
    _waiting["n"] += 1
    try:
        return await asyncio.get_running_loop().run_in_executor(_HASHING, lambda: fn(*args))
    finally:
        _waiting["n"] -= 1


def _refuse(error: str, status: int = 400, wait: int = 0, code: str = "") -> JSONResponse:
    return JSONResponse({"ok": False, "error": error, **({"code": code} if code else {}),
                         **({"retry_after": wait} if wait else {})},
                        status_code=status, headers={"Retry-After": str(wait)} if wait else None)


def _who(who: accounts.Identity) -> dict[str, Any]:
    return {"kind": who.kind, "id": who.user_id, "username": who.username, "name": who.name, "role": who.role,
            "must_change": who.must_change}


# ── signing in ───────────────────────────────────────────────────────────────
@router.get("/auth/check")
async def auth_check(request: Request):
    """Public: tells the dashboard whether auth is on and whether a token is valid."""
    if not deps.auth_required():
        return {"required": False, "ok": True}
    access = deps.check_access(deps.request_token(request), deps.client_ip(request))
    if access.status == 429:
        return _refuse(access.error, 429, access.retry_after, access.code)
    return {"required": True, "ok": access.identity is not None}


@router.get("/auth/methods")
async def auth_methods() -> dict:
    """Public: which ways of signing in the login page should offer."""
    return {"logins": accounts.has_admin(), "shared_key": bool(deps.auth_token()) and accounts.shared_key_on()}


@router.post("/auth/login")
async def login(body: LoginBody, request: Request):
    """Sign in with a name and password, or with the shared key; returns a session token."""
    ip = deps.client_ip(request)
    return await (_login_with_key(body.key.strip(), ip) if body.key.strip() else _login_with_password(body, ip))


async def _login_with_key(key: str, ip: str):
    access = deps.check_access(key, ip, allow_open=False)
    if access.identity is None:
        if access.status == 429:
            return _refuse(access.error, 429, access.retry_after, access.code)
        if access.code != "key_off":
            deps.audit_event("login_failed", target="shared key", risk="medium", allowed=False,
                             detail=f"from {ip}", actor="sign-in")
            return _refuse("that key wasn't accepted", 401)
        return _refuse(access.error, 401, code=access.code)
    if access.identity.kind != "key":                  # a session token pasted as a key
        return _refuse("that key wasn't accepted", 401)
    token = accounts.key_session(key)
    deps.audit_event("login", target="shared key", detail=f"from {ip}", actor="shared key")
    return {"ok": True, "token": token, "user": _who(deps.KEY)}


async def _login_with_password(body: LoginBody, ip: str):
    username = accounts.clean_username(body.username)[:64]
    if not username or not body.password:
        return _refuse("enter your user name and password")
    wait = throttle.take_password_try(username, ip)
    if wait:
        return _refuse(f"too many wrong tries: wait {throttle.minutes(wait)}", 429, wait, "too_many")
    try:
        found = await _slowly(accounts.sign_in, username, body.password)
    except AccountError as exc:
        return _refuse(str(exc), 429, 5)
    if found is None:
        deps.audit_event("login_failed", target=username, risk="medium", allowed=False, detail=f"from {ip}",
                         actor="sign-in")
        if throttle.name_from_address.wait(f"{username}\n{ip}"):
            deps.audit_event("login_paused", target=username, risk="high", allowed=False,
                             detail=f"too many wrong tries from {ip}", actor="sign-in")
        # The same words for a wrong name and a wrong password: it doesn't say who exists.
        return _refuse("wrong user name or password", 401)
    throttle.password_was_right(username, ip)
    token, user = found
    deps.audit_event("login", target=username, detail=f"from {ip}", actor=username)
    return {"ok": True, "token": token,
            "user": {"kind": "user", **{k: user[k] for k in ("id", "username", "name", "role", "must_change")}}}


@router.get("/auth/me")
async def me() -> dict:
    """Who is signed in, and what the dashboard should suggest next."""
    return {"user": _who(deps.current()), "logins": accounts.has_admin(), "key_set": bool(deps.auth_token()),
            "shared_key": bool(deps.auth_token()) and accounts.shared_key_on()}


@router.post("/auth/logout")
async def logout() -> dict:
    who = deps.current()
    if who.session:
        accounts.end_session(who.session)
        deps.audit_event("logout", target=who.actor)
    return {"ok": True}


@router.post("/auth/password")
async def change_password(body: PasswordBody, request: Request):
    """Change your own password; signs you out everywhere else."""
    who = deps.current()
    if who.kind != "user" or who.user_id is None:
        return _refuse("sign in with your own login to change its password")
    ip = deps.client_ip(request)
    wait = throttle.take_password_try(who.username, ip)
    if wait:
        return _refuse(f"too many wrong tries: wait {throttle.minutes(wait)}", 429, wait, "too_many")
    try:
        if not await _slowly(accounts.password_ok, who.user_id, body.current):
            return _refuse("the current password is wrong")
        throttle.password_was_right(who.username, ip)
        if body.new == body.current:
            return _refuse("choose a password you haven't used here")
        await _slowly(lambda: accounts.set_password(who.user_id, body.new, must_change=False,
                                                    keep_session=who.session))
    except AccountError as exc:
        return _refuse(str(exc))
    deps.audit_event("password_change", target=who.username, risk="medium")
    return {"ok": True}


# ── people (admins; see permissions.py) ──────────────────────────────────────
@router.get("/users")
async def users() -> dict:
    return {"users": accounts.list_users(), "key_set": bool(deps.auth_token()),
            "shared_key": bool(deps.auth_token()) and accounts.shared_key_on()}


@router.post("/users")
async def user_add(body: UserBody):
    """Add a login. Without a password one is made up and shown once. The first login is
    the owner's own, so its password is kept; anyone else picks their own on first use."""
    first = not accounts.has_admin()
    password = body.password or accounts.temporary_password()
    try:
        user = await _slowly(lambda: accounts.add_user(
            body.username, password, name=body.name, role=body.role, must_change=not (first and body.password)))
    except AccountError as exc:
        return _refuse(str(exc))
    deps.audit_event("user_add", target=f"{user['username']} ({user['role']})", risk="high")
    return {"ok": True, "user": user, **({} if body.password else {"password": password})}


@router.patch("/users/{user_id}")
async def user_change(user_id: int, body: UserPatch):
    if user_id == deps.current().user_id and (body.active is False or body.role == "staff"):
        return _refuse("you can't take away your own access: ask another admin")
    try:
        user = accounts.update_user(user_id, name=body.name, role=body.role, active=body.active)
    except AccountError as exc:
        return _refuse(str(exc))
    changes = body.model_dump(exclude_none=True)
    deps.audit_event("user_change", target=f"{user['username']}: "
                     + ", ".join(f"{k}={v}" for k, v in changes.items() if k != "name"), risk="high")
    return {"ok": True, "user": user}


@router.post("/users/{user_id}/password")
async def user_reset_password(user_id: int):
    """A new temporary password, shown once; the person must change it when they sign in."""
    if user_id == deps.current().user_id:
        return _refuse("change your own password under My login")
    password = accounts.temporary_password()
    try:
        await _slowly(lambda: accounts.set_password(user_id, password, must_change=True))
    except AccountError as exc:
        return _refuse(str(exc))
    name = next((u["username"] for u in accounts.list_users() if u["id"] == user_id), "")
    deps.audit_event("user_password_reset", target=name, risk="high")
    return {"ok": True, "password": password}


@router.delete("/users/{user_id}")
async def user_remove(user_id: int):
    if user_id == deps.current().user_id:
        return _refuse("you can't remove your own login: ask another admin")
    try:
        gone = accounts.delete_user(user_id)
    except AccountError as exc:
        return _refuse(str(exc))
    deps.audit_event("user_remove", target=gone["username"], risk="high")
    return {"ok": True}


@router.post("/auth/shared-key")
async def shared_key(body: SharedKeyBody):
    """Switch the shared key on or off for the dashboard. Only from a personal admin
    login: that proves there is another way in."""
    if not body.on and deps.current().kind != "user":
        return _refuse("sign in with your own admin login first, then switch the shared key off")
    try:
        accounts.set_shared_key(body.on)
    except AccountError as exc:
        return _refuse(str(exc))
    deps.audit_event("shared_key_on" if body.on else "shared_key_off", risk="high")
    return {"ok": True, "shared_key": accounts.shared_key_on()}
