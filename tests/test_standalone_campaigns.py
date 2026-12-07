"""Standalone campaigns (source "upload"): a list uploaded as Excel / CSV, dialled without the
CRM, short outreach calls that transfer to an extension or queue, recruiter callbacks for a
person to dial, at most 2 dials a day, and nothing ever sent to the CRM."""

from __future__ import annotations

import asyncio
import io
import re
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.conftest import ScriptedProvider
from tests.test_dialler import TOKEN, FakeService
from tests.test_voip import FakeSTT, FakeTTS
from xplogent.core.config import load_config, save_user_config
from xplogent.memory.store import Store
from xplogent.providers.base import Message, Role, ToolCall
from xplogent.voip import alerts, crm
from xplogent.voip.brain import OUTREACH_RULES
from xplogent.voip.dialler import Dialler, enable_problem
from xplogent.voip.mock_crm import MockCRM, create_app
from xplogent.voip.upload import UploadError, parse_contacts, to_e164

CSV = (b"Name,Phone,Note\n"
       b"Sarah Khan,07700 900123,met at fair\n"
       b"Ali Raza,+92 300 1234567,\n"
       b"Desk Ext,12,\n"
       b"Dup Sarah,+447700900123,\n"
       b"Zara Ahmed,7700900555,=HYPERLINK(\"x\")\n")


def _xlsx(rows):
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.fixture
def crm_on(monkeypatch):
    """The CRM switched ON (mock): an upload campaign must still never talk to it."""
    monkeypatch.setenv("TEST_CRM_TOKEN", TOKEN)
    save_user_config({"voip": {"enabled": True, "calling_hours": {"enabled": False},
                               "crm": {"enabled": True, "base_url": "https://crm.example.com",
                                       "api_token_env": "TEST_CRM_TOKEN"}}})
    state = MockCRM(TOKEN)
    crm.set_transport(httpx.ASGITransport(app=create_app(TOKEN, state)))
    crm._LOOKUP_CACHE.clear()
    alerts.reset()
    yield state
    crm.set_transport(None)


@pytest.fixture
def crm_off():
    save_user_config({"voip": {"enabled": True, "calling_hours": {"enabled": False}, "crm": {"enabled": False}}})
    alerts.reset()


def _client():
    from xplogent.interfaces.api.server import create_app as api

    return TestClient(api())


def _upload_campaign(client, **kw):
    body = {"source": "upload", "name": "Care outreach", "line": "extension", "consent_basis": "applied",
            "transfer_to": "201", "script": "We have new care roles near you. Are you looking for work?", **kw}
    r = client.post("/voip/campaigns", json=body).json()
    assert r["ok"], r
    return r["campaign"]


def _send(client, cid, name, data):
    return client.post(f"/voip/campaigns/{cid}/items/upload", files={"file": (name, data, "application/octet-stream")})


# ── numbers and files ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize("raw,want", [
    ("07700 900123", "+447700900123"), ("+44 7700 900123", "+447700900123"), ("0044 7700900123", "+447700900123"),
    ("447700900123", "+447700900123"), ("+44 07700 900123", "+447700900123"), (7700900123.0, "+447700900123"),
    ("+92 300 1234567", "+923001234567"), ("+1 (555) 010-0199", "+15550100199"),
    ("201", "201"), ("*43", "*43"), ("600", "600"),
    ("999", ""), ("112", ""), ("12", "12"), ("1", ""), ("abc", ""), ("", ""), (None, ""), ("0800 123", ""),
])
def test_numbers_follow_the_crm_rule(raw, want):
    assert to_e164(raw) == want


def test_csv_and_xlsx_parse_the_same_way():
    parsed = parse_contacts("list.csv", CSV)
    phones = [r["phone"] for r in parsed["rows"]]
    assert phones == ["+447700900123", "+923001234567", "12", "+447700900555"]
    assert parsed["duplicates_in_file"] == 1 and parsed["invalid_total"] == 0
    assert parsed["rows"][0]["extra"] == {"Note": "met at fair"}
    assert parsed["rows"][-1]["extra"] == {"Note": '=HYPERLINK("x")'}       # kept as text, never run
    x = parse_contacts("list.xlsx", _xlsx([["phone number", "FULL NAME"], [7700900123, "Sarah Khan"],
                                           ["not a number", "Bad"], [None, None], ["+92 300 1234567", "Ali"]]))
    assert [r["phone"] for r in x["rows"]] == ["+447700900123", "+923001234567"]
    assert x["invalid"] == [{"row": 3, "reason": "not a valid phone number (not a number)"}]


