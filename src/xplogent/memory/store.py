"""SQLite persistence for sessions, messages, facts, skills, and run traces.

Embeddings are stored as JSON arrays; similarity search is done in Python
(cosine) which is plenty fast at personal scale and keeps the dependency
footprint to the standard library.

The connection is opened with ``check_same_thread=False`` and WAL mode, and all
mutations are guarded by a lock, so multiple concurrently-running agents (and
the API threadpool) can share one store safely.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT,
    summary TEXT,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER,
    role TEXT,
    content TEXT,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content TEXT,
    embedding TEXT,
    source TEXT,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS skills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE,
    description TEXT,
    body TEXT,
    embedding TEXT,
    uses INTEGER DEFAULT 0,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    goal TEXT,
    mode TEXT,
    status TEXT,
    started_at REAL,
    ended_at REAL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    agent_id TEXT,
    type TEXT,
    data TEXT,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS agent_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    sender TEXT,
    recipient TEXT,
    content TEXT,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,
    prompt TEXT,
    mode TEXT,
    spec TEXT,
    tz TEXT,
    enabled INTEGER DEFAULT 1,
    next_run REAL,
    last_run REAL,
    last_status TEXT,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT,
    title TEXT,
    hash TEXT,
    chunks INTEGER DEFAULT 0,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS doc_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id INTEGER,
    ord INTEGER,
    content TEXT,
    embedding TEXT,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost REAL,
    session_id INTEGER,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT,
    action TEXT,
    target TEXT,
    risk TEXT,
    allowed INTEGER,
    detail TEXT,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS skill_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,
    action TEXT,
    level TEXT,
    stars INTEGER,
    detail TEXT,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS triggers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,
    type TEXT,
    spec TEXT,
    prompt TEXT,
    mode TEXT,
    enabled INTEGER DEFAULT 1,
    last_fired REAL,
    last_status TEXT,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,
    phone TEXT,
    email TEXT,
    timezone TEXT,
    status TEXT DEFAULT 'new',
    notes TEXT,
    fields TEXT,
    source TEXT,
    created_at REAL
);
CREATE INDEX IF NOT EXISTS idx_contacts_phone ON contacts(phone);
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    direction TEXT,
    contact_id INTEGER,
    from_number TEXT,
    to_number TEXT,
    provider_call_id TEXT,
    status TEXT DEFAULT 'active',
    outcome TEXT,
    summary TEXT,
    cost REAL DEFAULT 0,
    started_at REAL,
    ended_at REAL
);
CREATE TABLE IF NOT EXISTS call_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    call_id INTEGER,
    speaker TEXT,
    text TEXT,
    created_at REAL
);
CREATE INDEX IF NOT EXISTS idx_call_turns_call ON call_turns(call_id);
CREATE INDEX IF NOT EXISTS idx_calls_started ON calls(started_at);
CREATE TABLE IF NOT EXISTS call_debug (
    call_id INTEGER PRIMARY KEY,
    data TEXT,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS training_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT,
    filename TEXT,
    path TEXT,
    size INTEGER DEFAULT 0,
    status TEXT DEFAULT 'queued',
    progress REAL DEFAULT 0,
    error TEXT DEFAULT '',
    transcript TEXT DEFAULT '',
    doc_id INTEGER,
    chunks INTEGER DEFAULT 0,
    options TEXT DEFAULT '{}',
    created_at REAL,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS dnc (
    phone TEXT PRIMARY KEY,
    reason TEXT,
    created_at REAL
);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(created_at);
CREATE INDEX IF NOT EXISTS idx_msgs_run ON agent_messages(run_id);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON doc_chunks(doc_id);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(created_at);
CREATE TABLE IF NOT EXISTS scheduled_callbacks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    call_id INTEGER,
    phone TEXT,
    via TEXT DEFAULT '',
    at REAL,
    spoken TEXT DEFAULT '',
    note TEXT DEFAULT '',
    brief TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',
    detail TEXT DEFAULT '',
    next_call_id INTEGER,
    created_at REAL,
    updated_at REAL
);
CREATE INDEX IF NOT EXISTS idx_callbacks_due ON scheduled_callbacks(status, at);
CREATE TABLE IF NOT EXISTS tps_cache (
    phone TEXT PRIMARY KEY,
    tps INTEGER DEFAULT 0,
    ctps INTEGER DEFAULT 0,
    checked_at REAL
);
CREATE TABLE IF NOT EXISTS campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,
    sale_id INTEGER,
    sale TEXT DEFAULT '',
    template TEXT DEFAULT '',
    line TEXT DEFAULT '',
    enabled INTEGER DEFAULT 0,
    max_concurrent INTEGER DEFAULT 2,
    calls_per_min INTEGER DEFAULT 4,
    radius_km REAL DEFAULT 15,
    retry_policy TEXT DEFAULT '',
    daily_cost_cap REAL DEFAULT 0,
    per_call_cost_cap REAL DEFAULT 0,
    max_call_seconds INTEGER DEFAULT 480,
    consent_basis TEXT DEFAULT 'applied',
    cold_signoff TEXT DEFAULT '',
    paused_reason TEXT DEFAULT '',
    created_at REAL,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS campaign_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER,
    applicant_id INTEGER,
    phone TEXT,
    name TEXT DEFAULT '',
    brief TEXT DEFAULT '',
    state TEXT DEFAULT 'queued',
    attempts INTEGER DEFAULT 0,
    next_at REAL DEFAULT 0,
    last_outcome TEXT DEFAULT '',
    last_call_id INTEGER,
    skip_reason TEXT DEFAULT '',
    created_at REAL,
    updated_at REAL,
    UNIQUE(campaign_id, applicant_id)
);
CREATE INDEX IF NOT EXISTS idx_items_due ON campaign_items(campaign_id, state, next_at);
-- What the calling limits need to remember about a deleted call (erased after 8 days).
CREATE TABLE IF NOT EXISTS deleted_calls (
    id INTEGER PRIMARY KEY,
    to_number TEXT DEFAULT '',
    campaign_id INTEGER,
    campaign_item_id INTEGER,
    applicant_id INTEGER,
    test INTEGER DEFAULT 0,
    transport TEXT DEFAULT '',
    cost REAL DEFAULT 0,
    started_at REAL
);
CREATE TABLE IF NOT EXISTS campaign_uploads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER,
    filename TEXT DEFAULT '',
    added INTEGER DEFAULT 0,
    requeued INTEGER DEFAULT 0,
    duplicates INTEGER DEFAULT 0,
    invalid INTEGER DEFAULT 0,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    name TEXT DEFAULT '',
    role TEXT NOT NULL DEFAULT 'staff',
    password_hash TEXT NOT NULL,
    must_change INTEGER DEFAULT 0,
    active INTEGER DEFAULT 1,
    created_at REAL,
    last_login_at REAL
);
CREATE TABLE IF NOT EXISTS user_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER,
    kind TEXT NOT NULL,
    key_print TEXT DEFAULT '',
    created_at REAL,
    last_seen REAL,
    expires_at REAL
);
"""


# Columns added after the initial schema (applied idempotently by Store._migrate).
_MIGRATIONS = [
    ("facts", "embed_model", "TEXT DEFAULT ''"),
    ("skills", "embed_model", "TEXT DEFAULT ''"),
    ("skills", "successes", "INTEGER DEFAULT 0"),
    ("skills", "failures", "INTEGER DEFAULT 0"),
    ("skills", "last_used", "REAL"),
    ("skills", "tools", "TEXT DEFAULT ''"),     # JSON list of required tools
    ("skills", "trigger", "TEXT DEFAULT ''"),   # when to use this skill
    ("skills", "source", "TEXT DEFAULT ''"),    # learned | installed | pack id
    ("calls", "test", "INTEGER DEFAULT 0"),     # test calls: not counted, no contact updates
    ("campaigns", "source", "TEXT DEFAULT 'crm'"),     # crm (a vacancy's CRM candidates) | upload (a list)
    ("campaigns", "script", "TEXT DEFAULT ''"),        # upload campaigns: the owner's outreach script
    ("campaigns", "transfer_to", "TEXT DEFAULT ''"),   # who an interested person is put through to
    ("campaigns", "agent_name", "TEXT DEFAULT ''"),    # what [Your Name] becomes in the script
    ("campaigns", "opening", "TEXT DEFAULT ''"),       # the first line ("Good {time_of_day}, may I speak with…")
    ("campaigns", "max_sentences", "INTEGER DEFAULT 0"),
    ("campaigns", "faq", "TEXT DEFAULT '[]'"),          # the campaign's own questions and answers
    ("campaign_items", "upload_id", "INTEGER"),         # which upload added it (campaign_uploads)
    ("documents", "content", "TEXT DEFAULT ''"),        # the text as written (chunks overlap; '' = older)   # 0 = no cap (short replies, follow the script)
    ("scheduled_callbacks", "who", "TEXT DEFAULT 'ai'"),   # ai (dialled for us) | recruiter (a person dials)
    ("scheduled_callbacks", "name", "TEXT DEFAULT ''"),
    ("scheduled_callbacks", "due_at", "REAL"),            # the agreed time, kept while a retry waits
    ("calls", "caller_name", "TEXT DEFAULT ''"),  # CDR: who it was (record, CRM, or the name they gave)
    ("calls", "end_reason", "TEXT DEFAULT ''"),   # CDR: how it ended (caller hung up, agent ended, no answer…)
    ("calls", "transport", "TEXT DEFAULT ''"),  # telnyx | sip | browser
    ("calls", "line", "TEXT DEFAULT ''"),       # SIP line: trunk | extension ('' otherwise)
    ("calls", "recording", "TEXT DEFAULT ''"),  # path of the call's WAV (voip.recording)
    ("calls", "original_called_number", "TEXT DEFAULT ''"),   # number the caller dialled (SIP Diversion)
    ("calls", "via_queue", "INTEGER DEFAULT 0"),               # reached the AI through a PBX queue
    ("calls", "diversion_reason", "TEXT DEFAULT ''"),
    ("calls", "queue_wait_s", "INTEGER"),                      # seconds waited in the queue, if the PBX said
    ("calls", "crm_status", "TEXT DEFAULT ''"),     # sending | retrying | sent | failed | skipped
    ("calls", "crm_detail", "TEXT DEFAULT ''"),
    ("calls", "crm_payload", "TEXT DEFAULT ''"),    # exactly what was sent, for Resend
    ("calls", "demo", "INTEGER DEFAULT 0"),         # sample data for demos: never counted, never sent
    ("calls", "brief", "TEXT DEFAULT ''"),          # JSON call brief: applicant, vacancy, campaign (CRM v2)
    ("calls", "crm_attempts", "INTEGER DEFAULT 0"),  # CRM outbox: tries so far (crm.outbox_tick)
    ("calls", "crm_next_at", "REAL DEFAULT 0"),      # next try / in-flight lease end
]
# Stored in the database (PRAGMA user_version): changes whenever the schema text or
# the migration list changes, so existing databases get upgraded automatically.
SCHEMA_VERSION = zlib.crc32((_SCHEMA + repr(_MIGRATIONS) + "fts1").encode()) & 0x7FFFFFFF


