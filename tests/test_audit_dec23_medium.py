"""Audit 23 Dec 2026, medium and small findings: regression tests on the path real calls take."""

from __future__ import annotations

import asyncio
import time

import pytest

from tests.conftest import ScriptedProvider
from tests.test_dialler import FakeService
from tests.test_realtime import DONE, FakeRealtime, audio, heard, make, said, until
from tests.test_standalone_campaigns import _client, _seed_upload, crm_off  # noqa: F401
from tests.test_voip import FakeTTS, make_session, settle, silence_mulaw, tone_mulaw
from xplogent.core.config import load_config, save_user_config
from xplogent.memory.store import Store
from xplogent.providers.base import Message, Role, ToolCall
from xplogent.voip import alerts
from xplogent.voip.dialler import Dialler, campaign_brief


def db():
    return Store(load_config().db_path)


def reply(text, *calls):
    return Message(role=Role.ASSISTANT, content=text,
                   tool_calls=[ToolCall(id=f"t{i}", name=n, arguments=a) for i, (n, a) in enumerate(calls)])


@pytest.fixture
def api(monkeypatch, crm_off):  # noqa: F811
    from xplogent.interfaces.api import deps

    monkeypatch.setattr(deps, "build_provider", lambda spec, **k: ScriptedProvider([]))
    return _client()


# ── B3: what a campaign says now, not what it said when the person was queued ─────────────
def test_cleared_opening_and_answers_reach_people_already_dialled():
    old = campaign_brief({"id": 1, "source": "crm", "sale_id": 45, "sale": {"salary": "£12"}, "opening": "Old line",
                          "agent_name": "Amy", "faq": [{"q": "Pay?", "a": "£12"}]}, {"candidate": {"name": "Sarah"}})
    now = campaign_brief({"id": 1, "source": "crm", "sale_id": 45, "sale": {"salary": "£13"}, "opening": "",
                          "faq": []}, old)
    assert not now.get("opening") and not now.get("agent_name") and not now.get("faq")
    assert now["sale"] == {"salary": "£13"} and now["candidate"] == {"name": "Sarah"}
    kept = campaign_brief({"id": 1, "source": "crm", "sale_id": 45, "sale": {}}, old)
    assert kept["sale"] == {"salary": "£12"}                 # nothing newer known: keep what we have


# ── B5: your own extension and test numbers may be rung again and again ───────────────────
async def test_own_test_numbers_are_not_held_to_two_calls_a_day(crm_off):  # noqa: F811
    save_user_config({"voip": {"test_numbers": ["+447700900100"]}})
    cid = _seed_upload(2)
    with db() as s:
        for it in s.list_items(cid):
            for _ in range(2):
                call = s.start_call("outbound", "", it["phone"])
                s.set_call_brief(call, {"campaign_id": cid, "campaign_item_id": it["id"]})
    svc = FakeService()
    await Dialler(svc).tick()
    assert [n for n, _ in svc.dialled] == ["+447700900100"]          # the other waits for tomorrow


# ── B6: a promised campaign callback is never silently missed ─────────────────────────────
@pytest.mark.parametrize("enabled", [0, 1])
async def test_an_overdue_campaign_callback_goes_to_a_person(crm_off, enabled):  # noqa: F811
    cid = _seed_upload(2, enabled=enabled)
    now = time.time()
    with db() as s:
        late, soon = s.list_items(cid)[:2]
        s.update_item(late["id"], {"state": "retry_wait", "last_outcome": "callback", "next_at": now - 7 * 3600})
        s.update_item(soon["id"], {"state": "retry_wait", "last_outcome": "callback", "next_at": now + 3600})
    svc = FakeService()
    await Dialler(svc).tick()
    await Dialler(svc).tick()
    with db() as s:
        rows = s.list_callbacks()
        assert s.get_item(late["id"])["state"] == "done" and s.get_item(soon["id"])["state"] == "retry_wait"
    assert len(rows) == 1 and rows[0]["who"] == "recruiter" and rows[0]["phone"] == late["phone"]
    assert late["phone"] not in [n for n, _ in svc.dialled]
    assert any("callback" in a["kind"] for a in alerts.recent(10))


# ── B7: a goodbye the caller talks over doesn't hang up on them ───────────────────────────
@pytest.mark.parametrize("why", ["quick close", "silence"])
async def test_a_caller_talking_over_the_automatic_goodbye_stays_on_the_line(why):
    session, _s, _c, _t, hung = make_session(ScriptedProvider([]), tts=FakeTTS(delay=0.05, chunks=8),
                                             idle_prompt_s=100, idle_hangup_s=1, quick_close_s=1)
    session._last_activity = time.time() - 50
    if why == "quick close":
        session.idle_hangup_s = 1000
        session.brain.state.closing_since = time.time() - 50
    tick = asyncio.create_task(session._watch_tick())
    await asyncio.sleep(0.1)
    await session.on_audio(tone_mulaw(300))                         # still talking when it ends
    assert await tick is False and not hung and not session.finished.is_set()
    await session.on_audio(silence_mulaw(300))
    await settle(session)
    await session.stop()