@pytest.mark.parametrize("name,data,why", [
    ("list.pdf", b"%PDF-1.4 ...", "only .xlsx and .csv"),
    ("old.xls", b"\xd0\xcf\x11\xe0junk", "only .xlsx and .csv"),
    ("broken.xlsx", b"PK\x03\x04 not really a zip", "damaged"),
    ("list.xlsx", b"just,text\n", "damaged"),
    ("empty.csv", b"", "empty"),
    ("big.csv", b"Name,Phone\n" + b"x" * (5 * 1024 * 1024), "too large"),
    ("nohead.csv", b"Sarah,07700900123\n", "no Phone column"),
    ("noname.csv", b"Phone\n07700900123\n", "no Name column"),
    ("bin.csv", b"Name,Phone\x00\x01\x02", "not a CSV"),
])
def test_bad_files_are_refused_with_a_reason(name, data, why):
    with pytest.raises(UploadError, match=why):
        parse_contacts(name, data)


def test_a_zip_without_a_worksheet_and_too_many_rows():
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("hello.txt", "hi")
    with pytest.raises(UploadError, match="no worksheet"):
        parse_contacts("x.xlsx", buf.getvalue())
    rows = "Name,Phone\n" + "".join(f"P{i},+4477009{i:05d}\n" for i in range(10_001))
    with pytest.raises(UploadError, match="too many rows"):
        parse_contacts("x.csv", rows.encode())


# ── the API ───────────────────────────────────────────────────────────────────────
def test_upload_api_adds_dedupes_and_reports(crm_off):
    c = _client()
    camp = _upload_campaign(c)
    assert camp["source"] == "upload" and camp["sale_id"] is None and camp["transfer_to"] == "201"
    assert camp["enable_problem"] == "upload a list of names and numbers first"
    r = _send(c, camp["id"], "list.csv", CSV).json()
    assert r["ok"] and r["added"] == 4 and r["duplicates_skipped"] == 1 and r["invalid_total"] == 0
    r = _send(c, camp["id"], "list.xlsx", _xlsx([["Name", "Number"], ["Sarah again", "07700900123"],
                                                  ["New", "+447700900777"], ["Bad", "12345678"]])).json()
    assert r["added"] == 1 and r["duplicates_skipped"] == 1                # already in the campaign
    assert r["invalid"] == [{"row": 4, "reason": "not a valid phone number (12345678)"}]
    with Store(load_config().db_path) as s:
        items = s.list_items(camp["id"])
    assert len(items) == 5 and all(it["state"] == "queued" and it["applicant_id"] is None for it in items)
    brief = next(it["brief"] for it in items if it["phone"] == "+447700900123")
    assert brief["no_crm"] and brief["source"] == "upload" and brief["candidate"]["first_name"] == "Sarah"

    bad = _send(c, camp["id"], "list.pdf", b"%PDF")
    assert bad.status_code == 400 and "only .xlsx and .csv" in bad.json()["error"]
    corrupt = _send(c, camp["id"], "list.xlsx", b"PK\x03\x04garbage")
    assert corrupt.status_code == 400 and "damaged" in corrupt.json()["error"]


