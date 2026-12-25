"""Backup / restore and knowledge export/import.

A backup is a ``.tar.gz`` of the SQLite DB (snapshotted via the consistent
``sqlite3`` backup API so it's safe while the server runs), the ``skills/``
directory, ``config.yaml``, the persona files (``SOUL.md``, ``MEMORY.md``), the logo
and the phone agent's own files (the call playbook, the CRM delivery log…). Secrets
(``.env`` and the encrypted key store) are excluded unless opted in.

Every archive is written under a temporary name and read back in full, database
included, before it gets its real name: a file in the backups folder is one that can
be restored. Call recordings and uploaded training files are NOT included (they can be
many GB); what was learned from them is in the database.

``run_nightly`` makes the automatic copy (see ``core/nightly.py`` for when).

Knowledge export/import moves just facts + skills (with their embeddings and the
embedding-model that produced them) as portable JSON between instances.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from xplogent.core.config import atomic_write, data_dir, env_path, xplogent_home
from xplogent.core.logging import get_logger
from xplogent.memory.store import Store

_log = get_logger("backup")


def _snapshot_db(db_path: Path, out: Path) -> None:
    src = sqlite3.connect(str(db_path))
    dst = sqlite3.connect(str(out))
    try:
        with dst:
            src.backup(dst)
    finally:
        dst.close()
        src.close()


_KEEP_BACKUPS = 10
_KEEP_BEFORE_RESTORE = 3
_SECRET_FILES = ("secrets.enc", "secret.key")
_PERSONA_FILES = ("SOUL.md", "MEMORY.md")
# Files directly under voip/ (playbook.md, crm_deliveries.jsonl, bank-holidays.json…);
# its folders (recordings, training uploads, audio staging) are not backed up.
_VOIP_FILE = re.compile(r"voip/[A-Za-z0-9._-]+\.(?:md|json|jsonl)")
_BRANDING_FILE = re.compile(r"branding/logo\.(?:png|jpg|webp)")
_LEFT_OUT = {"recordings": "voip/recordings", "training": "voip/training"}
# One backup or restore at a time in this process ("Back up now" during the nightly one).
_LOCK = threading.Lock()


class BackupError(RuntimeError):
    """A backup that could not be made or could not be read back."""


def _keyring_only_key(data: Path) -> bytes | None:
    """The key that decrypts ``secrets.enc`` when it is *not* in a key file (OS keyring)."""
    if (data / "secret.key").exists() or not (data / "secrets.enc").exists():
        return None
    try:
        from xplogent.core import secrets

        _values, key, ok = secrets._decrypt_store()
        return key if ok and key else None
    except Exception:  # noqa: BLE001 - backup without the key rather than no backup
        return None


def backups_dir() -> Path:
    path = xplogent_home() / "backups"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _new_path(kind: str) -> Path:
    """An unused name: two backups in the same second must not replace each other."""
    ts = time.time()
    while True:
        path = backups_dir() / f"xplogent-{kind}-{time.strftime('%Y%m%d-%H%M%S', time.localtime(ts))}.tar.gz"
        if not path.exists():
            return path
        ts += 1


def create_backup(dest: Path | str | None = None, *, include_secrets: bool = False) -> dict[str, Any]:
    """Write a .tar.gz of DB + skills + config + persona and phone-agent files.

    Returns ``{ok, path, size}``; raises :class:`BackupError` when the finished file can't
    be read back. With ``include_secrets`` it also carries the encrypted key store *and*
    its key file (useless apart) plus any plaintext ``.env``, so a restore really brings
    the API keys back.
    """
    auto = dest is None
    dest = _new_path("backup") if dest is None else Path(dest)
    with _LOCK:
        res = _create(dest, include_secrets)
    if auto:
        _prune(dest.parent)
    return res


def _create(dest: Path, include_secrets: bool) -> dict[str, Any]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(f".{dest.name}.partial")
    try:
        _write_archive(part, include_secrets)
        check = check_archive(part)
        if not check["ok"]:
            raise BackupError(f"the backup could not be read back: {check['error']}")
        os.replace(part, dest)
    finally:
        with contextlib.suppress(OSError):
            part.unlink()
    return {"ok": True, "path": str(dest), "size": dest.stat().st_size, "rows": check["rows"]}


def _write_archive(dest: Path, include_secrets: bool) -> None:
    # Memory (DB) + skills live in the install data dir; config/.env in home.
    home = xplogent_home()
    data = data_dir()
    db = data / "xplogent.db"
    # Created private from the start: it holds every call and, often, the API keys.
    os.close(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600))
    with tempfile.TemporaryDirectory() as tmp:
        tmp_db = Path(tmp) / "xplogent.db"
        if db.exists():
            _snapshot_db(db, tmp_db)
        with tarfile.open(dest, "w:gz", compresslevel=6) as tar:
            if tmp_db.exists():
                tar.add(tmp_db, arcname="xplogent.db")
            skills = data / "skills"
            if skills.is_dir():
                tar.add(skills, arcname="skills")
            cfg = home / "config.yaml"
            if cfg.exists():
                tar.add(cfg, arcname="config.yaml")
            for name in _state_files(data):
                # A log that is being appended to can grow mid-copy, which tar refuses:
                # add a snapshot of it.
                snap = Path(tmp) / "state"
                snap.write_bytes((data / name).read_bytes())
                tar.add(snap, arcname=name)
            if include_secrets:
                if env_path().exists():
                    tar.add(env_path(), arcname=".env")
                for name in _SECRET_FILES:
                    if (data / name).exists():
                        tar.add(data / name, arcname=name)
                key = _keyring_only_key(data)
                if key:
                    # Windows / desktop keyrings hold the key outside the data dir: without
                    # it in the archive, a restore on another machine can't read any key.
                    key_tmp = Path(tmp) / "secret.key"
                    key_tmp.write_bytes(key)
                    tar.add(key_tmp, arcname="secret.key")


def _state_files(data: Path) -> list[str]:
    """Persona, logo and phone-agent files to back up, as names relative to the data dir."""
    found = [n for n in _PERSONA_FILES if (data / n).is_file()]
    for folder in ("branding", "voip"):
        if (data / folder).is_dir():
            found += sorted(f"{folder}/{p.name}" for p in (data / folder).iterdir() if p.is_file())
    return [n for n in found if n in _PERSONA_FILES or _VOIP_FILE.fullmatch(n) or _BRANDING_FILE.fullmatch(n)]


def left_out() -> dict[str, int]:
    """Bytes in the folders a backup doesn't carry (recordings, training uploads)."""
    out = {}
    for label, rel in _LEFT_OUT.items():
        total = 0
        folder = data_dir() / rel
        if folder.is_dir():
            for p in folder.iterdir():
                with contextlib.suppress(OSError):
                    total += p.stat().st_size if p.is_file() else 0
        out[label] = total
    return out


