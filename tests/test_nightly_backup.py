"""The nightly backup: when it runs, what it holds, how many are kept, and a real restore."""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from xplogent.core import backup, nightly
from xplogent.core.config import data_dir, save_user_config
from xplogent.memory.store import Store

UK = ZoneInfo("Europe/London")


def seed() -> None:
    with Store(data_dir() / "xplogent.db") as s:
        s.add_contact("Sarah Khan", "+447700900123", "", "", "")
    voip = data_dir() / "voip"
    (voip / "recordings").mkdir(parents=True)
    (voip / "recordings" / "1.wav").write_bytes(b"x" * 5000)
    (voip / "playbook.md").write_text("# How we talk to nurses")
    (voip / "crm_deliveries.jsonl").write_text('{"id": 1}\n')
    (data_dir() / "SOUL.md").write_text("Be kind.")
    (data_dir() / "branding").mkdir()
    (data_dir() / "branding" / "logo.png").write_bytes(b"\x89PNG")
    save_user_config({"voip": {"company": "Acme Care"}})


# ── what it holds ─────────────────────────────────────────────────────────────
def test_the_backup_has_the_playbook_logo_and_persona_and_restores_them():
    seed()
    res = backup.run_nightly()
    assert res["ok"] and res["rows"] >= 1
    with tarfile.open(res["path"]) as tar:
        names = set(tar.getnames())
    assert {"xplogent.db", "config.yaml", "SOUL.md", "voip/playbook.md", "voip/crm_deliveries.jsonl",
            "branding/logo.png"} <= names
    assert not any("recordings" in n for n in names)               # said so in the dashboard instead
    assert backup.left_out()["recordings"] == 5000

    (data_dir() / "voip" / "playbook.md").write_text("ruined")
    (data_dir() / "SOUL.md").unlink()
    with Store(data_dir() / "xplogent.db") as s:
        s.conn.execute("DELETE FROM contacts")
        s.conn.commit()
    out = backup.restore_backup(res["path"])
    assert out["ok"] and not out["skipped"]
    assert (data_dir() / "voip" / "playbook.md").read_text() == "# How we talk to nurses"
    assert (data_dir() / "SOUL.md").read_text() == "Be kind."
    with Store(data_dir() / "xplogent.db") as s:
        assert s.conn.execute("SELECT name FROM contacts").fetchone()[0] == "Sarah Khan"
    # What was there before the restore was saved, so a wrong pick can be undone.
    assert backup.restore_backup(backup.find_backup(out["saved_first"]))["ok"]
    assert (data_dir() / "voip" / "playbook.md").read_text() == "ruined"


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_backups_are_private():
    seed()
    assert os.stat(backup.run_nightly()["path"]).st_mode & 0o077 == 0