def test_campaign_rules_for_upload_and_crm(crm_off):
    c = _client()
    assert c.post("/voip/campaigns", json={"source": "upload", "line": "sip"}).json()["error"].startswith("give")
    assert "consent" in c.post("/voip/campaigns", json={"source": "upload", "name": "x"}).json()["error"]
    assert "transfer_to" in c.post("/voip/campaigns", json={"source": "upload", "name": "x", "consent_basis": "applied",
                                                             "transfer_to": "not a number"}).json()["error"]
    camp = _upload_campaign(c, transfer_to="600")
    _send(c, camp["id"], "l.csv", b"Name,Phone\nA,07700900123\n")
    r = c.post(f"/voip/campaigns/{camp['id']}/enable", json={"on": True}).json()
    assert r["ok"] and r["campaign"]["enabled"] == 1                       # no CRM, no vacancy: fine
    cfg = load_config()
    assert enable_problem(cfg, {**camp, "transfer_to": ""}).startswith("set the number")
    assert "SIP line" in enable_problem(cfg, {**camp, "line": "telnyx"})
    assert enable_problem(cfg, {**camp, "line": "telnyx", "transfer_to": "+15550100000"}) == ""
    # The CRM path is unchanged: a vacancy and the CRM are still required.
    assert enable_problem(cfg, {"line": "sip", "consent_basis": "applied"}) == "pick a vacancy first"
    assert "CRM link is off" in enable_problem(cfg, {"sale_id": 4, "line": "sip", "consent_basis": "applied"})
    crm_camp = c.post("/voip/campaigns", json={"sale_id": 4, "line": "sip"}).json()["campaign"]
    assert _send(c, crm_camp["id"], "l.csv", b"Name,Phone\nA,07700900123\n").status_code == 400
    assert "upload" in c.post(f"/voip/campaigns/{camp['id']}/refill").json()["error"]
    edit = c.patch(f"/voip/campaigns/{camp['id']}", json={"source": "crm", "script": "Hi", "transfer_to": "201"}).json()
    assert edit["campaign"]["source"] == "upload" and edit["campaign"]["script"] == "Hi"   # source is fixed


# ── the dialler ───────────────────────────────────────────────────────────────────
def _seed_upload(n=2, **kw):
    fields = {"name": "List", "source": "upload", "line": "extension", "enabled": 1, "max_concurrent": 5,
              "calls_per_min": 10, "consent_basis": "applied", "transfer_to": "201", "script": "Hello script.",
              "retry_policy": {"max_attempts": 5, "gaps_hours": [0.5]}, **kw}
    with Store(load_config().db_path) as s:
        cid = s.create_campaign(fields)
        s.add_campaign_items(cid, [{"applicant_id": None, "phone": f"+44770090010{i}", "name": f"Person {i}",
                                    "brief": {"source": "upload", "no_crm": True,
                                              "candidate": {"name": f"Person {i}", "first_name": "Person"}}}
                                   for i in range(n)])
    return cid


async def test_upload_campaign_dials_without_touching_the_crm(crm_on):
    cid = _seed_upload(2)
    svc = FakeService()
    await Dialler(svc).tick()
    assert len(svc.dialled) == 2
    number, kw = svc.dialled[0]
    b = kw["brief"]
    assert kw["via"] == "extension" and b["no_crm"] and b["source"] == "upload"
    assert b["campaign_id"] == cid and b["transfer_to"] == "201" and b["campaign_script"] == "Hello script."
    assert "lock_token" not in b
    assert mock_paths(crm_on) == []                    # no lookup, no lock, no refill: nothing at all


def mock_paths(state):
    return [r["path"] for r in state.requests]


async def test_crm_off_does_not_stall_an_upload_campaign(crm_off):
    _seed_upload(1)
    svc = FakeService()
    await Dialler(svc).tick()
    assert len(svc.dialled) == 1


async def test_at_most_two_dials_a_day(crm_off):
    cid = _seed_upload(1)
    with Store(load_config().db_path) as s:
        item = s.list_items(cid)[0]
        for _ in range(2):                              # two dials already today (logged as calls)
            call_id = s.start_call("outbound", "", item["phone"])
            s.set_call_brief(call_id, {"campaign_id": cid, "campaign_item_id": item["id"], "no_crm": True})
            s.end_call(call_id, outcome="no_answer")
    svc = FakeService()
    await Dialler(svc).tick()
    assert svc.dialled == []
    with Store(load_config().db_path) as s:
        item = s.get_item(item["id"])
    assert item["state"] == "retry_wait" and item["skip_reason"] == "rung 2 times today: tomorrow"
    assert item["attempts"] == 0                        # held, not an attempt
    assert item["next_at"] > time.time() and time.localtime(item["next_at"]).tm_mday != time.localtime().tm_mday


