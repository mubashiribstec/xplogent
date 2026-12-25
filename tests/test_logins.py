"""People's own logins, the shared key they grow out of, and limits on wrong tries."""

from __future__ import annotations

import sqlite3

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from xplogent.core import accounts  # noqa: E402
from xplogent.core.config import data_dir  # noqa: E402
from xplogent.interfaces.api import throttle  # noqa: E402
from xplogent.memory.store import Store  # noqa: E402

KEY = "k" * 8 + "0123456789abcdef" * 4          # as long as the installer's
OWNER = {"username": "Omar", "password": "a-good-long-password"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("XPLOGENT_AUTH_TOKEN", KEY)
    from xplogent.interfaces.api.server import create_app

    return TestClient(create_app())


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def sign_in(c, **body) -> str:
    r = c.post("/auth/login", json=body)
    assert r.status_code == 200, r.text
    return r.json()["token"]


def owner(c) -> str:
    r = c.post("/users", json={**OWNER, "name": "Omar", "role": "admin"}, headers=bearer(KEY))
    assert r.status_code == 200, r.text
    return sign_in(c, **OWNER)


def staff(c, admin: str, username: str = "sara", password: str = "saras-own-password") -> str:
    """A staff login that has already swapped its temporary password."""
    temp = c.post("/users", json={"username": username, "name": "Sara"}, headers=bearer(admin)).json()["password"]
    token = sign_in(c, username=username, password=temp)
    assert c.post("/auth/password", json={"current": temp, "new": password}, headers=bearer(token)).status_code == 200
    return token


def audit(c, token: str, action: str) -> list[dict]:
    return c.get(f"/audit?action={action}", headers=bearer(token)).json()["entries"]


# ── the upgrade: today's key still gets in ────────────────────────────────────
def test_an_install_from_before_logins_keeps_its_key_and_can_make_the_first_admin(client):
    # A database as the version before this one left it.
    Store(data_dir() / "xplogent.db").close()
    conn = sqlite3.connect(data_dir() / "xplogent.db")
    conn.executescript("DROP TABLE users; DROP TABLE user_sessions; PRAGMA user_version=1;")
    conn.execute("INSERT INTO contacts (name, phone) VALUES ('Old contact', '+447700900001')")
    conn.commit()
    conn.close()

    assert client.get("/auth/methods").json() == {"logins": False, "shared_key": True}
    # The key works as it did, both as a bearer token (scripts, old tabs) and at the login page.
    assert client.get("/status", headers=bearer(KEY)).status_code == 200
    session = sign_in(client, key=KEY)
    assert session != KEY and client.get("/auth/me", headers=bearer(session)).json()["user"]["kind"] == "key"
    assert client.post("/users", json={**OWNER, "role": "admin"}, headers=bearer(session)).status_code == 200
    mine = sign_in(client, **OWNER)
    me = client.get("/auth/me", headers=bearer(mine)).json()
    assert me["user"]["username"] == "omar" and me["user"]["role"] == "admin"
    assert me["user"]["must_change"] is False                      # the owner chose it themselves
    # Nothing was lost, and the key goes on working until someone switches it off.
    assert client.get("/voip/contacts", headers=bearer(mine)).json()["contacts"][0]["name"] == "Old contact"
    assert client.get("/status", headers=bearer(KEY)).status_code == 200


def test_the_first_login_must_be_an_admin(client):
    r = client.post("/users", json={"username": "sara", "role": "staff"}, headers=bearer(KEY))
    assert r.status_code == 400 and "admin" in r.json()["error"]


def test_the_shared_key_can_be_switched_off_only_from_a_personal_admin_login(client):
    old_tab = sign_in(client, key=KEY)
    mine = owner(client)
    assert client.post("/auth/shared-key", json={"on": False}, headers=bearer(KEY)).status_code == 400
    assert client.post("/auth/shared-key", json={"on": False}, headers=bearer(mine)).json()["shared_key"] is False
    assert client.get("/status", headers=bearer(KEY)).status_code == 401
    assert client.get("/status", headers=bearer(old_tab)).status_code == 401     # tabs signed in with it too
    r = client.post("/auth/login", json={"key": KEY})
    assert r.status_code == 401 and "own login" in r.json()["error"]
    assert client.get("/auth/methods").json() == {"logins": True, "shared_key": False}
    assert client.get("/status", headers=bearer(mine)).status_code == 200


def test_the_key_works_again_when_no_admin_could_get_in(client):
    mine = owner(client)
    client.post("/auth/shared-key", json={"on": False}, headers=bearer(mine))
    # A database restored or edited so that nobody is an admin any more.
    conn = sqlite3.connect(data_dir() / "xplogent.db")
    conn.execute("UPDATE users SET active=0")
    conn.commit()
    conn.close()
    assert client.get("/status", headers=bearer(KEY)).status_code == 200


def test_rotating_the_key_ends_the_sessions_made_with_it(client, monkeypatch):
    session = sign_in(client, key=KEY)
    monkeypatch.setenv("XPLOGENT_AUTH_TOKEN", "n" * 64)
    assert client.get("/status", headers=bearer(session)).status_code == 401


def test_the_key_still_opens_the_dashboard_when_the_database_is_damaged(client):
    (data_dir() / "xplogent.db").write_bytes(b"this is not a database at all, sorry" * 40)
    assert client.get("/auth/check", headers=bearer(KEY)).json() == {"required": True, "ok": True}
    assert client.get("/auth/check").json()["ok"] is False


def test_no_key_and_no_logins_stays_open_until_the_first_login():
    from xplogent.interfaces.api.server import create_app

    c = TestClient(create_app())                                   # a desktop install on localhost
    assert c.get("/status").status_code == 200
    assert c.post("/users", json={**OWNER, "role": "admin"}).status_code == 200
    assert c.get("/status").status_code == 401
    assert c.get("/status", headers=bearer(sign_in(c, **OWNER))).status_code == 200


# ── people ────────────────────────────────────────────────────────────────────
def test_a_new_person_must_replace_the_temporary_password_first(client):
    mine = owner(client)
    made = client.post("/users", json={"username": "Sara", "name": "Sara Khan"}, headers=bearer(mine)).json()
    temp = made["password"]
    assert made["user"]["username"] == "sara" and made["user"]["role"] == "staff" and len(temp) >= 16
    token = sign_in(client, username="SARA", password=temp)
    r = client.get("/voip/status", headers=bearer(token))
    assert r.status_code == 403 and r.json()["code"] == "change_password"
    bad = client.post("/auth/password", json={"current": temp, "new": "short"}, headers=bearer(token))
    assert bad.status_code == 400 and "10 characters" in bad.json()["error"]
    other = sign_in(client, username="sara", password=temp)
    assert client.post("/auth/password", json={"current": temp, "new": "saras-own-password"},
                       headers=bearer(token)).status_code == 200
    assert client.get("/voip/status", headers=bearer(token)).status_code == 200
    assert client.get("/voip/status", headers=bearer(other)).status_code == 401       # her other sign-in ended
    assert client.post("/auth/login", json={"username": "sara", "password": temp}).status_code == 401


def test_staff_use_the_phone_agent_but_not_the_admin_side(client):
    mine = owner(client)
    token = staff(client, mine)
    may = [("GET", "/voip/status"), ("GET", "/voip/calls"), ("GET", "/voip/campaigns"), ("GET", "/voip/contacts"),
           ("GET", "/docs"), ("GET", "/guide"), ("GET", "/config/full"), ("GET", "/status")]
    for method, path in may:
        assert client.request(method, path, headers=bearer(token)).status_code == 200, path
    may_not = [("PATCH", "/config"), ("PUT", "/secrets"), ("GET", "/users"), ("POST", "/users"), ("GET", "/backup"),
               ("GET", "/backup?include_secrets=true"), ("GET", "/backups"), ("POST", "/backups/run"),
               ("POST", "/restore"), ("POST", "/run"), ("GET", "/audit"), ("PUT", "/persona/soul"),
               ("POST", "/skills/install"), ("POST", "/voip/sip/settings"), ("POST", "/voip/hours"),
               ("POST", "/voip/campaigns/1/cold-signoff"), ("POST", "/auth/shared-key"), ("GET", "/sessions"),
               ("GET", "/export/knowledge"), ("GET", "/a-route-added-next-year")]
    for method, path in may_not:
        r = client.request(method, path, json={}, headers=bearer(token))
        assert r.status_code == 403 and r.json()["code"] == "admin_only", path


def test_spelling_a_path_differently_doesnt_get_staff_past_the_limits(client):
    mine = owner(client)
    token = staff(client, mine)
    for path in ("/voip/%73ip/settings", "/voip/sip%2Fsettings", "/voip/sip/settings/", "/%62ackup", "/voip/../users",
                 "/voip/..%2Fusers", "http://testserver//users"):
        r = client.get(path, headers=bearer(token)) if "ackup" in path or "users" in path \
            else client.post(path, json={}, headers=bearer(token), follow_redirects=False)
        assert r.status_code in (403, 404, 405), (path, r.status_code)


def test_staff_dont_see_the_carrier_secret(client):
    from xplogent.core.config import save_user_config

    save_user_config({"voip": {"webhook_secret": "very-secret-path"}})
    mine = owner(client)
    token = staff(client, mine)
    assert "very-secret-path" not in client.get("/config/full", headers=bearer(token)).text
    assert "very-secret-path" in client.get("/config/full", headers=bearer(mine)).text


def test_staff_and_ended_sessions_cant_open_the_chat_socket(client):
    from starlette.websockets import WebSocketDisconnect

    mine = owner(client)
    token = staff(client, mine)
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(f"/ws?token={token}"):
        pass
    with client.websocket_connect(f"/ws/voip/ping?token={token}") as ws:
        ws.send_text("hi")
        assert ws.receive_json()["type"] == "pong"
    with client.websocket_connect(f"/ws?token={mine}") as ws:
        assert ws.receive_json()["type"] == "session"
        accounts.end_session(accounts._digest(mine))               # signed out elsewhere, chat still open
        ws.send_json({"type": "task", "task": "delete everything"})
        with pytest.raises(WebSocketDisconnect):
            while True:
                assert ws.receive_json()["type"] == "ping"


def test_switching_someone_off_or_removing_them_ends_their_access_at_once(client):
    mine = owner(client)
    token = staff(client, mine)
    sara = next(u for u in client.get("/users", headers=bearer(mine)).json()["users"] if u["username"] == "sara")
    assert client.patch(f"/users/{sara['id']}", json={"active": False}, headers=bearer(mine)).status_code == 200
    assert client.get("/voip/status", headers=bearer(token)).status_code == 401
    assert client.post("/auth/login", json={"username": "sara", "password": "saras-own-password"}).status_code == 401
    client.patch(f"/users/{sara['id']}", json={"active": True}, headers=bearer(mine))
    token = sign_in(client, username="sara", password="saras-own-password")
    assert client.delete(f"/users/{sara['id']}", headers=bearer(mine)).status_code == 200
    assert client.get("/voip/status", headers=bearer(token)).status_code == 401


def test_there_is_always_an_admin_left(client):
    mine = owner(client)
    me = client.get("/auth/me", headers=bearer(mine)).json()["user"]["id"]
    staff(client, mine)
    for who in (mine, KEY):                                        # not by themselves, nor with the key
        assert client.patch(f"/users/{me}", json={"role": "staff"}, headers=bearer(who)).status_code == 400
        assert client.patch(f"/users/{me}", json={"active": False}, headers=bearer(who)).status_code == 400
        assert client.delete(f"/users/{me}", headers=bearer(who)).status_code == 400
    assert client.get("/users", headers=bearer(mine)).status_code == 200


def test_the_audit_log_says_who(client):
    mine = owner(client)
    client.patch("/config", json={"updates": {"model": "openai:gpt-4o"}}, headers=bearer(mine))
    client.patch("/config", json={"updates": {"model": "openai:gpt-4o"}}, headers=bearer(KEY))
    assert [e["actor"] for e in audit(client, mine, "config_change")] == ["shared key", "omar"]
    assert audit(client, mine, "user_add")[0]["target"] == "omar (admin)"
    client.post("/auth/login", json={"username": "ghost", "password": "whatever"})
    failed = audit(client, mine, "login_failed")[0]
    assert failed["target"] == "ghost" and not failed["allowed"]


def test_passwords_and_tokens_are_not_stored_or_logged(client):
    mine = owner(client)
    client.post("/auth/login", json={"username": "omar", "password": "wrong-but-secret"})
    client.post("/auth/login", json={"key": "wrong-key-but-secret"})
    db = b"".join(p.read_bytes() for p in data_dir().glob("xplogent.db*"))
    for secret in (OWNER["password"], mine, "wrong-but-secret", "wrong-key-but-secret", KEY):
        assert secret.encode() not in db
    assert "password_hash" not in client.get("/users", headers=bearer(mine)).text


def test_signing_out_ends_that_session_only(client):
    mine = owner(client)
    second = sign_in(client, **OWNER)
    assert client.post("/auth/logout", headers=bearer(mine)).status_code == 200
    assert client.get("/status", headers=bearer(mine)).status_code == 401
    assert client.get("/status", headers=bearer(second)).status_code == 200


def test_sessions_end_when_unused_or_old(client):
    mine = owner(client)
    conn = sqlite3.connect(data_dir() / "xplogent.db")
    conn.execute("UPDATE user_sessions SET last_seen = last_seen - ?", (accounts.SESSION_IDLE_S + 60,))
    conn.commit()
    conn.close()
    assert client.get("/status", headers=bearer(mine)).status_code == 401


# ── wrong tries ───────────────────────────────────────────────────────────────
def test_wrong_passwords_are_limited_and_the_signed_in_arent_affected(client):
    mine = owner(client)
    for _ in range(5):
        assert client.post("/auth/login", json={**OWNER, "password": "guess"}).status_code == 401
    r = client.post("/auth/login", json=OWNER)                     # even the right one waits now
    assert r.status_code == 429 and 0 < int(r.headers["Retry-After"]) <= 900
    assert "15 minutes" in r.json()["error"]
    assert client.get("/status", headers=bearer(mine)).status_code == 200
    assert client.get("/status", headers=bearer(KEY)).status_code == 200
    assert audit(client, mine, "login_paused")[0]["target"] == "omar"


def test_the_pause_ends_by_itself(client, monkeypatch):
    owner(client)
    now = {"t": 1000.0}
    for t in throttle.ALL:
        monkeypatch.setattr(t, "clock", lambda: now["t"])
    for _ in range(5):
        client.post("/auth/login", json={**OWNER, "password": "guess"})
    assert client.post("/auth/login", json=OWNER).status_code == 429
    now["t"] += throttle.WINDOW_S + 1
    assert client.post("/auth/login", json=OWNER).status_code == 200


def test_a_right_password_clears_the_count(client):
    owner(client)
    for _ in range(3):
        for _ in range(4):
            assert client.post("/auth/login", json={**OWNER, "password": "guess"}).status_code == 401
        sign_in(client, **OWNER)


def test_one_name_is_limited_even_when_the_address_changes(client):
    owner(client)
    codes = []
    for i in range(55):
        throttle_ip = f"10.0.0.{i}"
        codes.append(throttle.take_password_try("omar", throttle_ip))
    assert codes[:50] == [0] * 50 and all(codes[50:])
    assert client.post("/auth/login", json=OWNER).status_code == 429


def test_wrong_keys_are_limited_but_a_strong_key_always_gets_the_owner_in(client):
    for i in range(10):
        assert client.get("/status", headers=bearer(f"wrong-{i}")).status_code == 401
    r = client.get("/status", headers=bearer("wrong-again"))
    assert r.status_code == 429 and "Retry-After" in r.headers
    assert client.post("/auth/login", json={"key": "wrong-again"}).status_code == 429
    assert client.get("/auth/check", headers=bearer("wrong-again")).status_code == 429
    # The installer's key has 256 bits: nobody guesses it, so typing nonsense can't lock it out.
    assert client.get("/status", headers=bearer(KEY)).status_code == 200


def test_a_short_key_waits_like_any_other(monkeypatch):
    monkeypatch.setenv("XPLOGENT_AUTH_TOKEN", "office123")
    from xplogent.interfaces.api.server import create_app

    c = TestClient(create_app())
    for i in range(10):
        c.get("/status", headers=bearer(f"office{i}"))
    assert c.get("/status", headers=bearer("office123")).status_code == 429     # else a guess would show


def test_open_tabs_repeating_an_old_key_or_session_dont_use_up_the_tries(client):
    for _ in range(60):                                            # everyone's tabs after a key change
        client.get("/status", headers=bearer("the-old-key"))
        client.get("/status", headers=bearer(accounts.SESSION_PREFIX + "ended"))
    assert throttle.key_wait("testclient") == 0


def test_tries_sent_together_cant_slip_past_the_limit():
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(20) as pool:
        waits = list(pool.map(lambda _: throttle.take_password_try("a", "1.2.3.4"), range(40)))
    assert waits.count(0) == 5


# ── the command line ──────────────────────────────────────────────────────────
def test_the_command_line_can_let_a_locked_out_admin_back_in(client):
    from typer.testing import CliRunner

    from xplogent.interfaces.cli.app import app

    mine = owner(client)
    client.post("/auth/shared-key", json={"on": False}, headers=bearer(mine))
    out = CliRunner().invoke(app, ["users", "reset-password", "omar"])
    assert out.exit_code == 0, out.output
    temp = out.output.strip().rsplit(" ", 1)[-1]
    assert client.get("/status", headers=bearer(mine)).status_code == 401
    assert client.post("/auth/login", json={"username": "omar", "password": temp}).json()["user"]["must_change"]
    assert CliRunner().invoke(app, ["users", "shared-key", "on"]).exit_code == 0
    assert client.get("/status", headers=bearer(KEY)).status_code == 200


def test_commands_on_the_server_keep_working_with_the_key_off(client):
    from xplogent.interfaces.api import deps

    assert deps.cli_token() == KEY
    mine = owner(client)
    client.post("/auth/shared-key", json={"on": False}, headers=bearer(mine))
    token = deps.cli_token()
    assert token != KEY and client.get("/voip/readiness", headers=bearer(token)).status_code == 200