async def test_realtime_interrupted_goodbye_keeps_the_call():
    async with FakeRealtime([audio(b"\x10" * 24000), said("Goodbye!"),
                             {"type": "response.function_call_arguments.done", "name": "end_call",
                              "call_id": "c1", "arguments": "{}"}, DONE],
                            [said("Sure, what is it?"), DONE]) as rt:
        session, _s, _c, turns, hung = make(rt.url)
        await session.start()
        await until(lambda: session._greeting_task.done())
        session.realtime = True
        await rt.push(heard("that's all, thanks"))
        await until(lambda: session.brain.state.end)
        await rt.push({"type": "input_audio_buffer.speech_started"})
        await until(lambda: any(e["kind"] == "barge_in" for e in session.timeline))
        await rt.push(heard("oh wait, one more question"))
        await until(lambda: ("agent", "Sure, what is it?") in turns)
        await asyncio.sleep(0.2)
        assert not hung and not session.finished.is_set()
        await session.stop()


# ── B8: a key pressed before we speak still gets the AI disclosure first ──────────────────
async def test_a_key_before_the_greeting_hears_the_greeting_first():
    tts = FakeTTS()
    session, _s, _c, _t, _h = make_session(ScriptedProvider([reply("You pressed one.")]), tts=tts, listen_first=True,
                                           hello_wait_s=30, greeting="You're speaking with an AI assistant.",
                                           dtmf_gap_s=0.05)
    await session.start()
    await session.on_dtmf("1")
    await asyncio.sleep(0.2)
    await settle(session)
    assert tts.spoken == ["You're speaking with an AI assistant.", "You pressed one."]
    await session.stop()


# ── B9: no dead air or second goodbye after the call has ended itself ─────────────────────
@pytest.mark.parametrize("text,tool,rounds", [
    ("Thanks for your time, goodbye!", "end_call", 1),
    ("Let me connect you with a colleague now.", "transfer_to_human", 1),
    ("Let me check that.", "end_call", 2),                        # no goodbye yet: the model says one
    ("", "end_call", 2),
])
async def test_the_model_isnt_asked_again_after_the_goodbye(text, tool, rounds):
    from xplogent.voip.brain import CallBrain

    prov = ScriptedProvider([reply(text, (tool, {})), reply("Goodbye again.")])
    calls = []
    stream = prov.stream

    def counted(*a, **k):
        calls.append(1)
        return stream(*a, **k)
    prov.stream = counted
    brain = CallBrain(prov)
    out = [s async for s in brain.respond("that's all")]
    assert len(calls) == rounds and ("Goodbye again." in out) == (rounds == 2)


# ── B10: training on a call never spreads who the caller was ──────────────────────────────
def test_a_call_added_to_training_has_no_personal_details(api):
    from pathlib import Path

    with db() as s:
        call = s.start_call("outbound", "", "+447700900123")
        s.set_call_brief(call, {"candidate": {"name": "Sarah Khan", "first_name": "Sarah"}})
        s.set_call_cdr(call, caller_name="Sarah Khan")
        for who, text in (("agent", "Hi Sarah, are you looking for work?"),
                          ("caller", "Yes, I'm Sarah Khan, call 07700 900123 or s.khan@example.com, I'm in LS6 2AB"),
                          ("caller", "My name is Priya Patel actually, and I want nights.")):
            s.add_call_turn(call, who, text)
    first = api.post(f"/voip/calls/{call}/training").json()
    again = api.post(f"/voip/calls/{call}/training").json()
    assert first["ok"] and again["item_id"] == first["item_id"]          # clicked twice: one entry
    with db() as s:
        text = Path(s.get_training_item(first["item_id"])["path"]).read_text(encoding="utf-8")
    for private in ("Sarah", "Khan", "Priya", "Patel", "07700", "example.com", "LS6"):
        assert private not in text, private
    assert "looking for work" in text and "I want nights" in text


# ── B11: the realtime API takes one reply at a time ───────────────────────────────────────
async def test_realtime_waits_for_the_reply_to_finish_before_asking_for_the_next():
    tool = {"type": "response.function_call_arguments.done", "name": "search_knowledge", "arguments": '{"query":"x"}'}
    async with FakeRealtime([{**tool, "call_id": "c1"}, {**tool, "call_id": "c2"}],
                            [said("Here you go."), DONE]) as rt:
        session, _s, _c, turns, _h = make(rt.url)
        await session.start()
        await until(lambda: session._greeting_task.done())
        await rt.push(heard("what about x and y?"))
        await until(lambda: len(rt.sent("conversation.item.create")) == 2)
        await asyncio.sleep(0.1)
        assert len(rt.sent("response.create")) == 1                      # the first reply isn't done yet
        await rt.push(DONE)
        await until(lambda: ("agent", "Here you go.") in turns)
        assert len(rt.sent("response.create")) == 2                      # one follow-up for both lookups
        await session.stop()