def test_a_damaged_backup_changes_nothing():
    seed()
    good = Path(backup.run_nightly()["path"])
    raw = good.read_bytes()
    cut = good.with_name("cut.tar.gz")
    cut.write_bytes(raw[: len(raw) // 2])
    flipped = good.with_name("flipped.tar.gz")
    flipped.write_bytes(raw[:200] + bytes(b ^ 0xFF for b in raw[200:260]) + raw[260:])
    for bad in (cut, flipped):
        assert not backup.check_archive(bad)["ok"]
        res = backup.restore_backup(bad)
        assert not res["ok"] and "nothing was changed" in res["error"]
    with Store(data_dir() / "xplogent.db") as s:
        assert s.conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0] == 1


def test_a_database_that_is_broken_inside_a_good_archive_is_refused(tmp_path):
    seed()
    db = tmp_path / "xplogent.db"
    db.write_bytes(b"SQLite format 3\x00" + b"\x00" * 4000)
    with tarfile.open(tmp_path / "b.tar.gz", "w:gz") as tar:
        tar.add(db, arcname="xplogent.db")
    assert not backup.restore_backup(tmp_path / "b.tar.gz")["ok"]


def test_a_restore_calls_nobody_and_keeps_later_opt_outs():
    seed()
    now = time.time()
    db = data_dir() / "xplogent.db"
    with Store(db) as s:
        s.conn.execute("INSERT INTO campaigns (name, enabled) VALUES ('Leeds nurses', 1)")
        s.conn.executemany("INSERT INTO scheduled_callbacks (phone, at, status, who) VALUES (?,?,'pending',?)",
                           [("+447700900001", now - 3600, "ai"), ("+447700900002", now + 86400, "ai"),
                            ("+447700900003", now - 3600, "recruiter")])
        s.conn.commit()
        s.add_dnc("+447700900010", "before the backup")
    made = backup.run_nightly()["path"]
    with Store(db) as s:
        s.add_dnc("+447700900011", "opted out after the backup")
    assert backup.restore_backup(made)["ok"]
    with Store(db) as s:
        assert [tuple(r) for r in s.conn.execute("SELECT enabled FROM campaigns")] == [(0,)]
        assert "restored" in s.conn.execute("SELECT paused_reason FROM campaigns").fetchone()[0]
        assert s.due_callbacks(now) == []                          # a person checks the overdue one
        assert [c["phone"] for c in s.due_callbacks(now + 90_000)] == ["+447700900002"]
        assert {r[0] for r in s.conn.execute("SELECT phone FROM dnc")} == {"+447700900010", "+447700900011"}


def test_a_restore_signs_everyone_out():
    from xplogent.core import accounts

    accounts.add_user("owner", "a-good-long-password", role="admin", must_change=False)
    token, _ = accounts.sign_in("owner", "a-good-long-password")
    res = backup.run_nightly()
    assert accounts.identify(token, "")
    backup.restore_backup(res["path"])
    assert accounts.identify(token, "") is None
    assert accounts.sign_in("owner", "a-good-long-password")       # the login itself is in the backup


# ── how many are kept ─────────────────────────────────────────────────────────
def _fake_nightlies(n: int) -> list[Path]:
    out = []
    for i in range(n):
        p = backup.backups_dir() / f"xplogent-nightly-202601{i + 1:02d}-023000.tar.gz"
        p.write_bytes(b"old")
        os.utime(p, (1_000_000 + i, 1_000_000 + i))
        out.append(p)
    return out


def test_only_the_newest_are_kept_and_other_backups_are_left_alone():
    seed()
    olds = _fake_nightlies(20)
    mine = Path(backup.create_backup()["path"])
    backup.run_nightly(keep=14)
    kept = [b for b in backup.list_backups() if b["kind"] == "nightly"]
    assert len(kept) == 14 and not olds[0].exists() and olds[-1].exists()
    assert mine.exists()


def test_a_failed_night_deletes_nothing_and_is_reported(monkeypatch):
    from xplogent.voip import alerts

    alerts.reset()
    seed()
    olds = _fake_nightlies(20)

    def broken(*_a, **_k):
        raise OSError("No space left on device")

    monkeypatch.setattr(backup, "_write_archive", broken)
    res = nightly.run_now()
    assert not res["ok"] and "No space left" in res["error"]
    assert all(p.exists() for p in olds)
    assert "No space left" in backup.nightly_status()["last_error"]
    assert any(a["kind"] == "backup_failed" for a in alerts.recent())
    assert not list(backup.backups_dir().glob(".*"))               # no half-written file left behind


@pytest.mark.parametrize("short_by, ok, left", [
    (5, True, [False, False, True, True, True, True]),              # two old ones (3 bytes each) make room
    (50, False, [True] * 6),                                       # even dropping three wouldn't: keep them all
])
def test_a_nearly_full_disk(monkeypatch, short_by, ok, left):
    seed()
    olds = _fake_nightlies(6)
    need = 2 * (data_dir() / "xplogent.db").stat().st_size + backup._ROOM_SPARE

    class Disk:
        free = need - short_by

    monkeypatch.setattr(backup.shutil, "disk_usage", lambda _p: Disk)
    res = backup.run_nightly()
    assert res["ok"] is ok and (ok or "disk space" in res["error"])
    assert [p.exists() for p in olds] == left


@pytest.mark.parametrize("raw, want", [
    ({}, ("02:30", 14, True)),
    ({"backup": {"at": "25:99", "keep": "lots"}}, ("02:30", 14, True)),
    ({"backup": {"at": "23:15", "keep": 500, "enabled": False}}, ("23:15", 90, False)),
    ({"backup": {"at": 750, "keep": 0}}, ("12:30", 3, True)),      # an unquoted 12:30 in YAML
    ({"backup": None}, ("02:30", 14, True)),
])
def test_unusable_settings_fall_back(raw, want):
    s = backup.nightly_settings(raw)
    assert (s["at"], s["keep"], s["enabled"]) == want


# ── when it runs ──────────────────────────────────────────────────────────────
def _due(now: datetime, last_ok: datetime | None = None, *, error_at: datetime | None = None, busy=False, enabled=True):
    status = {"last_ok_at": last_ok.timestamp() if last_ok else 0, "last_error": "x" if error_at else "",
              "last_try_at": error_at.timestamp() if error_at else 0}
    return nightly.due({"enabled": enabled, "at": "02:30", "keep": 14}, status, now, busy)


def test_it_is_due_once_a_night_and_catches_up():
    night = datetime(2026, 12, 26, 2, 30, tzinfo=UK)
    before = night - timedelta(minutes=1)
    last = night - timedelta(days=1)
    assert not _due(before, last)
    assert _due(night, last)
    assert not _due(night + timedelta(hours=5), night)
    assert _due(night + timedelta(hours=9), last)                  # the server was off at 02:30
    assert _due(before)                                            # never made one: start now
    assert not _due(night, last, enabled=False)
    assert not _due(night + timedelta(minutes=30), last, error_at=night)
    assert _due(night + timedelta(minutes=61), last, error_at=night)
    # Calls in progress: wait, but not for ever.
    assert not _due(night + timedelta(hours=5), last, busy=True)
    assert _due(night + timedelta(hours=7), last, busy=True)


async def test_a_tick_makes_one_and_the_next_does_nothing():
    seed()
    assert await nightly.tick() is True
    assert await nightly.tick() is False
    assert len(backup.list_backups()) == 1


# ── the dashboard ─────────────────────────────────────────────────────────────
def test_backups_over_the_api(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from xplogent.interfaces.api.server import create_app

    monkeypatch.setenv("XPLOGENT_AUTH_TOKEN", "t" * 64)
    c = TestClient(create_app(), headers={"Authorization": "Bearer " + "t" * 64})
    seed()
    assert c.get("/backups").json()["nightly"]["last_ok_at"] == 0
    assert c.post("/backups/run").json()["ok"] is True
    info = c.get("/backups").json()
    name = info["files"][0]["name"]
    assert info["nightly"]["last_file"] == name and info["nightly"]["timezone"] == "Europe/London"
    assert c.get(f"/backups/{name}").content[:2] == b"\x1f\x8b"
    assert c.post(f"/backups/{name}/restore").json()["ok"] is True
    for bad in ("nightly-status.json", "..%2Fconfig.yaml", "xplogent-nightly-1.tar.gz"):
        assert c.get(f"/backups/{bad}").status_code == 404
    assert c.get(f"/backups/{name}", headers={"Authorization": "Bearer nope"}).status_code == 401


# ── a real restore, onto an empty machine ─────────────────────────────────────
class Server:
    """The real program in its own process and home folder, as the service runs it."""

    def __init__(self, home: Path, key: str) -> None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.env = {**os.environ, "XPLOGENT_HOME": str(home), "XPLOGENT_AUTH_TOKEN": key, "XPLOGENT_BEHIND_PROXY": "1",
                    "PYTHON_KEYRING_BACKEND": "keyring.backends.fail.Keyring", "XPLOGENT_BANK_HOLIDAYS_URL": "",
                    "PYTHONUTF8": "1"}                      # Windows: output to a file is not UTF-8 by default
        self.log = home.with_name(f"{home.name}.log")
        self.proc: subprocess.Popen | None = None

    def cli(self, *args: str) -> str:
        res = subprocess.run([sys.executable, "-m", "xplogent.interfaces.cli.app", *args], env=self.env,
                             capture_output=True, text=True, timeout=120)
        assert res.returncode == 0, res.stdout + res.stderr
        return res.stdout

    def __enter__(self) -> Server:
        with open(self.log, "wb") as log:
            self.proc = subprocess.Popen(
                [sys.executable, "-m", "xplogent.interfaces.cli.app", "up", "--no-browser", "--port", str(self.port)],
                env=self.env, stdout=log, stderr=subprocess.STDOUT)
        for _ in range(240):
            try:
                self("GET", "/health")
                return self
            except (OSError, urllib.error.URLError):
                assert self.proc.poll() is None, self.log.read_text(errors="replace")[-3000:]
                time.sleep(0.25)
        raise AssertionError("the server didn't start")

    def __exit__(self, *_exc: object) -> None:
        assert self.proc is not None
        self.proc.terminate()
        try:
            self.proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()

    def __call__(self, method: str, path: str, body=None, token: str = "") -> tuple[int, dict]:
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json",
                                              **({"Authorization": f"Bearer {token}"} if token else {})})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")


