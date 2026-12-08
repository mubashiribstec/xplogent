"""Audit 8 Dec 2026, Phase 2: regression tests."""

from __future__ import annotations

import asyncio
import time

from tests.test_dialler import mock  # noqa: F401 - fixture
from tests.test_sip import rig  # noqa: F401 - fixture
from tests.test_standalone_campaigns import crm_off  # noqa: F401 - fixture
from xplogent.core.config import load_config, save_user_config
from xplogent.memory.store import Store
from xplogent.voip import alerts


# ── M21: a callback that fails for a passing reason is tried again ───────────
async def test_a_callback_failing_on_our_side_is_retried_not_dropped():
    from xplogent.voip.service import VoipService

    alerts.reset()
    save_user_config({"voip": {"enabled": True, "calling_hours": {"enabled": False}}})
    cfg = load_config()
    agreed = time.time() - 60
    with Store(cfg.db_path) as s:
        cid = s.add_scheduled_callback(7, "201", agreed, via="extension", spoken="now-ish")
    svc = VoipService()
    results = [{"ok": False, "error": "too many calls on the SIP extension line right now"},
               {"ok": False, "error": "call to 201: 404 Not Found"}]

    async def dialer(number, meta):
        return results.pop(0)
    svc.sip_extension_dialer = dialer
    await svc.run_due_callbacks(cfg)
    with Store(cfg.db_path) as s:
        row = next(r for r in s.list_callbacks() if r["id"] == cid)
    assert row["status"] == "pending" and row["at"] > time.time() + 500       # in 10 minutes
    assert abs(row["due_at"] - agreed) < 1                                   # lateness still counts from here
    await svc.run_due_callbacks(cfg, now=time.time() + 700)
    with Store(cfg.db_path) as s:
        row = next(r for r in s.list_callbacks() if r["id"] == cid)
    assert row["status"] == "failed"                                         # the callee's answer: final
    assert alerts.recent()[0]["kind"] == "callback_failed"


async def test_a_retried_callback_still_goes_missed_after_six_hours():
    from xplogent.voip.service import VoipService

    alerts.reset()
    save_user_config({"voip": {"enabled": True, "calling_hours": {"enabled": False}}})
    cfg = load_config()
    with Store(cfg.db_path) as s:
        cid = s.add_scheduled_callback(7, "201", time.time() - 7 * 3600, via="extension", spoken="this morning")
        s.reschedule_callback(cid, time.time() - 60, retry=True)
    svc = VoipService()

    async def dialer(number, meta):
        raise AssertionError("too late: must not dial")
    svc.sip_extension_dialer = dialer
    await svc.run_due_callbacks(cfg)
    with Store(cfg.db_path) as s:
        assert next(r for r in s.list_callbacks() if r["id"] == cid)["status"] == "missed"


# ── M17: an hours refusal waits instead of spinning every tick ───────────────
async def test_an_hours_refusal_waits_half_an_hour(mock):  # noqa: F811
    from tests.test_dialler import FakeService, campaign, items
    from xplogent.voip.dialler import Dialler

    cid = campaign()
    svc = FakeService({"ok": False, "error": "outside calling hours for Europe/London", "hours": True})
    d = Dialler(svc)
    await d.tick()
    it = items(cid)[123]
    assert it["state"] == "retry_wait" and it["attempts"] == 0 and it["next_at"] > time.time() + 1700
    asks = len(svc.dialled)
    await d.tick()
    assert len(svc.dialled) == asks + 1          # only the second candidate: the first one waits


# ── M16: the 7-day limit holds across campaigns at dial time ─────────────────
async def test_three_ai_calls_this_week_holds_a_queued_item(mock):  # noqa: F811
    from tests.test_dialler import FakeService, campaign, items
    from xplogent.voip.dialler import MAX_AI_ATTEMPTS_7D, Dialler

    cid = campaign()
    d = Dialler(FakeService())
    await d.refill(load_config(), {"id": cid, "sale_id": 45, "radius_km": 15})
    with Store(load_config().db_path) as s:          # another campaign rang Sarah 3 times since
        for _ in range(MAX_AI_ATTEMPTS_7D):
            call = s.start_call("outbound", "", "+447700900123")
            s.set_call_brief(call, {"campaign_id": 999, "applicant_id": 123})
    svc = FakeService()
    d.service = svc
    await d.tick()
    assert all(n != "+447700900123" for n, _ in svc.dialled)
    it = items(cid)[123]
    assert it["state"] == "retry_wait" and "7 days" in it["skip_reason"]