async def test_a_refused_realtime_reply_doesnt_silence_the_agent():
    async with FakeRealtime([{"type": "error", "error": {"message": "server error"}}], [said("Hi."), DONE]) as rt:
        session, _s, _c, turns, _h = make(rt.url)
        await session.start()
        await until(lambda: session._greeting_task.done())
        await rt.push(heard("hello?"))
        await until(lambda: any(e["kind"] == "realtime_error" for e in session.timeline))
        await rt.push(heard("are you there?"))
        await until(lambda: ("agent", "Hi.") in turns)
        await session.stop()


# ── B12: a session refresh or hold leaves the audio path alone ────────────────────────────
def test_a_sip_refresh_or_hold_keeps_the_audio_flowing():
    from xplogent.voip.telephony.rtp import RtpStream

    rtp = RtpStream()
    rtp.signal_hosts = {"198.51.100.1"}
    rtp.renegotiate("10.0.0.5", 4000)                               # behind NAT: private address in the SDP
    rtp._expect_until = 0
    assert rtp._source_ok(("198.51.100.1", 5555)) and rtp.remote == ("198.51.100.1", 5555)
    rtp.refresh("10.0.0.5", 4000)                                   # session refresh, nothing changed
    assert rtp.latched and rtp.remote == ("198.51.100.1", 5555)
    rtp.refresh("0.0.0.0", 4000)                                    # old-style hold
    assert rtp.latched and rtp.remote == ("198.51.100.1", 5555)
    rtp.refresh("10.0.0.9", 4100)                                   # really moved
    assert not rtp.latched and rtp.remote == ("10.0.0.9", 4100)


# ── B13: a real question finds the page that answers it ───────────────────────────────────
def test_keyword_search_works_with_ordinary_questions():
    with db() as s:
        for title, text in (("pay", "Night shift pay is paid weekly every Friday."),
                            ("car", "You need a driving licence for community roles."),
                            ("office", "Our office is open on weekdays.")):
            s.add_chunk(s.add_document(title, title, title), 0, text, [])

        def find(q):
            return [s.doc_title(r["doc_id"]) for r in s.search_chunks_fts(q)]
        assert find("When do I get paid for night shifts?") == ["pay"]
        assert find("Do I need a licence?") == ["car"]
        assert find("What is the weather like on Mars?") == []
        assert find("office") == ["office"]


# ── small ones ────────────────────────────────────────────────────────────────────────────
async def test_a_callback_to_someone_who_opted_out_is_dropped_quietly():
    from xplogent.voip.service import VoipService

    save_user_config({"voip": {"enabled": True, "from_number": "+441130000000"}})
    with db() as s:
        s.add_scheduled_callback(1, "+447700900123", time.time() - 60, via="telnyx", spoken="Friday")
        s.add_dnc("+447700900123", "asked")
    await VoipService().run_due_callbacks()
    with db() as s:
        row = s.list_callbacks()[0]
    assert row["status"] == "cancelled" and "do-not-call" in row["detail"]
    assert not [a for a in alerts.recent(10) if a["kind"] == "callback_failed"]


def test_a_deleted_training_document_leaves_no_dead_link(api):
    with db() as s:
        doc = s.add_document("voip-training:1", "x", "x", "text")
        item = s.add_training_item("doc", "x.txt", "/nowhere", 1)
        s.update_training_item(item, doc_id=doc, status="ready", chunks=1)
        s.delete_document(doc)
        assert s.get_training_item(item)["doc_id"] is None


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf", "1e400"])
def test_a_nonsense_campaign_filter_is_ignored(api, bad):
    for page in ("cdr", "cdr.csv"):
        assert api.get(f"/voip/{page}?campaign_id={bad}&from={bad}&to={bad}").status_code == 200


async def test_a_telnyx_call_without_audio_is_hung_up_and_tried_again(crm_off, monkeypatch):  # noqa: F811
    from xplogent.voip.service import VoipService

    save_user_config({"voip": {"from_number": "+441130000000", "connection_id": "c",
                               "public_url": "https://example.com"}})
    cid = _seed_upload(1, line="telnyx")
    svc = VoipService()
    hung = []

    class Client:
        async def start_stream(self, ccid, url):
            raise RuntimeError("422 bad stream")

        async def hangup(self, ccid):
            hung.append(ccid)

        async def aclose(self):
            pass

    async def dial(number, meta, v):
        svc.telnyx._remember(svc.telnyx.outbound, "cc-1", meta)
        return {"ok": True}
    svc.telnyx.dial = dial
    monkeypatch.setattr(svc.telnyx, "_client", lambda v: Client())
    await svc.dialler.tick()
    await svc.handle_webhook({"data": {"event_type": "call.answered", "payload": {"call_control_id": "cc-1"}}})
    await asyncio.sleep(0.3)
    with db() as s:
        it = s.list_items(cid)[0]
    assert hung == ["cc-1"] and it["state"] == "retry_wait" and it["attempts"] == 0


async def test_pages_that_read_the_database_dont_run_on_the_audio_thread():
    import inspect

    from xplogent.interfaces.api.routes import voip as r

    for page in (r.voip_campaigns, r.voip_campaign, r.voip_campaign_uploads, r.voip_callbacks, r.voip_calls,
                 r.voip_cdr, r.voip_call, r.voip_contacts):
        assert not inspect.iscoroutinefunction(page), page.__name__