async def test_one_dial_today_still_allows_the_second(crm_off):
    cid = _seed_upload(1)
    with Store(load_config().db_path) as s:
        item = s.list_items(cid)[0]
        call_id = s.start_call("outbound", "", item["phone"])
        s.set_call_brief(call_id, {"campaign_item_id": item["id"]})
    svc = FakeService()
    await Dialler(svc).tick()
    assert len(svc.dialled) == 1


# ── nothing reaches the CRM ───────────────────────────────────────────────────────
def _outbox():
    with Store(load_config().db_path) as s:
        return [r[0] for r in s._query("SELECT id FROM calls WHERE COALESCE(crm_payload, '') <> ''")]


async def test_unanswered_ended_and_interrupted_upload_calls_never_queue_for_the_crm(crm_on):
    from xplogent.voip.dialler import log_unanswered_call
    from xplogent.voip.service import build_session, finalize_call, recover_interrupted_calls

    cfg = load_config()
    brief = {"source": "upload", "no_crm": True, "campaign_id": 1, "campaign_item_id": 1,
             "candidate": {"name": "Sarah Khan", "first_name": "Sarah"}, "transfer_to": "201"}
    log_unanswered_call(cfg, "+447700900123", brief, "SIP 480 no answer")

    async def send(_b):
        return None

    with Store(cfg.db_path) as store:
        session, call_id, brain = build_session(
            cfg, store, {"direction": "outbound", "to": "+447700900123", "transport": "sip", "brief": brief},
            send_audio=send, stt=FakeSTT(), tts=FakeTTS(), provider=ScriptedProvider([]), retrieve=None)
        brain.state.outcome = "not_interested"
        finalize_call(cfg, store, call_id, session, brain, "+447700900123")
        cut = store.start_call("outbound", "", "+447700900124")
        store.set_call_brief(cut, brief)
    recover_interrupted_calls(cfg)
    assert _outbox() == []
    assert mock_paths(crm_on) == []
    # A CRM call in the same set-up still queues (the CRM path is unchanged).
    with Store(cfg.db_path) as store:
        other = store.start_call("outbound", "", "+447700900999")
        store.set_call_brief(other, {"applicant_id": 5, "campaign_id": 2})
    recover_interrupted_calls(cfg)
    assert _outbox() == [other]


# ── the call itself ──────────────────────────────────────────────────────────────
def test_outreach_prompt_script_budget_and_transfer_target(crm_off):
    from xplogent.voip.service import build_session

    cfg = load_config()
    save_user_config({"voip": {"template": "kingsbury_outbound_screener",
                               "fields": [{"name": "email", "label": "email", "required": True}]}})
    cfg = load_config()
    brief = {"source": "upload", "no_crm": True, "campaign_id": 1, "campaign_item_id": 1,
             "candidate": {"name": "Sarah Khan", "first_name": "Sarah"}, "transfer_to": "201",
             "campaign_script": "We have care roles near you. Are you looking for work right now?"}

    async def send(_b):
        return None

    async def xfer(_r):
        return None

    async def kb(q, **_kw):
        return []

    with Store(cfg.db_path) as store:
        session, _id, brain = build_session(
            cfg, store, {"direction": "outbound", "to": "+447700900123", "transport": "sip", "brief": brief},
            send_audio=send, transfer=xfer, stt=FakeSTT(), tts=FakeTTS(), provider=ScriptedProvider([]),
            retrieve=kb)
    system = brain._system([])
    assert brain.outreach and brain.can_transfer
    assert OUTREACH_RULES in system and "you don't\n  have those details" in system
    assert "SCRIPT (the campaign owner's outreach script" in system and "care roles near you" in system
    assert "Kingsbury" not in system                    # the global template is not used here
    assert [s.name for s in brain.fields.specs] == ["caller_name"]             # optional, never holds it open
    assert not any(s.required for s in brain.fields.specs)
    assert session.greeting.startswith("Good ") and "AI assistant" in session.greeting and "Sarah" in session.greeting
    brain.sentences_said = 20
    assert "SENTENCE BUDGET" not in brain._system([])    # no cap unless the campaign sets one
    brain.max_sentences = 6
    brain.sentences_said = 4
    assert "SENTENCE BUDGET: 4 said, 2 left" in brain._system([])
    brain.sentences_said = 6
    assert "used up" in brain._system([])
    # A CRM / ordinary outbound call is unchanged.
    with Store(cfg.db_path) as store:
        _s, _i, other = build_session(cfg, store, {"direction": "outbound", "to": "+447700900999", "transport": "sip"},
                                      send_audio=send, stt=FakeSTT(), tts=FakeTTS(), provider=ScriptedProvider([]),
                                      retrieve=kb)
    assert not other.outreach and "OUTREACH" not in other._system([])