@dataclass
class Fact:
    id: int
    content: str
    embedding: list[float]
    source: str
    created_at: float
    embed_model: str = ""


def skill_level(uses: int, successes: int, failures: int) -> tuple[str, int]:
    """Map usage + outcomes to a (label, stars 1-3) proficiency level."""
    total = successes + failures
    rate = (successes / total) if total else 1.0
    if uses >= 8 and rate >= 0.7:
        return "expert", 3
    if uses >= 3 and rate >= 0.4:
        return "proficient", 2
    return "novice", 1


@dataclass
class SkillRow:
    id: int
    name: str
    description: str
    body: str
    embedding: list[float]
    uses: int
    successes: int = 0
    failures: int = 0
    last_used: float | None = None
    embed_model: str = ""
    tools: list[str] = field(default_factory=list)
    trigger: str = ""
    source: str = ""

    @property
    def level(self) -> str:
        return skill_level(self.uses, self.successes, self.failures)[0]

    @property
    def stars(self) -> int:
        return skill_level(self.uses, self.successes, self.failures)[1]


# The CDR's derived columns: talk time, and whether a person (not a machine) answered.
_CDR_DURATION = "MAX(0, CAST(ROUND(COALESCE(c.ended_at, c.started_at) - c.started_at) AS INTEGER))"
CDR_UNANSWERED = ("no_answer", "busy", "number_unobtainable", "voicemail", "failed")
_CDR_ANSWERED = ("(CASE WHEN COALESCE(c.outcome, '') IN (" + ", ".join(f"'{o}'" for o in CDR_UNANSWERED)
                 + ") THEN 0 ELSE 1 END)")


def _cdr_row(r: dict[str, Any]) -> dict[str, Any]:
    """One CDR row: the call, plus who / which job / which campaign from its brief."""
    try:
        brief = json.loads(r.pop("brief") or "{}") or {}
    except ValueError:
        brief = {}
    cand = brief.get("candidate") or {}
    sale = brief.get("sale") or {}
    outbound = str(r.get("direction") or "").lower() != "inbound"
    r["number"] = r["to_number"] if outbound else r["from_number"]
    r["name"] = r.get("caller_name") or r.get("contact_name") or cand.get("name") or cand.get("first_name") or ""
    r["job"] = sale.get("job_title") or cand.get("job_title") or ""
    r["campaign_id"] = brief.get("campaign_id")
    r["applicant_id"] = brief.get("applicant_id")
    r["line_label"] = ("PBX extension" if r.get("line") == "extension" else "SIP trunk" if r.get("transport") == "sip"
                       else "Telnyx" if r.get("transport") == "telnyx" else "Browser test" if r.get("transport") == "browser"
                       else (r.get("transport") or ""))
    r["recording"] = bool(r.get("recording"))
    r["answered"] = bool(r.get("answered"))
    return r


def _without_payload(call: dict[str, Any]) -> dict[str, Any]:
    call.pop("crm_payload", None)       # large, and only Resend needs it (get_crm_payload)
    if "brief" in call:
        try:
            call["brief"] = json.loads(call["brief"]) if call["brief"] else None
        except ValueError:
            call["brief"] = None
    return call


# Words that say nothing about what a question is about.
_FILLER = frozenset("""a about am an and any are as at be been but by can could did do does for from get give go got
had has have he her him his how i if in is it its just like me much my need no not of on one or our please she should so
some tell than that the their them then there these they this to too up us want was we were what when where which who
whose why will with would yes you your s t m re ve ll d""".split())