def check_archive(path: Path | str) -> dict[str, Any]:
    """Read an archive from start to end and check the database in it.

    ``{ok, error, files, rows}``; never raises. This is what a restore will need: every
    byte decompresses and SQLite finds nothing wrong with the database.
    """
    out: dict[str, Any] = {"ok": False, "error": "", "files": 0, "rows": 0}
    try:
        with tempfile.TemporaryDirectory() as tmp, tarfile.open(path, "r:gz") as tar:
            tmp_db = Path(tmp) / "check.db"
            for m in tar:
                if not m.isfile():
                    continue
                src = tar.extractfile(m)
                if src is None:
                    continue
                out["files"] += 1
                is_db = _clean_name(m.name) == "xplogent.db"
                with src, (open(tmp_db, "wb") if is_db else contextlib.nullcontext()) as copy:
                    while chunk := src.read(1 << 20):
                        if copy is not None:
                            copy.write(chunk)
            if tmp_db.exists():
                out["rows"] = _check_db(tmp_db)
    except (OSError, EOFError, tarfile.TarError, sqlite3.Error, BackupError, ValueError) as exc:
        out["error"] = str(exc) or type(exc).__name__
        return out
    except Exception as exc:  # noqa: BLE001 - zlib.error on a damaged file
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out
    out["ok"] = True
    return out