async def test_an_interested_reply_transfers_within_the_sentence_budget(crm_off):
    """A scripted outreach conversation: short replies, then the transfer on interest."""
    from xplogent.voip.service import build_session

    cfg = load_config()
    brief = {"source": "upload", "no_crm": True, "campaign_id": 1, "campaign_item_id": 1,
             "candidate": {"name": "Sarah Khan", "first_name": "Sarah"}, "transfer_to": "201",
             "campaign_script": "We have care roles near you. Are you looking for work?"}
    provider = ScriptedProvider([
        Message(role=Role.ASSISTANT, content="Thanks Sarah. We have care roles near you: are you looking for work?"),
        Message(role=Role.ASSISTANT, content="Great, I'll put you through to a colleague now.",
                tool_calls=[ToolCall(id="t1", name="transfer_to_human", arguments={"reason": "interested"})]),
        Message(role=Role.ASSISTANT, content=""),          # nothing more after the hand-over
    ])
    transfers = []

    async def send(_b):
        return None

    async def xfer(reason):
        transfers.append(reason)

    with Store(cfg.db_path) as store:
        session, call_id, brain = build_session(
            cfg, store, {"direction": "outbound", "to": "+447700900123", "transport": "sip", "brief": brief},
            send_audio=send, transfer=xfer, stt=FakeSTT(), tts=FakeTTS(), provider=provider, retrieve=None,
            realtime=False, listen_first=False)
        await session.start()                           # the opening line (identity + disclosure)
        for _ in range(100):
            if session._greeting_task is None or session._greeting_task.done():
                break
            await asyncio.sleep(0.02)
        await session.on_text("Yes, this is Sarah.")
        await _settle(session)
        await session.on_text("Yes, I am looking.")
        await _settle(session)
        for _ in range(100):
            if transfers:
                break
            await asyncio.sleep(0.02)
        turns = [t for s_, t in store._query("SELECT speaker, text FROM call_turns WHERE call_id=? ORDER BY id",
                                               (call_id,)) if s_ == "agent"]
        await session.stop()
    said = " ".join(turns)
    sentences = [x for x in re.split(r"(?<=[.?!])\s+", said) if x.strip()]
    assert transfers == ["interested"] and brain.state.transfer          # put through on interest
    assert 4 <= len(sentences) <= 6, sentences                          # greeting + two short replies
    assert brain.sentences_said <= 6
    assert not any(w in said.lower() for w in ("£", "per hour", "salary"))      # no job data stated


async def _settle(session):
    for _ in range(200):
        if session._turn_task is None or session._turn_task.done():
            return
        await asyncio.sleep(0.01)


# ── transfer to an extension or a queue over SIP ────────────────────────────────
from tests.test_sip import _register, _until, rig  # noqa: E402,F401 - the SIP test rig (fixture)


