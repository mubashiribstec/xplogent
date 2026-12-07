"""Campaign scripts as the owner writes them ([Candidate Name], [Your Name], "Good
morning/afternoon"), the outreach opening line (disclosure always in it), the someone-else-
answered rules, the optional sentence cap, the knowledge base on outreach calls, and testing a
campaign (browser and phone) with no dial lock, no counting and no change to the list."""

from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from tests.conftest import ScriptedProvider
from tests.test_dialler import TOKEN
from tests.test_voip import FakeSTT, FakeTTS
from xplogent.core.config import load_config, save_user_config
from xplogent.memory.store import Store
from xplogent.providers.base import Message, Role, ToolCall
from xplogent.voip import alerts, crm
from xplogent.voip import service as service_mod
from xplogent.voip.brain import IDENTITY_RULES, OUTREACH_IDENTITY_RULES, OUTREACH_RULES
from xplogent.voip.mock_crm import MockCRM, create_app
from xplogent.voip.service import outreach_opening, render_script, time_of_day

KINGSBURY = """Good morning/afternoon, may I speak with [Candidate Name] please?
Hi [Name], my name is [Your Name], calling from Kingsbury Personnel Recruitment. I hope you're doing well today.
(Additional: We are a Recruitment Company and we recruit nurses for a number of healthcare settings across the UK)
I'm calling because I just came across your CV online and I wanted to check whether you're currently open to options?
1. If they say "I'm not looking for a job": "Absolutely, I completely understand. I'm not calling to suggest that
you need to leave your current position. I just wanted to check whether you'd be open to hearing about something if
it was potentially better suited to you."
2. If they say "I'm happy where I am": "That's good to hear. Just out of curiosity, if something came up with better
pay, better location or more suitable shifts, would you ever consider looking?\""""

LONDON = {"company": "Kingsbury Personnel", "calling_hours": {"timezone": "Europe/London"}}


def _at(hour):
    return datetime(2026, 12, 8, hour, 5, tzinfo=ZoneInfo("Europe/London"))


# ── placeholders and the opening line ─────────────────────────────────────────────
def test_the_script_placeholders_become_this_calls_words():
    out = render_script(KINGSBURY, full_name="Sarah Khan", first_name="Sarah", agent_name="Emma",
                        company="Kingsbury Personnel", tod="afternoon")
    assert out.startswith("Good afternoon, may I speak with Sarah Khan please?")
    assert "Hi Sarah, my name is Emma, Kingsbury Personnel's AI assistant, calling from" in out
    assert "[" not in out.split("(Additional")[0]                 # every placeholder filled
    nameless = render_script("Hi [Name], I'm [Your Name].", company="Acme", tod="morning")
    assert nameless == "Hi the person who registered with us, I'm Acme's AI assistant."
    assert [time_of_day(LONDON, _at(h)) for h in (9, 12, 17, 18, 23)] == \
        ["morning", "afternoon", "afternoon", "evening", "evening"]


@pytest.mark.parametrize("opening,hour,recorded,want", [
    ("", 10, True, "Good morning, this is Emma, Kingsbury Personnel's AI assistant, on a recorded line. "
                   "May I speak with Sarah Khan please?"),
    ("Good morning/afternoon, may I speak with [Candidate Name] please?", 15, True,
     "Good afternoon, this is Emma, Kingsbury Personnel's AI assistant, on a recorded line. "
     "May I speak with Sarah Khan please?"),
    ("May I speak with [Name]?", 15, False,
     "Hello, this is Emma, Kingsbury Personnel's AI assistant. May I speak with Sarah?"),
    ("Hi, I'm [Your Name]. Is that [Name]?", 15, True,
     "Hi, I'm Emma, Kingsbury Personnel's AI assistant. Is that Sarah? This call is recorded."),
])
def test_the_opening_line_always_carries_the_disclosure(opening, hour, recorded, want):
    v = {**LONDON, "recording": {"enabled": recorded}}
    brief = {"opening": opening, "agent_name": "Emma", "candidate": {"name": "Sarah Khan", "first_name": "Sarah"}}
    assert outreach_opening(v, brief, _at(hour)) == want


# ── the call ──────────────────────────────────────────────────────────────────────
def _brief(**kw):
    return {"source": "upload", "no_crm": True, "campaign_id": 1, "campaign_item_id": 1, "transfer_to": "201",
            "candidate": {"name": "Sarah Khan", "first_name": "Sarah"}, "agent_name": "Emma",
            "campaign_script": KINGSBURY, **kw}