def _check_db(path: Path) -> int:
    """SQLite's own check; returns how many rows the database holds."""
    conn = sqlite3.connect(str(path))
    try:
        found = conn.execute("PRAGMA quick_check(1)").fetchone()
        if not found or found[0] != "ok":
            raise BackupError(f"the database in it is damaged ({found[0] if found else 'no answer'})")
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "AND name NOT LIKE '%_fts%'")]
        return sum(conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables)
    finally:
        conn.close()


def _prune(folder: Path, keep: int = _KEEP_BACKUPS, kind: str = "backup") -> None:
    olds = sorted(folder.glob(f"xplogent-{kind}-*.tar.gz"), key=lambda p: (p.stat().st_mtime, p.name))
    for old in olds[:-keep]:
        with contextlib.suppress(OSError):
            old.unlink()


# ── the nightly copy ─────────────────────────────────────────────────────────
NIGHTLY_DEFAULTS = {"enabled": True, "at": "02:30", "keep": 14}
_MIN_NIGHTLY = 3                          # never thinned below this to make room
_ROOM_SPARE = 200 * 1024 * 1024
_NAME = re.compile(r"xplogent-(nightly|backup|before-restore)-\d{8}-\d{6}\.tar\.gz")


def nightly_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
    """The ``backup:`` config section with anything unusable replaced by its default."""
    b = raw.get("backup") if isinstance((raw or {}).get("backup"), dict) else {}
    out = dict(NIGHTLY_DEFAULTS)
    out["enabled"] = b.get("enabled", True) is not False
    at = b.get("at")
    if isinstance(at, int) and not isinstance(at, bool):       # YAML reads an unquoted 12:30 as 750
        at = f"{at // 60:02d}:{at % 60:02d}"
    at = str(at or "")
    if re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", at):
        out["at"] = at
    with contextlib.suppress(TypeError, ValueError):
        out["keep"] = min(90, max(_MIN_NIGHTLY, int(b.get("keep", out["keep"]))))
    return out


def _status_path() -> Path:
    return backups_dir() / "nightly-status.json"


def nightly_status() -> dict[str, Any]:
    """``{last_ok_at, last_file, last_size, last_rows, last_try_at, last_error}``."""
    out: dict[str, Any] = {"last_ok_at": 0.0, "last_file": "", "last_size": 0, "last_rows": 0,
                           "last_try_at": 0.0, "last_error": ""}
    try:
        saved = json.loads(_status_path().read_text(encoding="utf-8"))
        out.update({k: saved[k] for k in out if k in saved})
    except (OSError, ValueError, TypeError):
        pass
    return out


def _save_status(**changes: Any) -> None:
    atomic_write(_status_path(), json.dumps({**nightly_status(), **changes}), 0o600)


def _make_room(folder: Path) -> None:
    """Refuse to fill the disk: drop the oldest nightly copies (never the last three) if
    that frees enough, else give up with a clear reason and delete nothing."""
    db = data_dir() / "xplogent.db"
    need = 2 * (db.stat().st_size if db.exists() else 0) + _ROOM_SPARE
    olds = sorted(folder.glob("xplogent-nightly-*.tar.gz"), key=lambda p: (p.stat().st_mtime, p.name))
    free = shutil.disk_usage(folder).free
    drop: list[Path] = []
    for old in olds[:-_MIN_NIGHTLY]:
        if free >= need:
            break
        free += old.stat().st_size
        drop.append(old)
    if free < need:
        free = shutil.disk_usage(folder).free
        raise BackupError(f"not enough free disk space ({free / 1e9:.1f} GB free, {need / 1e9:.1f} GB needed)")
    for old in drop:
        old.unlink(missing_ok=True)