# ── the 2-a-day cap is per number, across upload lists ───────────────────────
async def test_two_a_day_counts_the_number_across_lists(crm_off):  # noqa: F811
    from tests.test_dialler import FakeService
    from tests.test_standalone_campaigns import _seed_upload
    from xplogent.voip.dialler import Dialler

    other = _seed_upload(1, name="Other list", enabled=0)
    cid = _seed_upload(1)
    with Store(load_config().db_path) as s:
        first = s.list_items(other)[0]
        for _ in range(2):
            call = s.start_call("outbound", "", first["phone"])
            s.set_call_brief(call, {"campaign_id": other, "campaign_item_id": first["id"], "no_crm": True})
    svc = FakeService()
    await Dialler(svc).tick()
    assert svc.dialled == []
    with Store(load_config().db_path) as s:
        assert "2 times today" in s.list_items(cid)[0]["skip_reason"]


# ── engine edge cases ────────────────────────────────────────────────────────
def _session(**kw):
    from tests.conftest import ScriptedProvider
    from tests.test_voip import FakeTTS, make_session

    return make_session(ScriptedProvider([]), tts=FakeTTS(), **kw)


async def test_silence_prompts_do_not_reset_the_silence_clock():
    """M8: the hang-up came after ~63 s instead of 30: each prompt restarted the clock."""
    session, _s, _c, turns, hung = _session(idle_prompt_s=10, idle_hangup_s=30, idle_max_prompts=2)
    quiet_since = time.time() - 11
    session._last_activity = quiet_since
    await session._watch_tick()                               # the first "are you still there?"
    await session.wait_idle(3)
    assert ("agent", "Are you still there?") in turns
    assert session._last_activity == quiet_since              # still counting from the caller's last word
    session._last_activity = time.time() - 31
    await session._watch_tick()
    await session.wait_idle(3)
    assert hung
    await session.stop()


async def test_quick_close_waits_for_a_talking_or_re_engaged_caller():
    """M4: quick close hung up while the caller was talking, after they re-engaged, mid-transfer."""
    session, _s, _c, _t, hung = _session()
    session.quick_close_s = 5
    session.brain.state.closing_since = time.time() - 60
    session._last_activity = time.time()                      # they just said something
    assert not await session._watch_tick() and not hung
    session._last_activity = time.time() - 60
    session.transfer_pending = True                           # a hand-off under way
    assert not await session._watch_tick() and not hung
    session.transfer_pending = False
    session.vad._active = True                                # talking right now
    assert not await session._watch_tick() and not hung
    session.vad._active = False
    assert await session._watch_tick() and hung               # quiet: now it closes
    await session.stop()


async def test_a_turn_cut_off_during_a_transfer_still_settles_it():
    """M5: a "Hello?" during a SIP REFER cancelled the turn and left the agent paused for good."""
    import asyncio

    session, *_ = _session()
    session.transfer_timeout_s = 0.3
    started = asyncio.Event()

    async def refer():
        started.set()
        await asyncio.sleep(10)                               # the PBX takes its time
    turn = asyncio.create_task(session.start_transfer(refer, "asked for a person"))
    await started.wait()
    turn.cancel()                                             # the caller spoke: the turn is cut
    await asyncio.gather(turn, return_exceptions=True)
    assert session.transfer_pending and session._transfer_timer is not None
    for _ in range(50):
        if not session.brain.paused:
            break
        await asyncio.sleep(0.02)
    assert not session.transfer_pending and not session.brain.paused     # resumed after the timeout
    assert session.brain.state.transfer_failed
    await session.stop()


async def test_words_said_over_the_greeting_are_not_lost():
    """M7: an utterance superseded before it was answered is kept for the next turn."""
    session, _s, _c, turns, _h = _session()
    session._unanswered = "This is Sarah."
    await session._turn(b"", None, text="What's the pay?")
    assert ("caller", "This is Sarah. What's the pay?") in turns
    assert session._unanswered == ""
    await session.stop()