def _stem(word: str) -> str:
    """A rough stem for matching word beginnings: nights → night, paid stays paid."""
    for end in ("ing", "ies", "es", "ed", "s"):
        if word.endswith(end) and len(word) - len(end) >= 4:
            return word[: -len(end)]
    return word


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.conn = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._fts = False
        with self._lock:
            # Request handlers open a Store per call; re-running the schema script,
            # migrations and FTS setup every time was most of that cost. The database
            # records which schema it has, so this only runs when the schema changed.
            if self.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
                self._fts = bool(self.conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='doc_chunks_fts'").fetchone())
                if self._fts:
                    self._backfill_fts()  # heal an index emptied/never filled
                return
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.executescript(_SCHEMA)
            self.conn.commit()
            self._migrate()
            self._init_fts()
            self.conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            self.conn.commit()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _migrate(self) -> None:
        """Add columns introduced after the initial schema (idempotent)."""
        def cols(table: str) -> set[str]:
            return {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}

        for table, col, ddl in _MIGRATIONS:
            if col not in cols(table):
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
        self.conn.commit()

    def _init_fts(self) -> None:
        """Best-effort full-text index over message + document content (FTS5)."""
        try:
            self.conn.executescript(
                "CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5("
                "content, session_id UNINDEXED, role UNINDEXED);"
                "CREATE VIRTUAL TABLE IF NOT EXISTS doc_chunks_fts USING fts5("
                "content, doc_id UNINDEXED);"
            )
            self.conn.commit()
            self._fts = True
        except sqlite3.OperationalError:
            self._fts = False
            return
        self._backfill_fts()

    def _backfill_fts(self) -> None:
        """Fill an FTS index that is empty while its source table is not
        (content that predates FTS, or an index lost/rebuilt since)."""
        try:
            have = self.conn.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0]
            if not have and self.conn.execute(
                    "SELECT COUNT(*) FROM messages").fetchone()[0]:
                self.conn.execute(
                    "INSERT INTO messages_fts (rowid, content, session_id, role) "
                    "SELECT id, content, session_id, role FROM messages"
                )
                self.conn.commit()
            have = self.conn.execute("SELECT COUNT(*) FROM doc_chunks_fts").fetchone()[0]
            if not have and self.conn.execute(
                    "SELECT COUNT(*) FROM doc_chunks").fetchone()[0]:
                self.conn.execute(
                    "INSERT INTO doc_chunks_fts (rowid, content, doc_id) "
                    "SELECT id, content, doc_id FROM doc_chunks"
                )
                self.conn.commit()
        except sqlite3.OperationalError:
            pass  # one of the FTS tables is absent; search falls back gracefully

    def _write(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

    def _query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    # -- sessions --------------------------------------------------------------
    def session_exists(self, session_id: int) -> bool:
        return bool(self._query("SELECT 1 FROM sessions WHERE id=?", (session_id,)))

    def create_session(self, title: str = "") -> int:
        cur = self._write(
            "INSERT INTO sessions (title, summary, created_at) VALUES (?,?,?)",
            (title, "", time.time()),
        )
        return int(cur.lastrowid)

    def set_session_summary(self, session_id: int, summary: str) -> None:
        self._write("UPDATE sessions SET summary=? WHERE id=?", (summary, session_id))

    def set_session_title(self, session_id: int, title: str) -> None:
        """Set the title only if it's still the default, so it reads as the first message."""
        self._write(
            "UPDATE sessions SET title=? WHERE id=? "
            "AND (title IS NULL OR title='' OR title='chat')",
            (title, session_id),
        )

    def rename_session(self, session_id: int, title: str) -> None:
        """Force-set a session title (user rename)."""
        self._write("UPDATE sessions SET title=? WHERE id=?", (title, session_id))

    def list_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT s.*, (SELECT COUNT(*) FROM messages m WHERE m.session_id=s.id) AS message_count "
            "FROM sessions s ORDER BY created_at DESC LIMIT ?", (limit,)
        )
        return [dict(r) for r in rows]

    def delete_session(self, session_id: int) -> None:
        self._write("DELETE FROM messages WHERE session_id=?", (session_id,))
        self._write("DELETE FROM sessions WHERE id=?", (session_id,))
        if self._fts:
            self._write("DELETE FROM messages_fts WHERE session_id=?", (session_id,))

    # -- messages --------------------------------------------------------------
    def add_message(self, session_id: int, role: str, content: str) -> None:
        cur = self._write(
            "INSERT INTO messages (session_id, role, content, created_at) VALUES (?,?,?,?)",
            (session_id, role, content, time.time()),
        )
        if self._fts:
            self._write(
                "INSERT INTO messages_fts (rowid, content, session_id, role) VALUES (?,?,?,?)",
                (int(cur.lastrowid), content, session_id, role),
            )

    def session_messages(self, session_id: int) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT role, content, created_at FROM messages WHERE session_id=? ORDER BY id",
            (session_id,),
        )
        return [dict(r) for r in rows]

    def delete_last_turns(self, session_id: int, n: int = 1) -> int:
        """Remove the last ``n`` user→assistant exchanges from a session.

        A turn starts at a user message; everything from the n-th-from-last user
        message onward (its assistant reply and anything after) is deleted, along
        with the matching FTS rows. Returns the number of messages removed.
        """
        n = max(1, n)
        user_ids = [r["id"] for r in self._query(
            "SELECT id FROM messages WHERE session_id=? AND role='user' ORDER BY id",
            (session_id,))]
        if not user_ids:
            return 0
        cutoff = user_ids[-n] if n <= len(user_ids) else user_ids[0]
        ids = [r["id"] for r in self._query(
            "SELECT id FROM messages WHERE session_id=? AND id>=?", (session_id, cutoff))]
        self._write("DELETE FROM messages WHERE session_id=? AND id>=?", (session_id, cutoff))
        if self._fts:
            for mid in ids:
                self._write("DELETE FROM messages_fts WHERE rowid=?", (mid,))
        return len(ids)

    def search_messages(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        """Full-text ranked search (FTS5) with a LIKE fallback when unavailable."""
        if self._fts and query.strip():
            # Require each term (quoted, AND-ed); bm25 ranks best matches first (lower=better).
            terms = [t for t in query.replace('"', " ").split() if t]
            match = " ".join(f'"{t}"' for t in terms)
            if not match:
                match = '"' + query.strip() + '"'
            try:
                rows = self._query(
                    "SELECT session_id, role, content FROM messages_fts "
                    "WHERE messages_fts MATCH ? ORDER BY bm25(messages_fts) LIMIT ?",
                    (match, limit),
                )
                return [dict(r) for r in rows]
            except sqlite3.OperationalError:
                pass  # malformed query → fall back to LIKE
        rows = self._query(
            "SELECT session_id, role, content FROM messages WHERE content LIKE ? "
            "ORDER BY id DESC LIMIT ?",
            (f"%{query}%", limit),
        )
        return [dict(r) for r in rows]

    # -- facts -----------------------------------------------------------------
    def add_fact(self, content: str, embedding: list[float], source: str = "",
                 embed_model: str = "") -> int:
        cur = self._write(
            "INSERT INTO facts (content, embedding, source, created_at, embed_model) "
            "VALUES (?,?,?,?,?)",
            (content, json.dumps(embedding), source, time.time(), embed_model),
        )
        return int(cur.lastrowid)

    def all_facts(self) -> list[Fact]:
        rows = self._query("SELECT * FROM facts")
        return [
            Fact(r["id"], r["content"], json.loads(r["embedding"] or "[]"),
                 r["source"], r["created_at"], r["embed_model"] if "embed_model" in r.keys() else "")
            for r in rows
        ]

    def delete_fact(self, fact_id: int) -> None:
        self._write("DELETE FROM facts WHERE id=?", (fact_id,))

    # -- skills ----------------------------------------------------------------
    def upsert_skill(self, name: str, description: str, body: str,
                     embedding: list[float], embed_model: str = "",
                     tools: list[str] | None = None, trigger: str = "",
                     source: str = "") -> None:
        self._write(
            "INSERT INTO skills (name, description, body, embedding, uses, created_at, "
            "embed_model, tools, trigger, source) VALUES (?,?,?,?,0,?,?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET description=excluded.description, "
            "body=excluded.body, embedding=excluded.embedding, embed_model=excluded.embed_model, "
            "tools=excluded.tools, trigger=excluded.trigger, source=excluded.source",
            (name, description, body, json.dumps(embedding), time.time(), embed_model,
             json.dumps(tools or []), trigger, source),
        )

    def all_skills(self) -> list[SkillRow]:
        out = []
        for row in self._query("SELECT * FROM skills"):
            r = dict(row)
            out.append(SkillRow(
                r["id"], r["name"], r["description"], r["body"],
                json.loads(r.get("embedding") or "[]"), r["uses"],
                successes=r.get("successes", 0) or 0, failures=r.get("failures", 0) or 0,
                last_used=r.get("last_used"), embed_model=r.get("embed_model") or "",
                tools=json.loads(r.get("tools") or "[]"),
                trigger=r.get("trigger") or "", source=r.get("source") or "",
            ))
        return out

    def increment_skill_use(self, name: str) -> None:
        self._write("UPDATE skills SET uses = uses + 1 WHERE name=?", (name,))

    def record_skill_outcome(self, name: str, success: bool) -> None:
        col = "successes" if success else "failures"
        self._write(
            f"UPDATE skills SET {col} = {col} + 1, last_used=? WHERE name=?",
            (time.time(), name),
        )

    def delete_skill(self, name: str) -> None:
        self._write("DELETE FROM skills WHERE name=?", (name,))

    def skill_exists(self, name: str) -> bool:
        return bool(self._query("SELECT 1 FROM skills WHERE name=?", (name,)))

    # -- skill activity history ------------------------------------------------
    def add_skill_event(self, name: str, action: str, level: str = "",
                        stars: int = 0, detail: str = "") -> None:
        self._write(
            "INSERT INTO skill_events (name, action, level, stars, detail, created_at) "
            "VALUES (?,?,?,?,?,?)", (name, action, level, stars, detail, time.time()))

    def skill_events(self, limit: int = 50) -> list[dict[str, Any]]:
        return [dict(r) for r in self._query(
            "SELECT name, action, level, stars, detail, created_at FROM skill_events "
            "ORDER BY id DESC LIMIT ?", (limit,))]

    # -- runs / events / agent messages (monitoring) ---------------------------
    def create_run(self, run_id: str, goal: str, mode: str) -> None:
        self._write(
            "INSERT OR REPLACE INTO runs (id, goal, mode, status, started_at, ended_at) "
            "VALUES (?,?,?,?,?,?)",
            (run_id, goal, mode, "running", time.time(), None),
        )

    def finish_run(self, run_id: str, status: str = "done") -> None:
        self._write(
            "UPDATE runs SET status=?, ended_at=? WHERE id=?",
            (status, time.time(), run_id),
        )

    def list_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        return [dict(r) for r in self._query(
            "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (limit,)
        )]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        rows = self._query("SELECT * FROM runs WHERE id=?", (run_id,))
        return dict(rows[0]) if rows else None

    def add_event(self, run_id: str, agent_id: str, type_: str, data: dict[str, Any]) -> None:
        self.add_events([(run_id, agent_id, type_, data)])

    def add_events(self, events: list[tuple[str, str, str, dict[str, Any]]]) -> None:
        """Insert many monitor events in one transaction (one commit, not one per token)."""
        if not events:
            return
        now = time.time()
        with self._lock:
            self.conn.executemany(
                "INSERT INTO events (run_id, agent_id, type, data, created_at) VALUES (?,?,?,?,?)",
                [(r, a, t, json.dumps(d, default=str), now) for r, a, t, d in events])
            self.conn.commit()

    def prune_events(self, max_age_days: float = 30.0) -> int:
        """Drop monitor events older than ``max_age_days`` (the table grows per token)."""
        cur = self._write("DELETE FROM events WHERE created_at < ?",
                          (time.time() - max_age_days * 86400,))
        return int(cur.rowcount or 0)

    def run_events(self, run_id: str, limit: int = 2000) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT agent_id, type, data, created_at FROM events WHERE run_id=? "
            "ORDER BY id LIMIT ?",
            (run_id, limit),
        )
        out = []
        for r in rows:
            out.append({
                "agent_id": r["agent_id"], "type": r["type"],
                "data": json.loads(r["data"] or "{}"), "created_at": r["created_at"],
            })
        return out

    def add_agent_message(self, run_id: str, sender: str, recipient: str | None,
                          content: str) -> None:
        self._write(
            "INSERT INTO agent_messages (run_id, sender, recipient, content, created_at) "
            "VALUES (?,?,?,?,?)",
            (run_id, sender, recipient, content, time.time()),
        )

    def list_agent_messages(self, run_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        if run_id:
            rows = self._query(
                "SELECT * FROM agent_messages WHERE run_id=? ORDER BY id DESC LIMIT ?",
                (run_id, limit),
            )
        else:
            rows = self._query(
                "SELECT * FROM agent_messages ORDER BY id DESC LIMIT ?", (limit,)
            )
        return [dict(r) for r in rows]

    # -- schedules (recurring / timed agent jobs) ------------------------------
    def add_schedule(self, name: str, prompt: str, mode: str, spec: str,
                     tz: str, next_run: float) -> int:
        cur = self._write(
            "INSERT INTO schedules (name, prompt, mode, spec, tz, enabled, "
            "next_run, last_run, last_status, created_at) VALUES (?,?,?,?,?,1,?,?,?,?)",
            (name, prompt, mode, spec, tz, next_run, None, None, time.time()),
        )
        return int(cur.lastrowid)

    def list_schedules(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._query(
            "SELECT * FROM schedules ORDER BY id DESC")]

    def get_schedule(self, schedule_id: int) -> dict[str, Any] | None:
        rows = self._query("SELECT * FROM schedules WHERE id=?", (schedule_id,))
        return dict(rows[0]) if rows else None

    def due_schedules(self, now: float) -> list[dict[str, Any]]:
        return [dict(r) for r in self._query(
            "SELECT * FROM schedules WHERE enabled=1 AND next_run IS NOT NULL "
            "AND next_run<=? ORDER BY next_run", (now,))]

    def set_schedule_run(self, schedule_id: int, last_run: float | None,
                         last_status: str, next_run: float | None) -> None:
        self._write(
            "UPDATE schedules SET last_run=?, last_status=?, next_run=? WHERE id=?",
            (last_run, last_status, next_run, schedule_id),
        )

    def set_schedule_next(self, schedule_id: int, next_run: float | None) -> None:
        self._write("UPDATE schedules SET next_run=? WHERE id=?", (next_run, schedule_id))

    def set_schedule_enabled(self, schedule_id: int, enabled: bool) -> None:
        self._write("UPDATE schedules SET enabled=? WHERE id=?",
                    (1 if enabled else 0, schedule_id))

    def delete_schedule(self, schedule_id: int) -> None:
        self._write("DELETE FROM schedules WHERE id=?", (schedule_id,))

    # -- documents (RAG) -------------------------------------------------------
    def doc_exists(self, content_hash: str) -> int | None:
        rows = self._query("SELECT id FROM documents WHERE hash=?", (content_hash,))
        return int(rows[0]["id"]) if rows else None

    def add_document(self, source: str, title: str, content_hash: str, content: str = "") -> int:
        cur = self._write(
            "INSERT INTO documents (source, title, hash, content, chunks, created_at) VALUES (?,?,?,?,0,?)",
            (source, title, content_hash, content, time.time()),
        )
        return int(cur.lastrowid)

    def add_chunk(self, doc_id: int, ord_: int, content: str, embedding: list[float]) -> None:
        cur = self._write(
            "INSERT INTO doc_chunks (doc_id, ord, content, embedding, created_at) VALUES (?,?,?,?,?)",
            (doc_id, ord_, content, json.dumps(embedding), time.time()),
        )
        if self._fts:
            self._write("INSERT INTO doc_chunks_fts (rowid, content, doc_id) VALUES (?,?,?)",
                        (int(cur.lastrowid), content, doc_id))
        self._write("UPDATE documents SET chunks = chunks + 1 WHERE id=?", (doc_id,))
        self._bump_chunks()

    def _bump_chunks(self) -> None:
        self._write("INSERT INTO meta (key, value) VALUES ('chunks', 1) "
                    "ON CONFLICT(key) DO UPDATE SET value = value + 1")

    def chunks_signature(self) -> tuple[int, int, int]:
        """Changes whenever document chunks or their vectors change (any process).

        Lets the in-memory search index know when to rebuild without re-reading
        every vector on every query.
        """
        with self._lock:
            ver = self.conn.execute("SELECT value FROM meta WHERE key='chunks'").fetchone()
            count, max_id = self.conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM doc_chunks").fetchone()
        return (int(ver[0]) if ver else 0, int(count), int(max_id))

    def delete_stale_documents(self, source: str, keep_hash: str) -> int:
        """Drop earlier versions of the document at ``source`` (any hash other
        than ``keep_hash``) so re-ingesting an edited file replaces it instead
        of leaving the stale text searchable next to the new."""
        rows = self._query("SELECT id FROM documents WHERE source=? AND hash<>?",
                           (source, keep_hash))
        for r in rows:
            self.delete_document(r["id"])
        return len(rows)

    def list_documents(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._query(
            "SELECT d.id, d.source, d.title, d.chunks, d.created_at, "
            "(SELECT COALESCE(SUM(LENGTH(c.content)), 0) FROM doc_chunks c WHERE c.doc_id=d.id) AS size, "
            "(SELECT SUBSTR(c.content, 1, 160) FROM doc_chunks c WHERE c.doc_id=d.id ORDER BY c.ord, c.id LIMIT 1) "
            "AS preview FROM documents d ORDER BY d.id DESC")]

    def all_chunks(self) -> list[dict[str, Any]]:
        rows = self._query("SELECT id, doc_id, content, embedding FROM doc_chunks")
        return [{"id": r["id"], "doc_id": r["doc_id"], "content": r["content"],
                 "embedding": json.loads(r["embedding"] or "[]")} for r in rows]

    def chunks_missing_embeddings(self, limit: int = 64) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT id, content FROM doc_chunks WHERE embedding IS NULL OR embedding IN ('', '[]') "
            "ORDER BY id LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    def set_chunk_embedding(self, chunk_id: int, embedding: list[float]) -> None:
        self._write("UPDATE doc_chunks SET embedding=? WHERE id=?",
                    (json.dumps(embedding), chunk_id))
        self._bump_chunks()

    def search_chunks_fts(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        """Pieces with most of the question's words, best first. People ask whole sentences
        ("when do I get paid for nights?"): the little words are ignored and one word may miss."""
        if not (self._fts and query.strip()):
            return []
        words = re.findall(r"\w+", query.lower())
        terms = list(dict.fromkeys(_stem(w) for w in words if w not in _FILLER)) or list(dict.fromkeys(words))
        if not terms:
            return []
        try:
            rows = self._query(
                "SELECT rowid AS id, doc_id, content FROM doc_chunks_fts "
                "WHERE doc_chunks_fts MATCH ? ORDER BY bm25(doc_chunks_fts) LIMIT ?",
                (" OR ".join(f'"{t}"*' for t in terms), limit * 10))
        except sqlite3.OperationalError:
            return []
        need = -(-len(terms) * 3 // 5)                 # 1 of 1, 2 of 2 or 3, 3 of 4 or 5…
        out = []
        for r in rows:
            found = set(re.findall(r"\w+", r["content"].lower()))
            if sum(any(w.startswith(t) for w in found) for t in terms) >= need:
                out.append(dict(r))
        return out[:limit]

    def doc_title(self, doc_id: int) -> str:
        rows = self._query("SELECT source, title FROM documents WHERE id=?", (doc_id,))
        if not rows:
            return ""
        return rows[0]["title"] or rows[0]["source"] or f"doc {doc_id}"

    def get_document(self, doc_id: int) -> dict[str, Any] | None:
        """A document: its text as written (``content``, "" for older ones) and its chunks in order."""
        rows = self._query("SELECT id, source, title, hash, content, chunks, created_at FROM documents WHERE id=?",
                           (doc_id,))
        if not rows:
            return None
        d = dict(rows[0])
        d["content"] = d.get("content") or ""
        d["pieces"] = [r["content"] for r in self._query(
            "SELECT content FROM doc_chunks WHERE doc_id=? ORDER BY ord, id", (doc_id,))]
        return d

    def replace_document(self, doc_id: int, title: str, digest: str,
                         pieces: list[str], vectors: list[list[float]], content: str = "") -> None:
        """New text for a document (an edit): its chunks are replaced and re-indexed."""
        self._write("DELETE FROM doc_chunks WHERE doc_id=?", (doc_id,))
        if self._fts:
            self._write("DELETE FROM doc_chunks_fts WHERE doc_id=?", (doc_id,))
        self._write("UPDATE documents SET title=?, hash=?, content=?, chunks=0 WHERE id=?",
                    (title, digest, content, doc_id))
        for i, piece in enumerate(pieces):
            self.add_chunk(doc_id, i, piece, vectors[i] if i < len(vectors) else [])
        self._bump_chunks()

    def delete_document(self, doc_id: int) -> None:
        self._write("DELETE FROM doc_chunks WHERE doc_id=?", (doc_id,))
        self._write("DELETE FROM documents WHERE id=?", (doc_id,))
        if self._fts:
            self._write("DELETE FROM doc_chunks_fts WHERE doc_id=?", (doc_id,))
        # A training item keeps its upload, but no longer links to a document that is gone.
        self._write("UPDATE training_items SET doc_id=NULL, chunks=0 WHERE doc_id=?", (doc_id,))
        self._bump_chunks()

    # -- usage accounting (analytics) ------------------------------------------
    def add_usage(self, model: str, input_tokens: int, output_tokens: int,
                  cost: float, session_id: int | None) -> None:
        self._write(
            "INSERT INTO usage (model, input_tokens, output_tokens, cost, session_id, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (model, input_tokens, output_tokens, cost, session_id, time.time()),
        )

    def usage_rows(self, since: float = 0.0) -> list[dict[str, Any]]:
        return [dict(r) for r in self._query(
            "SELECT model, input_tokens, output_tokens, cost, created_at FROM usage "
            "WHERE created_at>=? ORDER BY created_at", (since,))]

    # -- audit log -------------------------------------------------------------
    def add_audit(self, actor: str, action: str, target: str = "", risk: str = "",
                  allowed: bool | None = None, detail: str = "") -> None:
        self._write(
            "INSERT INTO audit (actor, action, target, risk, allowed, detail, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (actor, action, target, risk,
             None if allowed is None else int(allowed), detail, time.time()))

    def audit_rows(self, limit: int = 200, action: str = "", risk: str = "") -> list[dict[str, Any]]:
        sql = "SELECT actor, action, target, risk, allowed, detail, created_at FROM audit"
        clauses, params = [], []
        if action:
            clauses.append("action=?")
            params.append(action)
        if risk:
            clauses.append("risk=?")
            params.append(risk)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return [dict(r) for r in self._query(sql, tuple(params))]

    # -- proactive triggers ----------------------------------------------------
    def add_trigger(self, name: str, type_: str, spec: str, prompt: str,
                    mode: str = "agent") -> int:
        cur = self._write(
            "INSERT INTO triggers (name, type, spec, prompt, mode, enabled, created_at) "
            "VALUES (?,?,?,?,?,1,?)", (name, type_, spec, prompt, mode, time.time()))
        return int(cur.lastrowid)

    def list_triggers(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._query("SELECT * FROM triggers ORDER BY id DESC")]

    def get_trigger(self, trigger_id: int) -> dict[str, Any] | None:
        rows = self._query("SELECT * FROM triggers WHERE id=?", (trigger_id,))
        return dict(rows[0]) if rows else None

    def get_trigger_by_token(self, token: str) -> dict[str, Any] | None:
        rows = self._query("SELECT * FROM triggers WHERE type='webhook' AND spec=?", (token,))
        return dict(rows[0]) if rows else None

    def set_trigger_fired(self, trigger_id: int, status: str) -> None:
        self._write("UPDATE triggers SET last_fired=?, last_status=? WHERE id=?",
                    (time.time(), status, trigger_id))

    def toggle_trigger(self, trigger_id: int) -> None:
        self._write("UPDATE triggers SET enabled = 1 - enabled WHERE id=?", (trigger_id,))

    def delete_trigger(self, trigger_id: int) -> None:
        self._write("DELETE FROM triggers WHERE id=?", (trigger_id,))

    # -- voip: contacts, calls, transcripts, do-not-call ------------------------
    @staticmethod
    def normalize_phone(phone: str) -> str:
        """Keep digits (and a leading +) so caller IDs match imported numbers."""
        phone = (phone or "").strip()
        digits = "".join(c for c in phone if c.isdigit())
        return ("+" + digits) if phone.startswith("+") else digits

    def add_contact(self, name: str, phone: str, email: str = "", timezone: str = "",
                    notes: str = "", fields: dict | None = None, source: str = "") -> int:
        cur = self._write(
            "INSERT INTO contacts (name, phone, email, timezone, notes, fields, source, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (name, self.normalize_phone(phone), email, timezone, notes,
             json.dumps(fields or {}), source, time.time()))
        return int(cur.lastrowid)

    def list_contacts(self, limit: int = 500, q: str = "") -> list[dict[str, Any]]:
        if q:
            like = f"%{q}%"
            rows = self._query(
                "SELECT * FROM contacts WHERE name LIKE ? OR phone LIKE ? OR email LIKE ? "
                "ORDER BY id DESC LIMIT ?", (like, like, like, limit))
        else:
            rows = self._query("SELECT * FROM contacts ORDER BY id DESC LIMIT ?", (limit,))
        out = []
        for r in rows:
            d = dict(r)
            d["fields"] = json.loads(d.get("fields") or "{}")
            out.append(d)
        return out

    @staticmethod
    def _phone_match(stored: str, key: str) -> bool:
        """Suffix match on digit keys: a 7–9 digit key matches the stored number
        whose digits END with it (and vice versa). Plain equality could never
        hit for short keys, so DNC/contact lookups silently failed for them."""
        sk = Store.phone_key(stored)
        return bool(sk) and (sk.endswith(key) or key.endswith(sk))

    def recent_calls_for_number(self, phone: str, *, limit: int = 3, days: float = 90) -> list[dict[str, Any]]:
        """Our own finished calls with this customer number (they called us, or we called them),
        newest first: test, demo and still-active calls are left out."""
        key = self.phone_key(phone)
        if len(key) < 7:
            return []
        since = time.time() - days * 86400
        out: list[dict[str, Any]] = []
        rows = self._query(
            "SELECT id, direction, from_number, to_number, outcome, summary, started_at FROM calls "
            "WHERE status <> 'active' AND COALESCE(test, 0) = 0 AND COALESCE(demo, 0) = 0 "
            "AND started_at >= ? ORDER BY id DESC LIMIT 2000", (since,))
        for r in rows:
            outbound = str(r["direction"] or "").lower().startswith("out")
            if self._phone_match(r["to_number"] if outbound else r["from_number"], key):
                out.append(dict(r))
                if len(out) >= limit:
                    break
        return out

    def find_contact_by_phone(self, phone: str) -> dict[str, Any] | None:
        # Match on the last 10 digits so +1-555... and 555... both hit. Too-short input
        # ("123", a withheld caller ID) must not match whichever contact ends that way.
        key = self.phone_key(phone)
        if len(key) < 7:
            return None
        # No LIKE pre-filter: a stored "+1 (212) 555-0100" does not END with the
        # digit key, so SQL would never hand the row to the matcher.
        for r in self._query("SELECT * FROM contacts ORDER BY id DESC"):
            if not self._phone_match(r["phone"], key):
                continue
            d = dict(r)
            d["fields"] = json.loads(d.get("fields") or "{}")
            return d
        return None

    def get_contact(self, contact_id: int) -> dict[str, Any] | None:
        rows = self._query("SELECT * FROM contacts WHERE id=?", (contact_id,))
        if not rows:
            return None
        d = dict(rows[0])
        d["fields"] = json.loads(d.get("fields") or "{}")
        return d

    def count_contacts(self) -> int:
        return int(self._query("SELECT COUNT(*) FROM contacts")[0][0])

    def delete_contact(self, contact_id: int) -> None:
        self._write("DELETE FROM contacts WHERE id=?", (contact_id,))

    def update_contact_status(self, contact_id: int, status: str, notes: str = "") -> None:
        self._write("UPDATE contacts SET status=?, notes=CASE WHEN ?<>'' THEN ? ELSE notes END "
                    "WHERE id=?", (status, notes, notes, contact_id))

    def start_call(self, direction: str, from_number: str, to_number: str,
                   provider_call_id: str = "", contact_id: int | None = None, *,
                   test: bool = False, transport: str = "", line: str = "",
                   original_called_number: str = "", via_queue: bool = False,
                   diversion_reason: str = "", queue_wait_s: int | None = None) -> int:
        cur = self._write(
            "INSERT INTO calls (direction, contact_id, from_number, to_number, provider_call_id, "
            "status, started_at, test, transport, line, original_called_number, via_queue, "
            "diversion_reason, queue_wait_s) VALUES (?,?,?,?,?,'active',?,?,?,?,?,?,?,?)",
            (direction, contact_id, from_number, to_number, provider_call_id, time.time(),
             int(test), transport, line, original_called_number, int(via_queue),
             diversion_reason, queue_wait_s))
        return int(cur.lastrowid)

    # -- exact-time callbacks the AI itself will make (voip/callbacks.py) --------------
    def add_scheduled_callback(self, call_id: int, phone: str, at: float, *, via: str = "",
                               spoken: str = "", note: str = "", brief: dict[str, Any] | None = None,
                               who: str = "ai", name: str = "") -> int:
        now = time.time()
        # One pending callback per number: a newer agreement replaces the older one.
        self._write("UPDATE scheduled_callbacks SET status='replaced', updated_at=? "
                    "WHERE phone=? AND status='pending'", (now, phone))
        cur = self._write(
            "INSERT INTO scheduled_callbacks (call_id, phone, via, at, spoken, note, brief, status, who, name, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,'pending',?,?,?,?)",
            (call_id, phone, via, at, spoken, note, json.dumps(brief or {}, default=str),
             "recruiter" if who == "recruiter" else "ai", name[:120], now, now))
        return int(cur.lastrowid)

    def due_callbacks(self, now: float, limit: int = 10) -> list[dict[str, Any]]:
        # Only the AI's own callbacks: one booked for a recruiter is dialled by a person, never by us.
        rows = self._query("SELECT * FROM scheduled_callbacks WHERE status='pending' AND at<=? "
                           "AND COALESCE(who, 'ai')='ai' ORDER BY at LIMIT ?", (now, limit))
        return [self._callback_row(r) for r in rows]

    def list_callbacks(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._query("SELECT * FROM scheduled_callbacks ORDER BY CASE status WHEN 'pending' THEN 0 "
                           "ELSE 1 END, at DESC LIMIT ?", (limit,))
        return [self._callback_row(r) for r in rows]

    def set_callback_status(self, callback_id: int, status: str, detail: str = "",
                            next_call_id: int | None = None) -> None:
        self._write("UPDATE scheduled_callbacks SET status=?, detail=?, next_call_id=COALESCE(?, next_call_id), "
                    "updated_at=? WHERE id=?", (status, detail[:300], next_call_id, time.time(), callback_id))

    def reschedule_callback(self, callback_id: int, at: float, retry: bool = False) -> None:
        """Move a callback. ``retry``: the same agreed time, tried again later (its lateness
        still counts from the agreed time); otherwise a new time."""
        if retry:
            self._write("UPDATE scheduled_callbacks SET due_at=COALESCE(due_at, at), at=?, updated_at=? WHERE id=?",
                        (at, time.time(), callback_id))
        else:
            self._write("UPDATE scheduled_callbacks SET at=?, due_at=NULL, updated_at=? WHERE id=?",
                        (at, time.time(), callback_id))

    @staticmethod
    def _callback_row(row: Any) -> dict[str, Any]:
        d = dict(row)
        try:
            d["brief"] = json.loads(d.get("brief") or "{}")
        except ValueError:
            d["brief"] = {}
        return d

    def spend_since(self, since: float) -> float:
        """Estimated cost of calls (test calls included, demo data not) started since ``since``."""
        row = self._query("SELECT COALESCE(SUM(cost), 0) FROM calls WHERE started_at>=? AND demo=0", (since,))
        return round(float(row[0][0] or 0) + float(self._deleted("SUM(cost)", "1=1", since)), 4)

    def count_test_calls_since(self, since: float) -> int:
        """Test calls on a phone line (browser test calls don't dial anyone)."""
        rows = self._query("SELECT COUNT(*) FROM calls WHERE test=1 AND started_at>=? AND transport<>'browser'",
                           (since,))
        return int(rows[0][0]) + self._deleted("COUNT(*)", "test=1 AND transport<>'browser'", since)

    # -- TPS screening cache (voip/compliance.py) ---------------------------------------
    def tps_cached(self, phone: str, since: float) -> dict[str, Any] | None:
        rows = self._query("SELECT tps, ctps, checked_at FROM tps_cache WHERE phone=? AND checked_at>=?",
                           (phone, since))
        return {"tps": bool(rows[0][0]), "ctps": bool(rows[0][1]), "checked_at": rows[0][2]} if rows else None

    def tps_store(self, phone: str, tps: bool, ctps: bool) -> None:
        self._write("INSERT OR REPLACE INTO tps_cache (phone, tps, ctps, checked_at) VALUES (?,?,?,?)",
                    (phone, int(tps), int(ctps), time.time()))

    # -- campaigns (voip/dialler.py) -----------------------------------------------------
    _CAMPAIGN_JSON = ("sale", "retry_policy", "cold_signoff", "faq")
    _CAMPAIGN_FIELDS = ("name", "sale_id", "sale", "template", "line", "enabled", "max_concurrent",
                        "calls_per_min", "radius_km", "retry_policy", "daily_cost_cap", "per_call_cost_cap",
                        "max_call_seconds", "consent_basis", "cold_signoff", "paused_reason",
                        "source", "script", "transfer_to", "agent_name", "opening", "max_sentences", "faq")

    def _campaign_row(self, row: Any) -> dict[str, Any]:
        d = dict(row)
        for key in self._CAMPAIGN_JSON:
            empty = "[]" if key == "faq" else "{}"
            try:
                d[key] = json.loads(d.get(key) or empty)
            except ValueError:
                d[key] = json.loads(empty)
        d["enabled"] = bool(d.get("enabled"))
        return d

    def create_campaign(self, fields: dict[str, Any]) -> int:
        now = time.time()
        cols = [k for k in self._CAMPAIGN_FIELDS if k in fields]
        vals = [json.dumps(fields[k]) if k in self._CAMPAIGN_JSON else fields[k] for k in cols]
        cur = self._write(f"INSERT INTO campaigns ({', '.join(cols)}, created_at, updated_at) "
                          f"VALUES ({', '.join('?' * len(cols))}, ?, ?)", (*vals, now, now))
        return int(cur.lastrowid)

    def update_campaign(self, campaign_id: int, fields: dict[str, Any]) -> None:
        cols = [k for k in self._CAMPAIGN_FIELDS if k in fields]
        if not cols:
            return
        vals = [json.dumps(fields[k]) if k in self._CAMPAIGN_JSON else fields[k] for k in cols]
        self._write(f"UPDATE campaigns SET {', '.join(c + '=?' for c in cols)}, updated_at=? WHERE id=?",
                    (*vals, time.time(), campaign_id))

    def get_campaign(self, campaign_id: int) -> dict[str, Any] | None:
        rows = self._query("SELECT * FROM campaigns WHERE id=?", (campaign_id,))
        return self._campaign_row(rows[0]) if rows else None

    def delete_campaign(self, campaign_id: int) -> str:
        """Delete a campaign, its list and its upload history; its call records stay. "" when done,
        else why not. Checked and deleted under one lock, so a call can't start in between."""
        with self._lock:
            row = self.conn.execute("SELECT enabled FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
            if row is None:
                return "no such campaign"
            if row[0]:
                return "switch the campaign off first"
            ph = ",".join("?" * len(self.LIVE_ITEM_STATES))
            if self.conn.execute(f"SELECT COUNT(*) FROM campaign_items WHERE campaign_id=? AND state IN ({ph})",
                                 (campaign_id, *self.LIVE_ITEM_STATES)).fetchone()[0]:
                return "someone is being called right now: try again when the call has ended"
            for table, col in (("campaign_items", "campaign_id"), ("campaign_uploads", "campaign_id"),
                               ("campaigns", "id")):
                self.conn.execute(f"DELETE FROM {table} WHERE {col}=?", (campaign_id,))
            self.conn.commit()
        return ""

    def list_campaigns(self) -> list[dict[str, Any]]:
        return [self._campaign_row(r) for r in self._query("SELECT * FROM campaigns ORDER BY id DESC")]

    def add_campaign_items(self, campaign_id: int, items: list[dict[str, Any]]) -> int:
        """Queue candidates (an applicant already in the campaign is ignored)."""
        now = time.time()
        rows = [(campaign_id, it["applicant_id"], it["phone"], it.get("name", ""),
                 json.dumps(it.get("brief") or {}, default=str), it.get("upload_id"), now, now) for it in items]
        with self._lock:                                  # one transaction, not one commit per row
            before = self.conn.total_changes
            self.conn.executemany(
                "INSERT OR IGNORE INTO campaign_items (campaign_id, applicant_id, phone, name, brief, upload_id, "
                "state, next_at, created_at, updated_at) VALUES (?,?,?,?,?,?,'queued',0,?,?)", rows)
            self.conn.commit()
            return self.conn.total_changes - before

    @staticmethod
    def _item_row(row: Any) -> dict[str, Any]:
        d = dict(row)
        try:
            d["brief"] = json.loads(d.get("brief") or "{}")
        except ValueError:
            d["brief"] = {}
        return d

    def due_items(self, campaign_id: int, now: float, limit: int) -> list[dict[str, Any]]:
        rows = self._query("SELECT * FROM campaign_items WHERE campaign_id=? AND state IN ('queued','retry_wait') "
                           "AND next_at<=? ORDER BY next_at, id LIMIT ?", (campaign_id, now, limit))
        return [self._item_row(r) for r in rows]

    def waiting_callbacks(self) -> list[dict[str, Any]]:
        """People in any campaign, on or off, who were promised a call back at a set time."""
        return [self._item_row(r) for r in self._query(
            "SELECT * FROM campaign_items WHERE last_outcome='callback' AND state IN ('queued','retry_wait') "
            "AND next_at>0")]

    def campaign_phones(self, campaign_id: int) -> set[str]:
        """Every number already in this campaign (an upload adds no number twice)."""
        return {str(r[0]) for r in self._query("SELECT phone FROM campaign_items WHERE campaign_id=?", (campaign_id,))}

    def item_dials_since(self, item_id: int, since: float) -> int:
        """Dials of this campaign item since ``since`` (unanswered dials are logged as calls too)."""
        rows = self._query("SELECT COUNT(*) FROM calls WHERE started_at>=? AND json_extract("
                           "CASE WHEN json_valid(brief) THEN brief ELSE '{}' END, '$.campaign_item_id')=?",
                           (since, int(item_id)))
        return int(rows[0][0]) + self._deleted("COUNT(*)", "campaign_item_id=?", since, int(item_id))

    def campaign_dials_to_number_since(self, phone: str, since: float) -> int:
        """Campaign dials (any campaign) to this number since ``since``: the daily cap is per
        person, so the same number in two lists isn't rung twice as often."""
        rows = self._query("SELECT COUNT(*) FROM calls WHERE test=0 AND started_at>=? AND to_number=? "
                           "AND json_extract(CASE WHEN json_valid(brief) THEN brief ELSE '{}' END, "
                           "'$.campaign_item_id') IS NOT NULL", (since, phone))
        return int(rows[0][0]) + self._deleted(
            "COUNT(*)", "test=0 AND campaign_item_id IS NOT NULL AND to_number=?", since, phone)

    def _deleted(self, what: str, where: str, since: float, *args: Any) -> Any:
        """The same count over calls whose records were deleted: deleting history must not let
        anyone be rung more often, or let a campaign spend more, than the limits allow."""
        rows = self._query(f"SELECT {what} FROM deleted_calls WHERE started_at>=? AND {where}", (since, *args))
        return rows[0][0] or 0

    # -- uploads and list entries -------------------------------------------------------
    LIVE_ITEM_STATES = ("dialling", "in_call")

    def add_upload(self, campaign_id: int, filename: str) -> int:
        cur = self._write("INSERT INTO campaign_uploads (campaign_id, filename, created_at) VALUES (?,?,?)",
                          (campaign_id, filename[:200], time.time()))
        return int(cur.lastrowid)

    def finish_upload(self, upload_id: int, added: int, requeued: int, duplicates: int, invalid: int) -> None:
        self._write("UPDATE campaign_uploads SET added=?, requeued=?, duplicates=?, invalid=? WHERE id=?",
                    (added, requeued, duplicates, invalid, upload_id))

    def list_uploads(self, campaign_id: int) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT u.*, (SELECT COUNT(*) FROM campaign_items i WHERE i.upload_id=u.id) AS on_list "
            "FROM campaign_uploads u WHERE u.campaign_id=? ORDER BY u.id DESC", (campaign_id,))
        return [dict(r) for r in rows]

    def delete_upload(self, campaign_id: int, upload_id: int) -> dict[str, int]:
        """Remove an upload and the list entries it added (an entry in a call right now stays)."""
        with self._lock:
            kept = self.conn.execute(
                f"SELECT COUNT(*) FROM campaign_items WHERE campaign_id=? AND upload_id=? AND state IN "
                f"({','.join('?' * len(self.LIVE_ITEM_STATES))})",
                (campaign_id, upload_id, *self.LIVE_ITEM_STATES)).fetchone()[0]
            cur = self.conn.execute(
                f"DELETE FROM campaign_items WHERE campaign_id=? AND upload_id=? AND state NOT IN "
                f"({','.join('?' * len(self.LIVE_ITEM_STATES))})",
                (campaign_id, upload_id, *self.LIVE_ITEM_STATES))
            removed = cur.rowcount
            self.conn.execute("DELETE FROM campaign_uploads WHERE id=? AND campaign_id=?", (upload_id, campaign_id))
            self.conn.commit()
        return {"removed": removed, "kept_live": int(kept)}

    def delete_item(self, campaign_id: int, item_id: int) -> str:
        """"" when removed, else why not."""
        item = self.get_item(item_id)
        if item is None or int(item["campaign_id"]) != int(campaign_id):
            return "no such entry on this campaign"
        if item["state"] in self.LIVE_ITEM_STATES:
            return "this person is being called right now: try again when the call ends"
        self._write("DELETE FROM campaign_items WHERE id=?", (item_id,))
        return ""

    def clear_items(self, campaign_id: int) -> dict[str, int]:
        """Empty a campaign's list (entries in a call right now stay) and its upload history."""
        with self._lock:
            ph = ",".join("?" * len(self.LIVE_ITEM_STATES))
            kept = self.conn.execute(f"SELECT COUNT(*) FROM campaign_items WHERE campaign_id=? AND state IN ({ph})",
                                     (campaign_id, *self.LIVE_ITEM_STATES)).fetchone()[0]
            removed = self.conn.execute(f"DELETE FROM campaign_items WHERE campaign_id=? AND state NOT IN ({ph})",
                                        (campaign_id, *self.LIVE_ITEM_STATES)).rowcount
            self.conn.execute("DELETE FROM campaign_uploads WHERE campaign_id=?", (campaign_id,))
            self.conn.commit()
        return {"removed": removed, "kept_live": int(kept)}

    def items_by_phone(self, campaign_id: int) -> dict[str, dict[str, Any]]:
        rows = self._query("SELECT * FROM campaign_items WHERE campaign_id=?", (campaign_id,))
        return {str(r["phone"]): self._item_row(r) for r in rows}

    def requeue_item(self, item_id: int, name: str, brief: dict[str, Any], upload_id: int | None) -> None:
        """Put an entry back in the queue as new (an owner's "call again" upload)."""
        self._write("UPDATE campaign_items SET state='queued', attempts=0, next_at=0, skip_reason='', "
                    "last_outcome='', name=?, brief=?, upload_id=COALESCE(?, upload_id), updated_at=? WHERE id=?",
                    (name, json.dumps(brief, default=str), upload_id, time.time(), item_id))

    def get_item(self, item_id: int) -> dict[str, Any] | None:
        rows = self._query("SELECT * FROM campaign_items WHERE id=?", (item_id,))
        return self._item_row(rows[0]) if rows else None

    def update_item(self, item_id: int, fields: dict[str, Any]) -> None:
        allowed = ("state", "attempts", "next_at", "last_outcome", "last_call_id", "skip_reason", "brief")
        cols = [k for k in allowed if k in fields]
        vals = [json.dumps(fields[k], default=str) if k == "brief" else fields[k] for k in cols]
        self._write(f"UPDATE campaign_items SET {', '.join(c + '=?' for c in cols)}, updated_at=? WHERE id=?",
                    (*vals, time.time(), item_id))

    def list_items(self, campaign_id: int, limit: int = 200) -> list[dict[str, Any]]:
        rows = self._query("SELECT * FROM campaign_items WHERE campaign_id=? ORDER BY updated_at DESC LIMIT ?",
                           (campaign_id, limit))
        return [self._item_row(r) for r in rows]

    def stale_items(self, before: float) -> list[dict[str, Any]]:
        rows = self._query("SELECT * FROM campaign_items WHERE state IN ('dialling','in_call') AND updated_at<?",
                           (before,))
        return [self._item_row(r) for r in rows]

    def item_counts(self, campaign_id: int) -> dict[str, int]:
        counts = {r[0]: int(r[1]) for r in self._query(
            "SELECT state, COUNT(*) FROM campaign_items WHERE campaign_id=? GROUP BY state", (campaign_id,))}
        for r in self._query("SELECT last_outcome, COUNT(*) FROM campaign_items WHERE campaign_id=? "
                             "AND last_outcome<>'' GROUP BY last_outcome", (campaign_id,)):
            counts[f"outcome:{r[0]}"] = int(r[1])
        return counts

    def ai_attempts_since(self, applicant_id: int, since: float) -> int:
        """Campaign calls placed to this applicant since ``since``, across all campaigns."""
        rows = self._query("SELECT COUNT(*) FROM calls WHERE test=0 AND started_at>=? "
                           "AND json_extract(CASE WHEN json_valid(brief) THEN brief ELSE '{}' END, '$.applicant_id')=? "
                           "AND json_extract(CASE WHEN json_valid(brief) THEN brief ELSE '{}' END, '$.campaign_id') IS NOT NULL", (since, applicant_id))
        return int(rows[0][0]) + self._deleted(
            "COUNT(*)", "test=0 AND campaign_id IS NOT NULL AND applicant_id=?", since, applicant_id)

    def campaign_spend_since(self, campaign_id: int, since: float) -> float:
        rows = self._query("SELECT COALESCE(SUM(cost), 0) FROM calls WHERE test=0 AND started_at>=? "
                           "AND json_extract(CASE WHEN json_valid(brief) THEN brief ELSE '{}' END, '$.campaign_id')=?", (since, campaign_id))
        gone = self._deleted("SUM(cost)", "test=0 AND campaign_id=?", since, campaign_id)
        return round(float(rows[0][0] or 0) + float(gone), 4)

    def campaign_calls_since(self, campaign_id: int, since: float) -> int:
        rows = self._query("SELECT COUNT(*) FROM calls WHERE started_at>=? "
                           "AND json_extract(CASE WHEN json_valid(brief) THEN brief ELSE '{}' END, '$.campaign_id')=?", (since, campaign_id))
        return int(rows[0][0])

    def set_call_brief(self, call_id: int, brief: dict[str, Any]) -> None:
        self._write("UPDATE calls SET brief=? WHERE id=?", (json.dumps(brief, default=str), call_id))

    def add_call_turn(self, call_id: int, speaker: str, text: str) -> None:
        self._write("INSERT INTO call_turns (call_id, speaker, text, created_at) VALUES (?,?,?,?)",
                    (call_id, speaker, text, time.time()))

    def end_call(self, call_id: int, outcome: str = "", summary: str = "",
                 cost: float = 0.0, status: str = "ended") -> None:
        self._write("UPDATE calls SET status=?, outcome=?, summary=?, cost=?, ended_at=? WHERE id=?",
                    (status, outcome, summary, cost, time.time(), call_id))

    def recover_interrupted_calls(self, live_ids: set[int] | frozenset[int] = frozenset()) -> list[int]:
        """Calls still marked active with no live session (the server stopped mid-call):
        close them as ``interrupted`` and return their ids."""
        ids = [int(r[0]) for r in self._query("SELECT id FROM calls WHERE status='active'")
               if int(r[0]) not in live_ids]
        for call_id in ids:
            row = self._query("SELECT started_at FROM calls WHERE id=?", (call_id,))[0]
            last = self._query("SELECT MAX(created_at) FROM call_turns WHERE call_id=?", (call_id,))[0][0]
            ended = float(last or row[0] or time.time())
            self._write("UPDATE calls SET status='ended', outcome='interrupted', ended_at=?, "
                        "summary=CASE WHEN COALESCE(summary,'')='' THEN ? ELSE summary END WHERE id=?",
                        (ended, "The call was cut off: the server stopped during the call.", call_id))
        return ids

    def save_call_debug(self, call_id: int, data: dict[str, Any]) -> None:
        self._write("INSERT OR REPLACE INTO call_debug (call_id, data, created_at) VALUES (?,?,?)",
                    (call_id, json.dumps(data, default=str), time.time()))

    def get_call_debug(self, call_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT data FROM call_debug WHERE call_id=?", (call_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def prune_call_debug(self, older_than_days: float) -> int:
        """Drop debug traces older than the recordings' retention (0 = keep)."""
        if older_than_days <= 0:
            return 0
        cur = self._write("DELETE FROM call_debug WHERE created_at < ?",
                          (time.time() - older_than_days * 86400,))
        return cur.rowcount

    def set_call_recording(self, call_id: int, path: str) -> None:
        self._write("UPDATE calls SET recording=? WHERE id=?", (path, call_id))

    def list_calls(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT c.*, ct.name AS contact_name FROM calls c "
            "LEFT JOIN contacts ct ON ct.id = c.contact_id ORDER BY c.id DESC LIMIT ?", (limit,))
        return [_without_payload(dict(r)) for r in rows]

    def set_call_cdr(self, call_id: int, *, caller_name: str | None = None, end_reason: str | None = None) -> None:
        """The CDR's own fields (only those given)."""
        if caller_name is not None:
            self._write("UPDATE calls SET caller_name=? WHERE id=?", (caller_name[:120], call_id))
        if end_reason is not None:
            self._write("UPDATE calls SET end_reason=? WHERE id=?", (end_reason[:200], call_id))

    def search_calls(self, *, q: str = "", direction: str = "", outcome: str = "", line: str = "",
                     answered: str = "", date_from: float | None = None, date_to: float | None = None,
                     campaign_id: int | None = None, include_test: bool = False, include_demo: bool = False,
                     transcripts: bool = False, sort: str = "newest", limit: int = 50,
                     offset: int = 0) -> dict[str, Any]:
        """The CDR report: every AI call (inbound and outbound) matching the filters, newest first,
        a page of rows plus totals over all matches."""
        where, args = self._cdr_where(q=q, direction=direction, outcome=outcome, line=line, answered=answered,
                                      date_from=date_from, date_to=date_to, campaign_id=campaign_id,
                                      include_test=include_test, include_demo=include_demo, transcripts=transcripts)
        order = {"newest": "c.started_at DESC, c.id DESC", "oldest": "c.started_at ASC, c.id ASC",
                 "longest": f"{_CDR_DURATION} DESC, c.id DESC", "cost": "c.cost DESC, c.id DESC"}.get(sort)
        order = order or "c.started_at DESC, c.id DESC"
        base = f"FROM calls c LEFT JOIN contacts ct ON ct.id = c.contact_id WHERE {where}"
        tot = self._query(
            f"SELECT COUNT(*) AS calls, SUM({_CDR_ANSWERED}) AS answered, "
            "SUM(c.direction = 'inbound') AS inbound, SUM(c.direction <> 'inbound') AS outbound, "
            f"SUM(CASE WHEN {_CDR_ANSWERED} THEN {_CDR_DURATION} ELSE 0 END) AS talk_s, "
            f"COALESCE(SUM(c.cost), 0) AS cost {base}", tuple(args))[0]
        rows = self._query(
            f"SELECT c.id, c.direction, c.from_number, c.to_number, c.status, c.outcome, c.summary, c.cost, "
            f"c.started_at, c.ended_at, c.transport, c.line, c.test, c.demo, c.via_queue, c.crm_status, "
            f"c.crm_detail, c.recording, c.caller_name, c.end_reason, c.brief, ct.name AS contact_name, "
            f"{_CDR_DURATION} AS duration_s, {_CDR_ANSWERED} AS answered {base} ORDER BY {order} LIMIT ? OFFSET ?",
            (*args, max(1, min(int(limit), 1000)), max(0, int(offset))))
        totals = {k: (tot[k] or 0) for k in ("calls", "answered", "inbound", "outbound", "talk_s", "cost")}
        totals["cost"] = round(float(totals["cost"]), 4)
        return {"rows": [_cdr_row(dict(r)) for r in rows], "total": int(totals["calls"]), "totals": totals}

    def cdr_outcomes(self) -> list[str]:
        """Every outcome seen, for the report's filter."""
        return [r[0] for r in self._query(
            "SELECT DISTINCT outcome FROM calls WHERE COALESCE(outcome, '') <> '' ORDER BY outcome")]

    def _cdr_where(self, *, q: str, direction: str, outcome: str, line: str, answered: str,
                   date_from: float | None, date_to: float | None, campaign_id: int | None,
                   include_test: bool, include_demo: bool, transcripts: bool) -> tuple[str, list[Any]]:
        where, args = ["1=1"], []
        if not include_test:
            where.append("COALESCE(c.test, 0) = 0")
        if not include_demo:
            where.append("COALESCE(c.demo, 0) = 0")
        if direction in ("inbound", "outbound"):
            where.append("c.direction = 'inbound'" if direction == "inbound" else "c.direction <> 'inbound'")
        if outcome:
            where.append("c.outcome = ?")
            args.append(outcome)
        if line == "extension":
            where.append("c.line = 'extension'")
        elif line == "sip":
            where.append("c.transport = 'sip' AND COALESCE(c.line, '') <> 'extension'")
        elif line in ("telnyx", "browser"):
            where.append("c.transport = ?")
            args.append(line)
        if answered in ("yes", "no"):
            where.append(f"{_CDR_ANSWERED} = {1 if answered == 'yes' else 0}")
        if date_from is not None:
            where.append("c.started_at >= ?")
            args.append(float(date_from))
        if date_to is not None:
            where.append("c.started_at < ?")
            args.append(float(date_to))
        if campaign_id:
            # Calls without a brief store "": json_extract would fail on them.
            where.append("(CASE WHEN json_valid(c.brief) THEN json_extract(c.brief, '$.campaign_id') END) = ?")
            args.append(int(campaign_id))
        text = " ".join((q or "").split())[:100]
        if text:
            like = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            fields = ["c.from_number", "c.to_number", "c.caller_name", "ct.name", "c.outcome", "c.summary",
                      "c.end_reason", "c.brief"]
            ors = [f"{f} LIKE ? ESCAPE '\\'" for f in fields]
            args += [like] * len(fields)
            digits = "".join(ch for ch in text if ch.isdigit())
            if len(digits) >= 4 and len(digits) >= len(text.replace(" ", "").replace("+", "")) - 2:
                # A number however it was typed: "07700 900123" finds "+447700900123".
                tail = "%" + digits.lstrip("0")[-9:] + "%"
                ors += ["REPLACE(REPLACE(c.from_number, ' ', ''), '-', '') LIKE ?",
                        "REPLACE(REPLACE(c.to_number, ' ', ''), '-', '') LIKE ?"]
                args += [tail, tail]
            if text.isdigit() and len(text) <= 9:
                ors.append("c.id = ?")
                args.append(int(text))
            if transcripts:
                ors.append("EXISTS (SELECT 1 FROM call_turns t WHERE t.call_id = c.id AND t.text LIKE ? ESCAPE '\\')")
                args.append(like)
            where.append("(" + " OR ".join(ors) + ")")
        return " AND ".join(where), args

    def count_calls(self, include_demo: bool = False) -> int:
        where = "" if include_demo else " WHERE demo=0"
        return int(self._query("SELECT COUNT(*) FROM calls" + where)[0][0])

    def add_demo_call(self, call: dict[str, Any], turns: list[tuple[str, str]],
                      debug: dict[str, Any] | None = None) -> int:
        """Sample call for demos (demo=1): straight into the table, no telephony, no CRM."""
        cur = self._write(
            "INSERT INTO calls (direction, from_number, to_number, status, outcome, summary, cost, "
            "started_at, ended_at, transport, line, via_queue, original_called_number, queue_wait_s, demo) "
            "VALUES (?,?,?,'ended',?,?,?,?,?,?,?,?,?,?,1)",
            (call["direction"], call["from_number"], call["to_number"], call["outcome"], call["summary"],
             call["cost"], call["started_at"], call["ended_at"], call["transport"], call.get("line", ""),
             int(call.get("via_queue", 0)), call.get("original_called_number", ""), call.get("queue_wait_s")))
        call_id = int(cur.lastrowid)
        for n, (speaker, text) in enumerate(turns):
            self._write("INSERT INTO call_turns (call_id, speaker, text, created_at) VALUES (?,?,?,?)",
                        (call_id, speaker, text, call["started_at"] + 4 * n))
        if debug is not None:
            self.save_call_debug(call_id, debug)
        return call_id

    def delete_calls(self, ids: list[int]) -> list[dict[str, Any]]:
        """Delete call records: the row, transcript, diagnostics and campaign links. Returns the
        deleted rows (id, recording path) so the caller can remove recording files.

        What the calling limits count (who was rung when, for which campaign, at what cost) is
        kept apart for 8 days. A call whose summary is still on its way to the CRM is left alone
        (see :meth:`unsent_calls`)."""
        self.prune_deleted_calls()
        gone: list[dict[str, Any]] = []
        waiting = set(self.unsent_calls(ids))
        for call_id in {int(i) for i in ids} - waiting:
            rows = self._query("SELECT id, recording, to_number, brief, test, demo, transport, cost, started_at "
                               "FROM calls WHERE id=?", (call_id,))
            if not rows:
                continue
            row = _without_payload(dict(rows[0]))
            brief = row["brief"] if isinstance(row["brief"], dict) else {}
            if not row["demo"] and float(row["started_at"] or 0) > time.time() - self.DELETED_KEEP_S:
                self._write("INSERT OR REPLACE INTO deleted_calls (id, to_number, campaign_id, campaign_item_id, "
                            "applicant_id, test, transport, cost, started_at) VALUES (?,?,?,?,?,?,?,?,?)",
                            (call_id, row["to_number"], brief.get("campaign_id"), brief.get("campaign_item_id"),
                             brief.get("applicant_id"), int(row["test"] or 0), row["transport"] or "",
                             float(row["cost"] or 0), row["started_at"]))
            self._write("DELETE FROM call_turns WHERE call_id=?", (call_id,))
            self._write("DELETE FROM call_debug WHERE call_id=?", (call_id,))
            self._write("UPDATE campaign_items SET last_call_id=NULL WHERE last_call_id=?", (call_id,))
            self._write("DELETE FROM calls WHERE id=?", (call_id,))
            gone.append({"id": call_id, "recording": str(rows[0]["recording"] or "")})
        return gone

    DELETED_KEEP_S = 8 * 86400                 # the longest limit looks back 7 days

    def prune_deleted_calls(self, now: float | None = None) -> None:
        """Erase the limits' trace of deleted calls once no limit looks back that far."""
        self._write("DELETE FROM deleted_calls WHERE started_at<?",
                    ((time.time() if now is None else now) - self.DELETED_KEEP_S,))

    def unsent_calls(self, ids: list[int]) -> list[int]:
        """Those of ``ids`` whose summary the CRM hasn't got yet but will be sent again: deleting
        one would lose it (perhaps a "do not call")."""
        out = []
        for call_id in {int(i) for i in ids}:
            if self._query("SELECT 1 FROM calls WHERE id=? AND test=0 AND demo=0 AND crm_payload<>'' AND "
                           "crm_status IN ('pending','sending','retrying','failed') AND crm_next_at>0", (call_id,)):
                out.append(call_id)
        return sorted(out)

    def test_call_ids(self) -> list[int]:
        return [int(r[0]) for r in self._query("SELECT id FROM calls WHERE test=1")]

    def clear_demo_calls(self) -> int:
        """Remove every demo call and its transcript and diagnostics; real calls are untouched."""
        ids = [r[0] for r in self._query("SELECT id FROM calls WHERE demo=1")]
        for call_id in ids:
            self._write("DELETE FROM call_turns WHERE call_id=?", (call_id,))
            self._write("DELETE FROM call_debug WHERE call_id=?", (call_id,))
        self._write("DELETE FROM calls WHERE demo=1")
        return len(ids)

    def set_crm_payload(self, call_id: int, payload: dict[str, Any]) -> None:
        self._write("UPDATE calls SET crm_payload=? WHERE id=?", (json.dumps(payload, default=str), call_id))

    def get_crm_payload(self, call_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT crm_payload FROM calls WHERE id=?", (call_id,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None

    # -- CRM outbox (crm.queue_summary / crm.outbox_tick) ---------------------------------
    def crm_queue(self, call_id: int, payload: dict[str, Any], lease_until: float) -> None:
        """Store a summary as pending: the outbox owns it until the CRM accepts it."""
        self._write("UPDATE calls SET crm_payload=?, crm_status='pending', crm_detail='', crm_attempts=0, "
                    "crm_next_at=? WHERE id=?", (json.dumps(payload, default=str), lease_until, call_id))

    def crm_due(self, now: float, since: float, max_tries: int, limit: int = 20) -> list[int]:
        """Summaries to (re)send: pending or failed ones whose time has come, and ones left
        mid-send by a restart (their lease ran out). Older than ``since``: manual Resend only."""
        rows = self._query(
            "SELECT id FROM calls WHERE crm_payload<>'' AND demo=0 AND test=0 "
            "AND crm_status IN ('pending','sending','retrying','failed') AND crm_next_at<=? "
            "AND crm_attempts<? AND started_at>=? ORDER BY crm_next_at, id LIMIT ?",
            (now, max_tries, since, limit))
        return [int(r[0]) for r in rows]

    def crm_schedule(self, call_id: int, *, attempts: int | None = None, next_at: float | None = None,
                     status: str = "", detail: str | None = None) -> None:
        sets, params = [], []
        for col, val in (("crm_attempts", attempts), ("crm_next_at", next_at),
                         ("crm_status", status or None), ("crm_detail", detail[:300] if detail else detail)):
            if val is not None:
                sets.append(f"{col}=?")
                params.append(val)
        if sets:
            self._write(f"UPDATE calls SET {', '.join(sets)} WHERE id=?", (*params, call_id))

    def crm_attempts(self, call_id: int) -> int:
        row = self.conn.execute("SELECT crm_attempts FROM calls WHERE id=?", (call_id,)).fetchone()
        return int(row[0] or 0) if row else 0

    def set_crm_status(self, call_id: int, status: str, detail: str = "") -> None:
        self._write("UPDATE calls SET crm_status=?, crm_detail=? WHERE id=?", (status, detail[:300], call_id))

    def get_call(self, call_id: int) -> dict[str, Any] | None:
        rows = self._query(
            "SELECT c.*, ct.name AS contact_name FROM calls c "
            "LEFT JOIN contacts ct ON ct.id = c.contact_id WHERE c.id=?", (call_id,))
        if not rows:
            return None
        d = _without_payload(dict(rows[0]))
        d["turns"] = [dict(r) for r in self._query(
            "SELECT speaker, text, created_at FROM call_turns WHERE call_id=? ORDER BY id",
            (call_id,))]
        return d

    @staticmethod
    def phone_key(phone: str) -> str:
        """Comparable form of a number: its last 10 digits (``+1 555…`` == ``555…``)."""
        return "".join(c for c in (phone or "") if c.isdigit())[-10:]

    def add_dnc(self, phone: str, reason: str = "") -> None:
        self._write("INSERT OR REPLACE INTO dnc (phone, reason, created_at) VALUES (?,?,?)",
                    (self.normalize_phone(phone), reason, time.time()))

    def is_dnc(self, phone: str) -> bool:
        # Same last-10-digit rule as contact matching: a number stored as +15550100
        # must block a dial to 5550100, and vice versa.
        key = self.phone_key(phone)
        if len(key) < 7:
            return False
        rows = self._query("SELECT phone FROM dnc")
        return any(self._phone_match(r["phone"], key) for r in rows)

    # -- phone agent training material ------------------------------------------
    _TRAINING_FIELDS = {"status", "progress", "error", "transcript", "doc_id", "chunks", "path",
                        "size", "options"}

    def add_training_item(self, kind: str, filename: str, path: str = "", size: int = 0,
                          options: dict[str, Any] | None = None) -> int:
        now = time.time()
        cur = self._write(
            "INSERT INTO training_items (kind, filename, path, size, status, options, created_at, "
            "updated_at) VALUES (?,?,?,?,'queued',?,?,?)",
            (kind, filename, path, size, json.dumps(options or {}), now, now))
        return int(cur.lastrowid)

    def update_training_item(self, item_id: int, **fields: Any) -> None:
        cols = {k: v for k, v in fields.items() if k in self._TRAINING_FIELDS}
        if not cols:
            return
        if isinstance(cols.get("options"), dict):
            cols["options"] = json.dumps(cols["options"])
        sets = ", ".join(f"{k}=?" for k in cols)
        self._write(f"UPDATE training_items SET {sets}, updated_at=? WHERE id=?",
                    (*cols.values(), time.time(), item_id))

    @staticmethod
    def _training_row(r: Any, full: bool) -> dict[str, Any]:
        d = dict(r)
        d["options"] = json.loads(d.get("options") or "{}")
        if not full:
            d["has_transcript"] = bool(d.pop("transcript", ""))
        return d

    def list_training_items(self, status: str = "") -> list[dict[str, Any]]:
        sql = "SELECT * FROM training_items"
        args: tuple = ()
        if status:
            sql, args = sql + " WHERE status=?", (status,)
        return [self._training_row(r, False) for r in self._query(sql + " ORDER BY id DESC", args)]

    def get_training_item(self, item_id: int) -> dict[str, Any] | None:
        rows = self._query("SELECT * FROM training_items WHERE id=?", (item_id,))
        return self._training_row(rows[0], True) if rows else None

    def training_transcripts(self, kinds: tuple[str, ...] = ("recording",)) -> list[dict[str, Any]]:
        marks = ",".join("?" for _ in kinds)
        rows = self._query(
            f"SELECT id, kind, filename, transcript FROM training_items WHERE status='done' "
            f"AND kind IN ({marks}) AND transcript<>'' ORDER BY id", kinds)
        return [dict(r) for r in rows]

    def delete_training_item(self, item_id: int) -> None:
        self._write("DELETE FROM training_items WHERE id=?", (item_id,))

    def close(self) -> None:
        with self._lock:
            self.conn.close()