def run_nightly(keep: int = NIGHTLY_DEFAULTS["keep"]) -> dict[str, Any]:
    """Make, check and file one automatic backup, then drop the oldest beyond ``keep``.

    It includes the encrypted API keys with their key file: it sits next to both on the
    same disk, and without them a restore would lose the phone line and model logins.
    Never raises: a failure is returned, kept in the status file, and old copies stay.
    """
    now = time.time()
    folder = backups_dir()
    try:
        with _LOCK:
            for junk in folder.glob(".xplogent-*.partial"):     # cut off by a crash or a power cut
                junk.unlink(missing_ok=True)
            _make_room(folder)
            dest = _new_path("nightly")
            res = _create(dest, include_secrets=True)
    except Exception as exc:  # noqa: BLE001 - reported to the owner, never a crash
        _log.exception("nightly backup failed")
        error = str(exc) or type(exc).__name__
        with contextlib.suppress(OSError):
            _save_status(last_try_at=now, last_error=error[:300])
        return {"ok": False, "error": error[:300]}
    _save_status(last_ok_at=now, last_try_at=now, last_error="", last_file=dest.name,
                 last_size=res["size"], last_rows=res["rows"])
    _prune(folder, keep, "nightly")          # only after a good one: a bad week deletes nothing
    return res


def list_backups() -> list[dict[str, Any]]:
    """The backups on this server, newest first."""
    out = []
    for p in backups_dir().glob("xplogent-*.tar.gz"):
        m = _NAME.fullmatch(p.name)
        if m:
            with contextlib.suppress(OSError):
                st = p.stat()
                out.append({"name": p.name, "kind": m.group(1), "size": st.st_size, "at": st.st_mtime})
    return sorted(out, key=lambda b: (b["at"], b["name"]), reverse=True)


def find_backup(name: str) -> Path | None:
    """A backup by name (``latest`` = the newest nightly); None unless it is one of ours."""
    if name == "latest":
        name = next((b["name"] for b in list_backups() if b["kind"] == "nightly"), "")
    path = backups_dir() / name if _NAME.fullmatch(name) else None
    return path if path is not None and path.is_file() and not path.is_symlink() else None


# ── restore ──────────────────────────────────────────────────────────────────
def _clean_name(name: str) -> str:
    name = name.replace("\\", "/")
    while name.startswith("./"):
        name = name[2:]
    return name.rstrip("/")


def _restore_target(name: str, data: Path, home: Path) -> Path | None:
    """Where an archive member may go, or None if it isn't something a backup contains."""
    if name == "xplogent.db" or name in _SECRET_FILES or name == "skills" or name.startswith("skills/"):
        return data
    if name in _PERSONA_FILES or _VOIP_FILE.fullmatch(name) or _BRANDING_FILE.fullmatch(name):
        return data
    if name in ("config.yaml", ".env"):
        return home
    return None