def test_a_backup_from_one_running_server_brings_up_another(tmp_path):
    for needed in ("fastapi", "uvicorn", "cryptography"):
        pytest.importorskip(needed)
    old_key, new_key = "a" * 64, "b" * 64
    old, new = tmp_path / "old", tmp_path / "new"
    login = {"username": "owner", "password": "a-good-long-password"}

    with Server(old, old_key) as a:
        assert a("POST", "/users", {**login, "role": "admin"}, old_key)[0] == 200
        assert a("PUT", "/secrets", {"keys": {"DEEPGRAM_API_KEY": "dg-secret-123"}}, old_key)[0] == 200
        assert a("PATCH", "/config", {"updates": {"voip": {"company": "Acme Care"}}}, old_key)[0] == 200
        assert a("PUT", "/voip/playbook", {"content": "# Ask about shifts"}, old_key)[0] == 200
        assert a("POST", "/voip/dnc", {"phone": "+447700900123", "reason": "asked"}, old_key)[0] == 200
        assert a("POST", "/backups/run", {}, old_key)[1]["ok"] is True
        made = next((old / "backups").glob("xplogent-nightly-*.tar.gz"))
    before = sqlite3.connect(old / "xplogent.db")
    opted_out = before.execute("SELECT * FROM dnc").fetchall()
    before.close()
    assert opted_out

    # Another machine: nothing but the backup file, and its own shared key.
    target = Server(new, new_key)
    assert "restored" in target.cli("restore", str(made))
    with target as b:
        assert b("GET", "/status", token=old_key)[0] == 401
        status, out = b("POST", "/auth/login", login)              # the owner's own login came along
        assert status == 200, out
        me = out["token"]
        assert b("GET", "/voip/playbook", token=me)[1]["content"].startswith("# Ask about shifts")
        full = b("GET", "/config/full", token=me)[1]
        assert full["voip"]["company"] == "Acme Care" and full["secrets"]["DEEPGRAM_API_KEY"] is True
    after = sqlite3.connect(new / "xplogent.db")
    assert after.execute("SELECT * FROM dnc").fetchall() == opted_out      # nobody is called again by mistake
    assert after.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    after.close()
