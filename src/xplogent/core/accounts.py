"""People's own logins for the dashboard, next to the shared access key.

* A **user** has a name, a password (kept only as a salted scrypt hash) and a role:
  ``admin`` (everything) or ``staff`` (the phone agent's pages; see
  ``interfaces/api/permissions.py``).
* A **session** is what a browser holds after signing in: a random token, of which only
  the SHA-256 is stored. It ends when unused for a week, after 30 days, on sign-out, on a
  password change, and when the person is switched off or removed.
* The **shared key** (``XPLOGENT_AUTH_TOKEN`` / ``server.auth_token``) keeps working after
  the upgrade that brought logins, so nobody is locked out and the first admin can be made
  with it. An admin may then switch it off for the dashboard. It counts as switched off
  only while an active admin exists, so there is always a way in.

Every call opens the database, so a change made from the command line (or by another
request) applies to the very next request.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import time
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from xplogent.core.config import data_dir

ROLES = ("admin", "staff")
MIN_PASSWORD = 10
MAX_PASSWORD = 200
SESSION_PREFIX = "xps_"
SESSION_IDLE_S = 7 * 86400
SESSION_MAX_S = 30 * 86400
CLI_SESSION_S = 600
_SEEN_EVERY_S = 300
_USERNAME = re.compile(r"[a-z0-9][a-z0-9._@-]{1,63}")
_KEY_OFF = "auth.shared_key_off"

# scrypt cost: about 0.2 s and 16 MB a try. Verified off the event loop (see routes/auth).
_N, _R, _P = 2 ** 14, 8, 5


class AccountError(ValueError):
    """A refused change, worded for the person making it."""


@dataclass(frozen=True)
class Identity:
    """Who is making a request."""

    kind: str                         # open (no key set) | key | user | cli
    role: str = "admin"
    user_id: int | None = None
    username: str = ""
    name: str = ""
    must_change: bool = False
    session: str = ""                 # the session's stored hash, "" for the bare key

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def actor(self) -> str:
        """How the audit log names them."""
        return {"user": self.username, "key": "shared key", "cli": "command line"}.get(self.kind, "dashboard")


@contextmanager
def _db() -> Iterator[sqlite3.Connection]:
    path = data_dir() / "xplogent.db"
    conn = _open(path)
    try:
        conn.execute("SELECT 1 FROM users LIMIT 1")
        conn.execute("SELECT 1 FROM user_sessions LIMIT 1")
    except sqlite3.DatabaseError as exc:          # a new database, or one from before logins
        conn.close()
        if "no such table" not in str(exc):
            raise
        from xplogent.memory.store import Store

        Store(path).close()
        conn = _open(path)
    try:
        with conn:                                # commits, or rolls back on an exception
            yield conn
    finally:
        conn.close()


def _open(path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


# ── passwords ────────────────────────────────────────────────────────────────
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"scrypt${_N}${_R}${_P}${salt.hex()}${_scrypt(password, salt, _N, _R, _P).hex()}"


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    # NFKC: the same password typed on another keyboard or phone gives the same bytes.
    return hashlib.scrypt(unicodedata.normalize("NFKC", password).encode("utf-8"), salt=salt, n=n, r=r, p=p,
                          maxmem=256 * n * r, dklen=32)


def verify_password(password: str, stored: str) -> bool:
    try:
        kind, n, r, p, salt, want = stored.split("$")
        if kind != "scrypt" or len(password) > MAX_PASSWORD:
            return False
        return hmac.compare_digest(_scrypt(password, bytes.fromhex(salt), int(n), int(r), int(p)),
                                   bytes.fromhex(want))
    except (ValueError, TypeError):
        return False


# Checked when the name is unknown, so a wrong name takes as long as a wrong password.
_NOBODY = f"scrypt${_N}${_R}${_P}${'00' * 16}${'00' * 32}"


def check_password(password: str, username: str = "") -> None:
    """Refuse a password that is too short or is just the user name."""
    if len(password) < MIN_PASSWORD:
        raise AccountError(f"use a password of at least {MIN_PASSWORD} characters")
    if len(password) > MAX_PASSWORD:
        raise AccountError(f"use a password of at most {MAX_PASSWORD} characters")
    if username and password.strip().lower() in (username, username * 2, username + "123"):
        raise AccountError("the password can't be the user name")
    if len(set(password)) < 4:
        raise AccountError("use a password with more different characters")


def temporary_password() -> str:
    """Easy to read out or type once: no look-alike letters."""
    letters = "abcdefghjkmnpqrstuvwxyz23456789"
    return "-".join("".join(secrets.choice(letters) for _ in range(4)) for _ in range(4))


# ── users ────────────────────────────────────────────────────────────────────
def clean_username(username: str) -> str:
    return unicodedata.normalize("NFKC", str(username or "")).strip().lower()


def _public(row: sqlite3.Row) -> dict[str, Any]:
    return {"id": row["id"], "username": row["username"], "name": row["name"] or "", "role": row["role"],
            "active": bool(row["active"]), "must_change": bool(row["must_change"]),
            "created_at": row["created_at"], "last_login_at": row["last_login_at"]}


def list_users() -> list[dict[str, Any]]:
    with _db() as db:
        return [_public(r) for r in db.execute("SELECT * FROM users ORDER BY username")]


def _get(db: sqlite3.Connection, user_id: int) -> sqlite3.Row:
    row = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if row is None:
        raise AccountError("no such person")
    return row


def _admins(db: sqlite3.Connection) -> int:
    return db.execute("SELECT COUNT(*) FROM users WHERE role='admin' AND active=1").fetchone()[0]


def has_admin() -> bool:
    with _db() as db:
        return _admins(db) > 0


def add_user(username: str, password: str, *, name: str = "", role: str = "staff",
             must_change: bool = True) -> dict[str, Any]:
    username = clean_username(username)
    if not _USERNAME.fullmatch(username):
        raise AccountError("the user name needs 2 to 64 letters, digits, dots, dashes or @, "
                           "and starts with a letter or digit")
    if role not in ROLES:
        raise AccountError("the role must be admin or staff")
    check_password(password, username)
    hashed = hash_password(password)
    with _db() as db:
        db.execute("BEGIN IMMEDIATE")
        if role != "admin" and not _admins(db):
            raise AccountError("the first login must be an admin: make your own first")
        try:
            cur = db.execute(
                "INSERT INTO users (username, name, role, password_hash, must_change, active, created_at) "
                "VALUES (?,?,?,?,?,1,?)",
                (username, str(name or "").strip()[:80], role, hashed, int(must_change), time.time()))
        except sqlite3.IntegrityError:
            raise AccountError(f"there is already a login called {username}") from None
        return _public(_get(db, cur.lastrowid))


def update_user(user_id: int, *, name: str | None = None, role: str | None = None,
                active: bool | None = None) -> dict[str, Any]:
    if role is not None and role not in ROLES:
        raise AccountError("the role must be admin or staff")
    with _db() as db:
        db.execute("BEGIN IMMEDIATE")
        _get(db, user_id)
        if name is not None:
            db.execute("UPDATE users SET name=? WHERE id=?", (str(name).strip()[:80], user_id))
        if role is not None:
            db.execute("UPDATE users SET role=? WHERE id=?", (role, user_id))
        if active is not None:
            db.execute("UPDATE users SET active=? WHERE id=?", (int(active), user_id))
            if not active:
                db.execute("DELETE FROM user_sessions WHERE user_id=?", (user_id,))
        _keep_an_admin(db)
        return _public(_get(db, user_id))


def delete_user(user_id: int) -> dict[str, Any]:
    with _db() as db:
        db.execute("BEGIN IMMEDIATE")
        gone = _public(_get(db, user_id))
        db.execute("DELETE FROM users WHERE id=?", (user_id,))
        db.execute("DELETE FROM user_sessions WHERE user_id=?", (user_id,))
        if db.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
            _keep_an_admin(db)                    # removing the only person goes back to the shared key
        elif _key_off(db):
            raise AccountError("switch the shared key back on before removing the last login")
        return gone


def _keep_an_admin(db: sqlite3.Connection) -> None:
    if not _admins(db):
        raise AccountError("this is the only admin: make someone else an admin first")


def set_password(user_id: int, password: str, *, must_change: bool, keep_session: str = "") -> None:
    """Change a password and end that person's other sign-ins."""
    with _db() as db:
        username = _get(db, user_id)["username"]
    check_password(password, username)
    hashed = hash_password(password)
    with _db() as db:
        db.execute("UPDATE users SET password_hash=?, must_change=? WHERE id=?",
                   (hashed, int(must_change), user_id))
        db.execute("DELETE FROM user_sessions WHERE user_id=? AND token_hash<>?", (user_id, keep_session))