def restore_backup(path: Path | str) -> dict[str, Any]:
    """Restore a backup: DB + skills (+ secrets) → the data dir, config/.env → home.

    The archive is checked first, so a damaged file changes nothing, and what is here now
    is saved as ``xplogent-before-restore-…`` (newest three kept) so a wrong pick can be
    undone. Only regular files and directories are accepted. Links, devices and anything
    whose path would leave its destination are skipped, so a crafted archive can't
    overwrite files elsewhere (tar-slip via ``..``, absolute paths, symlinks or hardlinks).

    An old database must not start calling people by itself, so before it goes live
    (``_make_safe``): campaigns are switched off, callbacks whose time has passed go to a
    person, and anyone who opted out since the backup stays opted out. Everyone is signed
    out: sign-ins in an old copy may have been ended since.
    """
    path = Path(path)
    if not path.exists():
        return {"ok": False, "error": f"no such file: {path}"}
    check = check_archive(path)
    if not check["ok"]:
        return {"ok": False, "error": f"this backup can't be used, nothing was changed: {check['error']}"}
    home = xplogent_home()
    data = data_dir()
    restored: list[str] = []
    skipped: list[str] = []
    with _LOCK:
        saved = _save_before_restore(data)
        with tarfile.open(path, "r:gz") as tar:
            for m in tar.getmembers():
                name = _clean_name(m.name)
                base = _restore_target(name, data, home)
                if base is None or not (m.isfile() or m.isdir()):
                    skipped.append(m.name)
                    continue
                if _extract_safe(tar, m, name, base):
                    restored.append(name)
                else:
                    skipped.append(m.name)
        # Not before: the archive being restored may be the oldest of these.
        _prune(backups_dir(), _KEEP_BEFORE_RESTORE, "before-restore")
    if skipped:
        _log.warning("restore skipped %d unexpected/unsafe member(s): %s", len(skipped), skipped[:10])
    return {"ok": True, "restored_to": str(data), "restored": len(restored), "skipped": skipped,
            "saved_first": saved}


def _save_before_restore(data: Path) -> str:
    """Copy what is about to be overwritten; "" when there is nothing usable to save."""
    db = data / "xplogent.db"
    if not db.is_file() or db.is_symlink():
        return ""
    dest = _new_path("before-restore")
    try:
        _create(dest, include_secrets=True)
    except Exception:  # noqa: BLE001 - the current database may be the broken thing being replaced
        _log.warning("could not save the current data before the restore", exc_info=True)
        return ""
    return dest.name


def _opted_out(db: Path) -> list[tuple]:
    """The do-not-call list as it is now; [] when it can't be read."""
    if not db.is_file():
        return []
    with contextlib.suppress(sqlite3.Error):
        conn = sqlite3.connect(str(db), timeout=10)
        try:
            return conn.execute("SELECT phone, reason, created_at FROM dnc").fetchall()
        finally:
            conn.close()
    return []


def _make_safe(db: Path, opted_out: list[tuple]) -> None:
    """Change a restored database, still under its temporary name, so that putting it in
    place calls nobody. Backups from older versions may lack some tables or columns."""
    conn = sqlite3.connect(str(db), timeout=10)
    try:
        def cols(table: str) -> set[str]:
            return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}

        if cols("user_sessions"):
            conn.execute("DELETE FROM user_sessions")
        if {"enabled", "paused_reason"} <= cols("campaigns"):
            conn.execute("UPDATE campaigns SET enabled=0, paused_reason='a backup was restored: check the list, "
                         "then switch it on' WHERE enabled<>0")
        callbacks = cols("scheduled_callbacks")
        if callbacks:
            # The AI may have made these calls after the backup was taken.
            change = "who='recruiter'" if "who" in callbacks else "status='cancelled'"
            conn.execute(f"UPDATE scheduled_callbacks SET {change}, detail='a backup was restored: check whether "
                         "this call was already made' WHERE status='pending' AND at<=?"
                         + (" AND COALESCE(who, 'ai')='ai'" if "who" in callbacks else ""), (time.time(),))
        if cols("dnc"):
            known = {r[0] for r in conn.execute("SELECT phone FROM dnc")}
            conn.executemany("INSERT INTO dnc (phone, reason, created_at) VALUES (?,?,?)",
                             [r for r in opted_out if r[0] not in known])
        conn.commit()
    finally:
        conn.close()


def _inside(base: Path, target: Path) -> bool:
    base = base.resolve()
    return target == base or base in target.parents