# ── Voice Agent mode ─────────────────────────────────────────────────────────
async def test_voice_agent_hears_supervisor_notes():
    """M11: the hosted model never saw notes given after the call started."""
    from tests.test_voice_agent import FakeAgent, make, text, until

    async with FakeAgent() as fake:
        session, *_ = make(fake.url)
        await session.start()
        session.brain.instruct("Offer the Thursday interview slot.")
        await fake.play([text("user", "Hi, who is this?")])
        await until(lambda: bool(fake.sent("UpdatePrompt")))
        update = fake.sent("UpdatePrompt")[0]["prompt"]
        assert "Thursday interview slot" in update and "SUPERVISOR" in update
        await fake.play([text("user", "Okay.")])
        await asyncio.sleep(0.1)
        assert len(fake.sent("UpdatePrompt")) == 1            # only new notes are sent
        await session.stop()


async def test_voice_agent_keeps_reading_while_the_reply_plays():
    """M10: AgentAudioDone waited for playback inside the reader, so a barge-in went unheard."""
    from tests.test_voice_agent import DONE, FakeAgent, make

    async with FakeAgent() as fake:
        session, *_ = make(fake.url)
        await session.start()
        session._model_speaking = True                        # a long reply still playing
        started = time.monotonic()
        await session._on_event(DONE)
        assert time.monotonic() - started < 0.2
        session._model_speaking = False
        await session.stop()


# ── SIP / RTP ────────────────────────────────────────────────────────────────
def test_a_bare_m_line_does_not_crash_the_sdp_parser():
    from xplogent.voip.telephony.sip_proto import parse_sdp

    sdp = parse_sdp(b"v=0\r\nc=IN IP4 10.0.0.5\r\nm=\r\nm=audio 4000 RTP/AVP 0 101\r\n"
                    b"a=rtpmap:101 telephone-event/8000\r\n")
    assert sdp["port"] == 4000 and sdp["payloads"] == [0, 101] and sdp["dtmf_pt"] == 101


async def test_early_media_is_dropped_and_the_source_learnt_again_on_answer():
    """M26: ringback was replayed into speech-to-text, and the early source stayed latched."""
    from xplogent.voip.telephony.rtp import RtpStream

    rtp = RtpStream(0)
    rtp.allowed_hosts = {"10.0.0.1", "203.0.113.9"}
    rtp.policy = "dialog"
    pkt = bytes([0x80, 0]) + b"\x00" * 10 + b"\xff" * 160
    for _ in range(5):
        rtp.datagram_received(pkt, ("10.0.0.1", 5000))           # ringback from the PBX's media box
    assert rtp.latched and rtp.remote == ("10.0.0.1", 5000)
    rtp.renegotiate("203.0.113.9", 6000)                         # the 200 OK's answer
    assert rtp.flush_inbox() == 5
    rtp.datagram_received(pkt, ("203.0.113.9", 6002))            # the real source (NAT moved the port)
    assert rtp.remote == ("203.0.113.9", 6002) and rtp._inbox.qsize() == 1


# ── review follow-up ─────────────────────────────────────────────────────────
async def test_a_note_that_fails_to_send_is_kept_and_sent_once_later():
    """A supervisor note used to be marked sent before the send, and a failure was swallowed."""
    from tests.test_voice_agent import FakeAgent, make, until

    async with FakeAgent() as fake:
        session, *_ = make(fake.url)
        await session.start()
        real_send, fails = session._send, [1]

        async def flaky(event):
            if event.get("type") == "UpdatePrompt" and fails:
                fails.pop()
                raise ConnectionError("socket hiccup")
            await real_send(event)
        session._send = flaky
        session.brain.instruct("Mention the Leeds office.")
        await session._send_new_notes()
        assert session._notes_sent == 0 and not fake.sent("UpdatePrompt")      # kept, not lost
        assert any(e["kind"] == "prompt_update_failed" for e in session.timeline)   # and visible
        await asyncio.gather(session._send_new_notes(), session._send_new_notes())   # retried, once
        await until(lambda: len(fake.sent("UpdatePrompt")) == 1)
        await asyncio.sleep(0.1)
        assert len(fake.sent("UpdatePrompt")) == 1 and "Leeds office" in fake.sent("UpdatePrompt")[0]["prompt"]
        await session.stop()