def user_named(username: str) -> dict[str, Any] | None:
    with _db() as db:
        row = db.execute("SELECT * FROM users WHERE username=?", (clean_username(username),)).fetchone()
        return _public(row) if row else None


def password_ok(user_id: int, password: str) -> bool:
    with _db() as db:
        stored = _get(db, user_id)["password_hash"]
    return verify_password(password, stored)


def sign_in(username: str, password: str) -> tuple[str, dict[str, Any]] | None:
    """``(session token, user)`` for the right name and password, else None. Slow on purpose."""
    with _db() as db:
        row = db.execute("SELECT * FROM users WHERE username=? AND active=1",
                         (clean_username(username),)).fetchone()
    if not verify_password(password, row["password_hash"] if row else _NOBODY) or row is None:
        return None
    token = _new_session("user", SESSION_MAX_S, user_id=row["id"], expect_hash=row["password_hash"])
    return (token, _public(row)) if token else None


# ── sessions ─────────────────────────────────────────────────────────────────
def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _new_session(kind: str, life: float, *, user_id: int | None = None, key_print: str = "",
                 expect_hash: str = "") -> str:
    token = SESSION_PREFIX + secrets.token_urlsafe(32)
    now = time.time()
    with _db() as db:
        db.execute("BEGIN IMMEDIATE")
        if user_id is not None:
            # Switched off, or the password changed, while the hash was being worked out.
            done = db.execute("UPDATE users SET last_login_at=? WHERE id=? AND active=1 AND password_hash=?",
                              (now, user_id, expect_hash))
            if not done.rowcount:
                return ""
        db.execute("DELETE FROM user_sessions WHERE expires_at<? OR last_seen<?", (now, now - SESSION_IDLE_S))
        db.execute("INSERT INTO user_sessions (token_hash, user_id, kind, key_print, created_at, last_seen, "
                   "expires_at) VALUES (?,?,?,?,?,?,?)",
                   (_digest(token), user_id, kind, key_print, now, now, now + life))
    return token


