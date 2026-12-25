"""Shared pieces for the API routers: auth/origin checks, auditing, run state.

Route modules call the factories through this module (``deps.build_runtime(...)``)
rather than importing them directly, so there is exactly one place to swap them
(tests replace them here).
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from xplogent.core import accounts
from xplogent.core.accounts import Identity
from xplogent.core.config import load_config
from xplogent.interfaces.api import permissions, throttle
from xplogent.interfaces.api.security import (
    configured_hosts,
    configured_origins,
    host_allowed,
    origin_allowed,
    token_matches,
)
from xplogent.memory.store import Store
from xplogent.providers.registry import build_provider  # noqa: F401 - re-exported
from xplogent.runtime import build_runtime  # noqa: F401 - re-exported

# ── shared state ──────────────────────────────────────────────────────────────
# Fire-and-forget tasks (kept referenced so they aren't garbage-collected mid-run).
bg_tasks: set[asyncio.Task] = set()
webhook_running: set[int] = set()
WEBHOOK_MAX_BYTES = 256_000
# Args used when the server re-execs itself after an update (set by run_server).
SERVE_ARGS: list[str] = ["up"]


def spawn(coro: Any) -> asyncio.Task:
    task = asyncio.create_task(coro)
    bg_tasks.add(task)
    task.add_done_callback(bg_tasks.discard)
    return task


# ── who is asking + browser checks ────────────────────────────────────────────
# A request proves who it is from with a token in ``Authorization: Bearer``, a
# ``xpl_token`` cookie, or a ``?token=`` query param. The token is either a session (what
# the dashboard holds after a sign-in, see core/accounts.py) or the shared access key,
# ``server.auth_token`` (auto-enabled when binding to a non-local host or behind a proxy).
# The dashboard shell, the sign-in itself and the health check stay public.
_STATIC_EXT = (".js", ".css", ".svg", ".png", ".ico", ".woff", ".woff2", ".map", ".webmanifest")
# Server-to-server callbacks: no browser Origin, authenticated by the secret in the path.
WEBHOOK_PREFIXES = ("/telephony/webhook/",)
# Server-to-server requests the CRM signs with the shared CRM token (checked in the route).
CRM_SIGNED_PATHS = frozenset({"/voip/crm/dial"})


_server_cache: dict[str, Any] = {"key": None, "value": {}}


def server_settings() -> dict:
    """The ``server:`` config section, re-read only when config.yaml changes.

    The auth middleware needs it on every request; a full ``load_config()`` (YAML
    parsing, .env and secret-store reads) twice per request was the main per-request
    overhead. Keyed on the file's mtime and size, so edits apply immediately.
    """
    from xplogent.core.config import xplogent_home

    user_cfg = xplogent_home() / "config.yaml"
    try:
        st = user_cfg.stat()
        key: tuple = (str(user_cfg), st.st_mtime_ns, st.st_size)
    except OSError:
        key = (str(user_cfg), None)
    if _server_cache["key"] != key:
        _server_cache["value"] = load_config().raw.get("server", {}) or {}
        _server_cache["key"] = key
    return _server_cache["value"]


def auth_token() -> str:
    # XPLOGENT_AUTH_TOKEN (set by the Docker/systemd deployments) wins over config.
    env = os.environ.get("XPLOGENT_AUTH_TOKEN", "").strip()
    if env:
        return env
    return str(server_settings().get("auth_token") or "").strip()


def is_public(path: str, method: str) -> bool:
    if path in ("/health", "/auth/check", "/auth/methods"):
        return True
    if method == "POST" and path == "/auth/login":
        return True
    if method == "GET" and path in ("/branding", "/branding/logo"):    # shown on the login page
        return True
    if path.startswith(WEBHOOK_PREFIXES):
        return True
    if method == "POST" and path in CRM_SIGNED_PATHS:
        return True
    # Static files are public (the dashboard shell has to load before login),
    # but only where the dashboard actually serves them: /assets/* and
    # single-segment root files (favicon.ico, robots.txt). Any GET ending in
    # ".js"/".css"/... used to be public at ANY depth — the first future
    # route like /things/{id}.json would have inherited the bypass.
    return method == "GET" and (
        path == "/" or path.startswith("/assets")
        or (path.endswith(_STATIC_EXT) and path.count("/") == 1))


def request_token(request: Any) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.cookies.get("xpl_token", "") or request.query_params.get("token", "")


def browser_check(headers: Any, path: str, token: str) -> str:
    """Return an error string if a request must be refused for origin/host reasons."""
    cfg_server = server_settings()
    if not host_allowed(headers.get("host"), bool(token), configured_hosts(cfg_server)):
        return "host not allowed"
    if not origin_allowed(headers.get("origin"), headers.get("host"), path,
                          configured_origins(cfg_server)):
        return "cross-origin request refused"
    return ""


@dataclass(frozen=True)
class Access:
    """The answer for one request: who it is from, or why it is refused."""

    identity: Identity | None = None
    status: int = 200                 # 401 sign in, 403 not allowed, 429 too many wrong keys
    error: str = ""
    retry_after: int = 0
    code: str = ""


OPEN = Identity(kind="open")
KEY = Identity(kind="key")
# Who the current request is from, for the audit log.
_current: ContextVar[Identity | None] = ContextVar("xplogent_identity", default=None)


def client_ip(conn: Any) -> str:
    return conn.client.host if conn.client else ""


def auth_required() -> bool:
    return bool(auth_token()) or _logins_on()


def _damaged(exc: sqlite3.DatabaseError) -> bool:
    """The database file itself is broken (not just busy): the owner must still be able to
    get in with the shared key and restore a backup."""
    return not isinstance(exc, sqlite3.OperationalError)


def _logins_on() -> bool:
    try:
        return accounts.has_admin()
    except sqlite3.DatabaseError as exc:
        if _damaged(exc):
            return True                 # can't tell: ask for a sign-in rather than open up
        raise


def key_opens() -> bool:
    try:
        return accounts.shared_key_on()
    except sqlite3.DatabaseError as exc:
        if _damaged(exc):
            return True
        raise


def _session(token: str, key: str) -> Identity | None:
    try:
        return accounts.identify(token, key)
    except sqlite3.DatabaseError as exc:
        if _damaged(exc):
            return None
        raise


def check_access(provided: str, ip: str, *, allow_open: bool = True) -> Access:
    """Who a token belongs to. Wrong shared keys are counted per address; sessions aren't
    (they can't be guessed, and an ended one is sent again by every open tab)."""
    key = auth_token()
    if provided.startswith(accounts.SESSION_PREFIX):
        who = _session(provided, key)
        if who is not None:
            return Access(who)
    elif provided and key:
        right = token_matches(provided, key)
        wait = throttle.key_wait(ip)
        if wait and not (right and len(key) >= throttle.STRONG_KEY):
            return _too_many(wait)
        if right:
            if key_opens():
                return Access(KEY)
            return Access(status=401, code="key_off",
                          error="the shared key is switched off here: sign in with your own login")
        throttle.wrong_key(provided, ip)
    if allow_open and not key and not _logins_on():
        return Access(OPEN)
    return Access(status=401, error="unauthorized")


def _too_many(wait: int) -> Access:
    return Access(status=429, retry_after=wait, code="too_many",
                  error=f"too many wrong tries: wait {throttle.minutes(wait)}")


def allowed(access: Access, method: str, path: str) -> Access:
    """Narrow an accepted request to what this person may do."""
    who = access.identity
    if who is None:
        return access
    if who.must_change and path not in ("/auth/me", "/auth/password", "/auth/logout"):
        return Access(status=403, code="change_password", error="choose your own password first")
    if not who.is_admin and not permissions.staff_may(method, path):
        return Access(status=403, code="admin_only", error="only an admin can do this")
    return access


def set_current(who: Identity | None) -> None:
    _current.set(who)


def current() -> Identity:
    """Who the request being handled is from."""
    return _current.get() or OPEN


def ws_authorized(websocket: Any) -> bool:
    """Same rules as HTTP: right Origin/Host, plus a sign-in when one is needed."""
    path = websocket.url.path
    if browser_check(websocket.headers, path, "on" if auth_required() else ""):
        return False
    who = _ws_identity(websocket)
    if who is None or who.must_change or not (who.is_admin or permissions.staff_may_open(path)):
        return False
    set_current(who)
    return True


def _ws_identity(websocket: Any) -> Identity | None:
    provided = websocket.query_params.get("token", "") or websocket.cookies.get("xpl_token", "")
    return check_access(provided, client_ip(websocket)).identity


def ws_still_allowed(websocket: Any) -> bool:
    """Asked again for every message on a long-lived socket: a person switched off (or a
    key rotated) while their chat is open can't go on using it."""
    who = _ws_identity(websocket)
    return who is not None and (who.is_admin or permissions.staff_may_open(websocket.url.path))


def cli_token() -> str:
    """The token a command run on this server uses against its own API."""
    key = auth_token()
    if key and key_opens():
        return key
    return accounts.cli_session() if _logins_on() else ""


def audit_event(action: str, target: str = "", risk: str = "",
                allowed: bool | None = None, detail: str = "", actor: str = "") -> None:
    try:
        with Store(load_config().db_path) as store:
            store.add_audit(actor or current().actor, action, target, risk, allowed, detail)
    except Exception:  # noqa: BLE001 - auditing must never break a request
        pass