async def test_inbound_ringing_audio_is_dropped_before_the_answer(rig, monkeypatch):  # noqa: F811
    """Inbound early media: the buffer is cleared before the 200 OK, not left for the session."""
    from tests.test_sip import _register, _until
    from tests.test_sip_dialog import _call
    from xplogent.voip.telephony import rtp as rtp_mod

    trunk, pbx, _rtp, rtp_port, service = rig
    order: list[str] = []
    real_flush, real_reply = rtp_mod.RtpStream.flush_inbox, trunk._reply

    def flush(self):
        order.append("flush")
        return real_flush(self)

    def reply(req, addr, status, reason, **kw):
        if req.method == "INVITE":
            order.append(str(status))
        return real_reply(req, addr, status, reason, **kw)
    monkeypatch.setattr(rtp_mod.RtpStream, "flush_inbox", flush)
    monkeypatch.setattr(trunk, "_reply", reply)
    ua = await _register(trunk, pbx)
    await _call(trunk, pbx, ua, rtp_port, "early-1")
    await _until(lambda: service.active)
    assert "flush" in order and order.index("flush") < order.index("200")


def test_renegotiate_drops_the_old_source_and_prefers_the_answer(monkeypatch):
    """A late ringback packet from the old address must not latch over the answered media."""
    from xplogent.voip.telephony import rtp as rtp_mod

    rtp = rtp_mod.RtpStream(0)
    rtp.policy = "dialog"
    rtp.signal_hosts = {"192.0.2.10"}                          # the PBX
    rtp.allowed_hosts = {"192.0.2.10", "198.51.100.7"}         # PBX + the early-media box
    pkt = bytes([0x80, 0]) + b"\x00" * 10 + b"\xff" * 160
    rtp.renegotiate("203.0.113.9", 6000)
    assert rtp.allowed_hosts == {"203.0.113.9", "192.0.2.10"}  # the ringback box is gone
    rtp.datagram_received(pkt, ("198.51.100.7", 5004))          # late ringback: refused
    assert not rtp.latched
    rtp.datagram_received(pkt, ("192.0.2.10", 7000))            # another allowed host, in the grace: waits
    assert not rtp.latched
    rtp.datagram_received(pkt, ("203.0.113.9", 6000))           # the answered address: at once
    assert rtp.latched and rtp.remote == ("203.0.113.9", 6000)
    rtp.renegotiate("203.0.113.9", 6000)
    monkeypatch.setattr(rtp_mod.time, "monotonic", lambda: rtp._expect_until + 1)
    rtp.datagram_received(pkt, ("192.0.2.10", 7000))            # after the grace: NAT/relay may latch
    assert rtp.latched and rtp.remote == ("192.0.2.10", 7000)


async def test_a_turn_cut_in_its_second_round_is_not_repeated_in_history():
    """Transcript duplication: interrupted() re-added sentences a finished round had recorded."""
    from tests.conftest import ScriptedProvider
    from xplogent.providers.base import Message, Role, ToolCall
    from xplogent.voip.brain import CallBrain

    brain = CallBrain(ScriptedProvider([
        Message(role=Role.ASSISTANT, content="Let me check that.",
                tool_calls=[ToolCall(id="1", name="record_field", arguments={"name": "x", "value": "y"})]),
        Message(role=Role.ASSISTANT, content="The pay is twelve pounds. Shifts start at eight."),
    ]))
    reply = brain.respond("what's the pay?")
    said = [await reply.__anext__(), await reply.__anext__()]  # round 1, then round 2's first sentence
    assert said == ["Let me check that.", "The pay is twelve pounds."]
    brain.turn_cancelled()
    await reply.aclose()
    brain.interrupted(" ".join(said))
    texts = [m.content for m in brain.history if m.role == Role.ASSISTANT]
    assert sum("Let me check that." in (t or "") for t in texts) == 1
    assert texts[-1] == "The pay is twelve pounds. …" and brain.cut_off == "The pay is twelve pounds."