@pytest.mark.parametrize("target", ["201", "600"])
async def test_the_ai_transfers_to_the_campaign_extension_or_queue(rig, target):  # noqa: F811
    trunk, pbx, rtp, rtp_port, service = rig
    await _register(trunk, pbx)
    brief = {"source": "upload", "no_crm": True, "campaign_id": 1, "campaign_item_id": 1,
             "candidate": {"name": "Sarah Khan", "first_name": "Sarah"}, "transfer_to": target,
             "campaign_script": "Care roles near you: interested?"}
    dialing = asyncio.create_task(trunk.dial("+447700900123", {"test": True, "brief": brief}))
    inv, addr = await pbx.expect(lambda m: m.method == "INVITE")
    pbx.send(pbx.reply(inv, 180, "Ringing", to_tag="far"), addr)
    assert (await dialing)["ok"]
    sdp = (f"v=0\r\nc=IN IP4 127.0.0.1\r\nm=audio {rtp_port} RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\n").encode()
    pbx.send(pbx.reply(inv, 200, "OK", to_tag="far", body=sdp,
                       extra=[("Contact", "<sip:+447700900123@127.0.0.1>")]), addr)
    await pbx.expect(lambda m: m.method == "ACK")
    await _until(lambda: service.active)
    live = next(iter(service.active.values()))
    assert live.brain.outreach and live.brain.can_transfer
    asyncio.create_task(live.session.transfer_cb("interested"))     # what the agent's transfer runs
    refer, addr = await pbx.expect(lambda m: m.method == "REFER")
    assert refer.get("Refer-To") == f"<sip:{target}@127.0.0.1>"      # the campaign's, not +15550100000
    pbx.send(pbx.reply(refer, 202, "Accepted"), addr)
    await live.session.stop()


def test_the_e164_transfer_path_is_unchanged():
    from xplogent.voip.control import resolve_transfer_number

    v = {"transfer_number": "+15550100000"}
    assert resolve_transfer_number(v, transport="sip") == "+15550100000"
    assert resolve_transfer_number(v, "201", transport="sip") == "201"
    assert resolve_transfer_number(v, "600", transport="telnyx") == ""      # Telnyx can't route a queue
    assert resolve_transfer_number(v, "+447700900999", transport="telnyx") == "+447700900999"


# ── recruiter callbacks: listed for a person, never dialled by us ──────────────────
async def test_recruiter_callbacks_are_listed_and_never_auto_dialled(crm_off):
    from xplogent.voip.service import VoipService, build_session, finalize_call

    cfg = load_config()

    async def send(_b):
        return None

    with Store(cfg.db_path) as store:
        session, call_id, brain = build_session(
            cfg, store, {"direction": "outbound", "to": "+447700900123", "transport": "sip",
                         "brief": {"source": "upload", "no_crm": True, "campaign_id": 1, "campaign_item_id": 1,
                                   "candidate": {"name": "Sarah Khan", "first_name": "Sarah"}}},
            send_audio=send, stt=FakeSTT(), tts=FakeTTS(), provider=ScriptedProvider([]), retrieve=None)
        st = brain.state
        st.callback, st.callback_who, st.callback_at = "tomorrow at 5 pm (a recruiter will call)", "recruiter", \
            "2026-12-08T17:00:00+00:00"
        st.callback_note, st.outcome = "wants to talk about nights", "recruiter_callback"
        finalize_call(cfg, store, call_id, session, brain, "+447700900123")
        store.add_scheduled_callback(99, "+447700900555", time.time() - 60, via="sip", spoken="now", who="ai")
        # Make the recruiter one due too: it still must not be dialled.
        store._write("UPDATE scheduled_callbacks SET at=? WHERE who='recruiter'", (time.time() - 60,))

    rows = _client().get("/voip/callbacks").json()["callbacks"]
    rec = next(r for r in rows if r["who"] == "recruiter")
    assert rec["phone"] == "+447700900123" and rec["name"] == "Sarah Khan"
    assert rec["note"] == "wants to talk about nights" and rec["status"] == "pending" and rec["spoken"]

    svc = VoipService()
    dialled = []

    async def fake_dial(number, cfg=None, **kw):
        dialled.append(number)
        return {"ok": True, "call_id": 1}

    svc.dial = fake_dial
    await svc.run_due_callbacks(cfg)
    assert dialled == ["+447700900555"]                 # the AI's own callback only
    r = _client().post(f"/voip/callbacks/{rec['id']}/done").json()
    assert r["ok"]
    assert next(x for x in _client().get("/voip/callbacks").json()["callbacks"] if x["id"] == rec["id"])["status"] == "done"
    assert _outbox() == []