def _extract_safe(tar: tarfile.TarFile, member: tarfile.TarInfo, name: str, base: Path) -> bool:
    if name.startswith("/") or ".." in Path(name).parts:
        return False
    target = base / name
    # Resolve the *parent* (which must already be safe) and never follow a link at the
    # final component: an existing symlink there is removed, not written through.
    if not _inside(base, target.parent.resolve() / target.name):
        return False
    if member.isdir():
        if target.is_symlink():
            target.unlink()
        target.mkdir(parents=True, exist_ok=True)
        return _inside(base, target.resolve())
    target.parent.mkdir(parents=True, exist_ok=True)
    if not _inside(base, target.parent.resolve()):
        return False
    src = tar.extractfile(member)
    if src is None:
        return False
    tmp = target.with_name(target.name + ".restore-tmp")
    with src, open(tmp, "wb") as out:
        while chunk := src.read(1 << 20):
            out.write(chunk)
    if name == "xplogent.db":
        _make_safe(tmp, _opted_out(target))
    if target.is_symlink():
        target.unlink()
    os.replace(tmp, target)
    if name == "xplogent.db":
        # A stale write-ahead log from the old DB would be replayed onto the restored one.
        for suffix in ("-wal", "-shm"):
            sidecar = target.with_name(target.name + suffix)
            if sidecar.exists():
                sidecar.unlink()
    if name in _SECRET_FILES or name == ".env":
        try:
            target.chmod(0o600)
        except OSError:
            pass
    return True


# ── knowledge (facts + skills) export / import ───────────────────────────────
def export_knowledge(store: Store) -> dict[str, Any]:
    return {
        "version": 1,
        "exported_at": time.time(),
        "facts": [
            {"content": f.content, "embedding": f.embedding, "source": f.source,
             "embed_model": f.embed_model}
            for f in store.all_facts()
        ],
        "skills": [
            {"name": s.name, "description": s.description, "body": s.body,
             "embedding": s.embedding, "uses": s.uses, "successes": s.successes,
             "failures": s.failures, "embed_model": s.embed_model,
             "tools": s.tools, "trigger": s.trigger, "source": s.source}
            for s in store.all_skills()
        ],
    }


def import_knowledge(store: Store, data: dict[str, Any]) -> dict[str, Any]:
    """Merge exported facts + skills into the store. Returns counts + any warnings."""
    existing_facts = {f.content for f in store.all_facts()}
    existing_skills = {s.name for s in store.all_skills()}
    models = {s.embed_model for s in store.all_skills() if s.embed_model}
    models |= {f.embed_model for f in store.all_facts() if f.embed_model}

    from xplogent.skills.pack import _norm_name

    added_f = added_s = 0
    warn: list[str] = []
    for f in data.get("facts", []):
        if not isinstance(f, dict) or not str(f.get("content") or "").strip():
            warn.append("skipped a malformed fact entry (no content)")
            continue
        if f["content"] in existing_facts:
            continue
        store.add_fact(f["content"], f.get("embedding") or [], f.get("source", "import"),
                       embed_model=f.get("embed_model", ""))
        added_f += 1
    for s in data.get("skills", []):
        if not isinstance(s, dict) or not str(s.get("name") or "").strip():
            warn.append("skipped a malformed skill entry (no name)")
            continue
        # Names are normalised exactly like a SKILL.md install: an imported
        # "../x" must never become a file path on a later export.
        name = _norm_name(str(s["name"]))
        if name in existing_skills:
            continue
        raw_tools = s.get("tools") or []
        store.upsert_skill(
            name, s.get("description", ""), s.get("body", ""),
            s.get("embedding") or [], embed_model=s.get("embed_model", ""),
            tools=[str(t) for t in raw_tools] if isinstance(raw_tools, list) else [],
            trigger=str(s.get("trigger", "")), source=str(s.get("source", "import")))
        added_s += 1

    imported_models = {x.get("embed_model") for x in
                       data.get("facts", []) + data.get("skills", []) if x.get("embed_model")}
    if models and imported_models and not (models & imported_models):
        warn.append(f"embedding model mismatch (have {sorted(models)}, "
                    f"imported {sorted(imported_models)}); semantic recall on imported "
                    "items may be poor until re-embedded.")
    return {"ok": True, "facts_added": added_f, "skills_added": added_s, "warnings": warn}