def _build(brief, provider=None, retrieve=None):
    from xplogent.voip.service import build_session

    async def send(_b):
        return None

    async def xfer(_r):
        return None

    async def no_kb(q, **_kw):
        return []

    cfg = load_config()
    with Store(cfg.db_path) as store:
        return build_session(cfg, store, {"direction": "outbound", "to": "+447700900123", "transport": "sip",
                                          "brief": brief},
                             send_audio=send, transfer=xfer, stt=FakeSTT(), tts=FakeTTS(),
                             provider=provider or ScriptedProvider([]), retrieve=retrieve or no_kb)


def test_outreach_rules_identity_and_the_rendered_script():
    save_user_config({"voip": {"company": "Kingsbury Personnel"}})
    session, _id, brain = _build(_brief())
    system = brain._system([])
    assert OUTREACH_RULES in system and "Follow the SCRIPT step by step" in system
    assert "Questions about the company: answer in one sentence from the KNOWLEDGE" in system
    assert OUTREACH_IDENTITY_RULES.format(name="Sarah") in system
    assert IDENTITY_RULES.format(name="Sarah") not in system         # outreach has its own
    assert "Hi Sarah, my name is Emma, Kingsbury Personnel's AI assistant" in system
    assert "SENTENCE BUDGET" not in system
    assert session.greeting.startswith("Good ") and "May I speak with Sarah Khan please?" in session.greeting
    brain.state.fields_done = True
    assert brain.fields.specs[0].name == "caller_name" and not brain.fields.specs[0].required
    assert "end_call" not in (brain.fields.missing_required() if hasattr(brain.fields, "missing_required") else [])


def test_the_optional_sentence_cap():
    _s, _i, brain = _build(_brief(max_sentences=8))
    brain.sentences_said = 5
    assert "SENTENCE BUDGET" not in brain._system([])
    brain.sentences_said = 6
    assert "SENTENCE BUDGET: 6 said, 2 left" in brain._system([])
    brain.sentences_said = 8
    assert "used up" in brain._system([])


async def test_outreach_turns_search_the_knowledge_base():
    asked = []

    async def kb(q, **_kw):
        asked.append(q)
        return ["[source: About us]\nKingsbury Personnel recruits nurses across the UK."]

    _s, _i, brain = _build(_brief(), provider=ScriptedProvider([
        Message(role=Role.ASSISTANT, content="We recruit nurses across the UK.")]), retrieve=kb)
    said = [s async for s in brain.respond("Who are Kingsbury Personnel?")]
    assert asked == ["Who are Kingsbury Personnel?"] and said == ["We recruit nurses across the UK."]


# ── testing a campaign ────────────────────────────────────────────────────────────
@pytest.fixture
def crm_on(monkeypatch):
    monkeypatch.setenv("TEST_CRM_TOKEN", TOKEN)
    save_user_config({"voip": {"enabled": True, "company": "Kingsbury Personnel", "calling_hours": {"enabled": False},
                               "transfer_number": "+15550100000", "test_numbers": ["+447700900999"],
                               "crm": {"enabled": True, "base_url": "https://crm.example.com",
                                       "api_token_env": "TEST_CRM_TOKEN"}}})
    state = MockCRM(TOKEN)
    crm.set_transport(httpx.ASGITransport(app=create_app(TOKEN, state)))
    crm._LOOKUP_CACHE.clear()
    alerts.reset()
    yield state
    crm.set_transport(None)


def _client():
    from fastapi.testclient import TestClient

    from xplogent.interfaces.api.server import create_app as api

    return TestClient(api())


def _campaign(**kw):
    fields = {"name": "Nurses", "source": "upload", "line": "extension", "consent_basis": "applied",
              "transfer_to": "201", "script": KINGSBURY, "agent_name": "Emma", **kw}
    with Store(load_config().db_path) as s:
        cid = s.create_campaign(fields)
        s.add_campaign_items(cid, [{"applicant_id": None, "phone": "+447700900123", "name": "Real Person",
                                    "brief": {"source": "upload", "no_crm": True}}])
        return cid, s.list_items(cid)[0]