def key_session(key: str) -> str:
    """A session for someone who gave the right shared key (it ends if the key is rotated)."""
    return _new_session("key", SESSION_MAX_S, key_print=_digest(key))


def cli_session() -> str:
    """Ten minutes of admin access for a command run on the server itself: whoever can
    write this database already owns the install."""
    return _new_session("cli", CLI_SESSION_S)


def identify(token: str, key: str) -> Identity | None:
    """Who holds this session token; None when it is unknown, ended or expired.
    ``key`` is the current shared key ("" when none is set)."""
    if not token.startswith(SESSION_PREFIX):
        return None
    digest, now = _digest(token), time.time()
    with _db() as db:
        s = db.execute(
            "SELECT s.*, u.username, u.name, u.role, u.active, u.must_change FROM user_sessions s "
            "LEFT JOIN users u ON u.id = s.user_id WHERE s.token_hash=?", (digest,)).fetchone()
        if s is None or s["expires_at"] < now or s["last_seen"] < now - SESSION_IDLE_S:
            return None
        if s["kind"] == "user" and not s["active"]:
            return None
        if s["kind"] == "key" and (not key or s["key_print"] != _digest(key) or _key_off_now(db)):
            return None
        if now - s["last_seen"] > _SEEN_EVERY_S:
            db.execute("UPDATE user_sessions SET last_seen=? WHERE token_hash=?", (now, digest))
        if s["kind"] != "user":
            return Identity(kind=s["kind"], session=digest)
        return Identity(kind="user", role=s["role"], user_id=s["user_id"], username=s["username"],
                        name=s["name"] or "", must_change=bool(s["must_change"]), session=digest)


def end_session(session: str) -> None:
    with _db() as db:
        db.execute("DELETE FROM user_sessions WHERE token_hash=?", (session,))


# ── the shared key ───────────────────────────────────────────────────────────
def _key_off(db: sqlite3.Connection) -> bool:
    row = db.execute("SELECT value FROM meta WHERE key=?", (_KEY_OFF,)).fetchone()
    return bool(row and row[0])


def _key_off_now(db: sqlite3.Connection) -> bool:
    return _key_off(db) and _admins(db) > 0


def shared_key_on() -> bool:
    """Whether the shared key opens the dashboard. Without an active admin it always does."""
    with _db() as db:
        return not _key_off_now(db)


def set_shared_key(on: bool) -> None:
    with _db() as db:
        db.execute("BEGIN IMMEDIATE")
        if not on and not _admins(db):
            raise AccountError("make an admin login first, or nobody could get in")
        db.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (_KEY_OFF, int(not on)))
        if not on:
            db.execute("DELETE FROM user_sessions WHERE kind='key'")
