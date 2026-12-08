"""Audit 8 Dec 2026, Phase 2: regression tests."""

from __future__ import annotations

import asyncio
import time

from tests.test_dialler import mock  # noqa: F401 - fixture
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