def test_a_browser_campaign_test_dials_nothing_and_changes_nothing(crm_on, monkeypatch):
    from xplogent.interfaces.api import deps

    cid, item = _campaign()
    replies = [Message(role=Role.ASSISTANT, content="Wonderful, I'll put you through to a colleague now.",
                       tool_calls=[ToolCall(id="t1", name="transfer_to_human", arguments={"reason": "interested"})]),
               Message(role=Role.ASSISTANT, content="")]
    monkeypatch.setattr(deps, "build_provider", lambda spec, **kw: ScriptedProvider(list(replies)))

    async def no_knowledge(q, **_kw):
        return []

    monkeypatch.setattr(service_mod, "_make_retriever", lambda cfg, store, k: no_knowledge)
    msgs = []
    with _client().websocket_connect("/ws/voip/test") as ws:
        ws.send_text(json.dumps({"type": "start", "voice": False, "campaign_id": cid, "name": "Test Nurse"}))
        started = json.loads(ws.receive_text())
        assert started["type"] == "started" and started["campaign"] == "Test Nurse"
        first = json.loads(ws.receive_text())
        assert first["speaker"] == "agent" and "AI assistant" in first["text"]
        assert "May I speak with Test Nurse please?" in first["text"]          # the agent opens, outbound
        ws.send_text(json.dumps({"type": "text", "text": "Yes, I'd be open to options."}))
        for _ in range(30):                                  # bounded: a bug can't hang the suite
            msg = json.loads(ws.receive_text())
            msgs.append(msg)
            if msg["type"] in ("transfer", "ended"):
                break
        assert msg["type"] == "transfer", msgs
        for _ in range(30):
            if msg["type"] == "ended":
                break
            msg = json.loads(ws.receive_text())
    transfer = next(m for m in msgs if m["type"] == "transfer")
    assert transfer["to"] == "201"                                          # the campaign's, not the global one
    with Store(load_config().db_path) as s:
        call = s.get_call(started["call_id"])
        after = s.get_item(item["id"])
    assert call["test"] == 1 and call["brief"]["test_campaign"] and "campaign_item_id" not in call["brief"]
    assert (after["state"], after["attempts"], after["last_call_id"]) == ("queued", 0, None)
    assert crm_on.requests == []                                            # no lookup, no dial lock


async def test_a_phone_test_uses_the_campaign_script_as_a_test(crm_on, monkeypatch):
    from xplogent.voip.service import get_service

    cid, item = _campaign()
    seen = []

    async def fake_dial(number, cfg=None, **kw):
        seen.append((number, kw))
        return {"ok": True, "state": "ringing"}

    monkeypatch.setattr(get_service(), "dial", fake_dial)
    r = _client().post(f"/voip/campaigns/{cid}/test-call", json={"number": "+447700900999", "name": "Me"}).json()
    assert r["ok"]
    number, kw = seen[0]
    assert number == "+447700900999" and kw["test"] is True and kw["via"] == "extension"
    b = kw["brief"]
    assert b["test_campaign"] and b["transfer_to"] == "201" and b["agent_name"] == "Emma"
    assert "campaign_item_id" not in b and "lock_token" not in b and b["candidate"]["name"] == "Me"
    assert "number" in _client().post(f"/voip/campaigns/{cid}/test-call", json={}).json()["error"]


async def test_the_real_dial_path_refuses_a_number_that_isnt_a_test_number(crm_on):
    from xplogent.voip.dialler import campaign_brief
    from xplogent.voip.service import VoipService

    cid, _item = _campaign()
    with Store(load_config().db_path) as s:
        c = s.get_campaign(cid)
    res = await VoipService().dial("+447700900555", load_config(), test=True, via="extension",
                                   brief=campaign_brief(c, {"candidate": {"name": "X"}}, test=True))
    assert not res["ok"] and res.get("test_policy")
    assert crm_on.requests == []


def test_new_campaign_fields_are_validated(crm_on):
    c = _client()
    r = c.post("/voip/campaigns", json={"source": "upload", "name": "N", "consent_basis": "applied",
                                        "transfer_to": "201", "agent_name": "  Emma   Jones ",
                                        "opening": "Good morning/afternoon, may I speak with [Candidate Name]?",
                                        "max_sentences": 99}).json()["campaign"]
    assert r["agent_name"] == "Emma Jones" and r["max_sentences"] == 30 and r["opening"].startswith("Good")
    r2 = c.patch(f"/voip/campaigns/{r['id']}", json={"max_sentences": 0}).json()["campaign"]
    assert r2["max_sentences"] == 0
    assert "too long" in c.patch(f"/voip/campaigns/{r['id']}", json={"opening": "x" * 301}).json()["error"]
    assert "number" in c.patch(f"/voip/campaigns/{r['id']}", json={"max_sentences": "lots"}).json()["error"]


def test_a_crm_campaign_test_brief_carries_the_vacancy():
    from xplogent.voip.dialler import campaign_brief

    c = {"id": 3, "source": "crm", "sale_id": 45, "sale": {"job_title": "Nurse", "salary": "£25"}}
    b = campaign_brief(c, {"candidate": {"name": "Sarah"}, "campaign_item_id": 9, "lock_token": "x"}, test=True)
    assert b["sale"]["salary"] == "£25" and b["sale_id"] == 45 and b["test_campaign"]
    assert "campaign_item_id" not in b and "lock_token" not in b and "no_crm" not in b
