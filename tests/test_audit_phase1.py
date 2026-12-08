"""Audit 8 Dec 2026, Phase 1: regression tests for the call, dialler and upload fixes."""

from __future__ import annotations

import asyncio
import io
import re
import time
import zipfile

from tests.conftest import ScriptedProvider
from tests.test_dialler import FakeService, campaign, items, mock  # noqa: F401 - mock is a fixture
from tests.test_listen_first import VM, outbound_session, wait_for
from tests.test_standalone_campaigns import _seed_upload, _xlsx, crm_off  # noqa: F401 - fixture
from xplogent.core.config import load_config, save_user_config
from xplogent.memory.store import Store
from xplogent.providers.base import Message, Role, ToolCall
from xplogent.voip import dialler as dialler_mod
from xplogent.voip.brain import CallBrain
from xplogent.voip.dialler import Dialler, our_fault
from xplogent.voip.upload import parse_contacts, queue_contacts


# ── H1: a hold never blocks the voicemail message ────────────────────────────
async def test_voicemail_after_a_hold_still_plays_its_message():
    session, sent, turns, hung = outbound_session(hello_wait_s=5, voicemail_message=VM)
    await session.start()
    await session._hold_playback()                    # the caller talked over us: playback paused
    assert not session._play_gate.is_set()
    await session.machine_detected("voicemail beep")
    assert await wait_for(lambda: bool(hung))
    assert session.tts.spoken == [VM]
    await session.stop()


# ── H2: tools still count when the caller cuts the last sentence off ─────────
def _dnc_goodbye():
    return ScriptedProvider([Message(
        role=Role.ASSISTANT, content="Of course, we won't call you again. Goodbye.",
        tool_calls=[ToolCall(id="1", name="log_outcome", arguments={"outcome": "do_not_call",
                                                                   "summary": "asked not to be called"}),
                    ToolCall(id="2", name="end_call", arguments={"exit": "do_not_call"})])])


async def test_a_cut_off_goodbye_still_records_do_not_call_but_does_not_act():
    brain = CallBrain(_dnc_goodbye())
    reply = brain.respond("stop calling me")
    first = await reply.__anext__()
    assert first.startswith("Of course")
    brain.turn_cancelled()                            # the caller talked over "Goodbye."
    await reply.aclose()
    await brain.settle(2.0)
    st = brain.state
    assert st.outcome == "do_not_call" and st.do_not_call      # the fact is kept
    assert not st.end                                           # the action is dropped


async def test_a_goodbye_said_in_full_ends_the_call():
    brain = CallBrain(_dnc_goodbye())
    said = [s async for s in brain.respond("stop calling me")]
    assert said[:2] == ["Of course, we won't call you again.", "Goodbye."]
    assert brain.state.do_not_call and brain.state.end
    roles = [m.role for m in brain.history]
    i = roles.index(Role.TOOL)
    assert roles[i - 1:i + 2] == [Role.ASSISTANT, Role.TOOL, Role.TOOL]    # every result, in order


# ── M3: an exit says what happened ───────────────────────────────────────────
def test_end_call_exits_record_an_outcome():
    brain = CallBrain(ScriptedProvider([]))
    brain._run_tool("end_call", {"exit": "do_not_call"})
    assert brain.state.outcome == "do_not_call" and brain.state.do_not_call and brain.state.end
    brain = CallBrain(ScriptedProvider([]))
    brain._run_tool("end_call", {"exit": "wrong_party"})
    assert brain.state.outcome == "wrong_person" and not brain.state.do_not_call
    brain = CallBrain(ScriptedProvider([]))
    brain.state.outcome = "callback"
    brain._run_tool("end_call", {"exit": "not_interested"})
    assert brain.state.outcome == "callback"                    # an outcome already logged stays


# ── H12: a bad config value doesn't stop the dialler ─────────────────────────
async def test_a_bad_tick_setting_does_not_kill_the_dialler(monkeypatch):
    save_user_config({"voip": {"campaigns": {"tick_s": "every five seconds"}}})
    real_sleep = asyncio.sleep
    monkeypatch.setattr(dialler_mod.asyncio, "sleep", lambda s: real_sleep(0))
    d = Dialler(FakeService())
    ticks = []

    async def tick():
        ticks.append(1)
    monkeypatch.setattr(d, "tick", tick)
    task = asyncio.create_task(d.loop())
    assert await wait_for(lambda: len(ticks) >= 2)
    task.cancel()


# ── M13: our own failures use none of the candidate's attempts ───────────────
def test_our_faults_are_recognised():
    for ours in ("too many calls on the SIP trunk line right now", "RTP: no free port",
                 "call to +447700900123: 503 Service Unavailable", "call to +447700900123: ",
                 "the CRM can't be reached to check do-not-call", "Telnyx refused the call: timed out"):
        assert our_fault(ours), ours
    for theirs in ("call to +447700900123: 486 Busy Here", "call to +447700900123: 480 Temporarily Unavailable",
                   "Telnyx refused the call: 422 invalid destination", "call to x: 401 Unauthorized"):
        assert not our_fault(theirs), theirs


async def test_a_busy_line_on_our_side_uses_no_attempt(mock):  # noqa: F811
    cid = campaign()
    svc = FakeService({"ok": False, "error": "too many calls on the SIP extension line right now"})
    d = Dialler(svc)
    await d.tick()
    it = items(cid)[123]
    assert it["state"] == "retry_wait" and it["attempts"] == 0 and it["last_call_id"] is None
    assert it["next_at"] > time.time() + 600 and "our side" in it["skip_reason"]
    await asyncio.sleep(0.2)
    assert not mock.events and not mock._locked("07700900123")   # no summary; the lock is released
    with Store(load_config().db_path) as s:
        assert s.list_calls() == []                                # no made-up call


async def test_our_side_failing_again_and_again_counts_in_the_end(mock):  # noqa: F811
    cid = campaign()
    svc = FakeService({"ok": False, "error": "RTP: no free port"})
    d = Dialler(svc)
    for _ in range(dialler_mod.OUR_FAULT_RETRIES + 1):
        with Store(load_config().db_path) as s:
            for it in s.list_items(cid):
                s.update_item(it["id"], {"next_at": 0})
        d._dials.clear()
        await d.tick()
    it = items(cid)[123]
    assert it["attempts"] == 1 and it["last_outcome"] == "no_answer"      # not an endless loop


# ── M14: a restart mid-call never leads to a redial ──────────────────────────
async def test_recovery_then_sweep_does_not_redial(mock):  # noqa: F811
    from xplogent.voip.service import recover_interrupted_calls

    cid = campaign()
    svc = FakeService()
    d = Dialler(svc)
    await d.tick()
    it = items(cid)[123]
    with Store(load_config().db_path) as s:
        call_id = s.start_call("outbound", "", it["phone"])
        s.set_call_brief(call_id, svc.dialled[0][1]["brief"])
        s.update_item(it["id"], {"state": "in_call"})
        s._write("UPDATE campaign_items SET updated_at=? WHERE id=?", (time.time() - 3600, it["id"]))
    assert recover_interrupted_calls(load_config()) == [call_id]
    it = items(cid)[123]
    assert it["state"] == "done" and it["last_outcome"] == "interrupted" and it["last_call_id"] == call_id
    await d.sweep_stale(load_config(), time.time())
    assert items(cid)[123]["state"] == "done"                         # no invented "no answer"


# ── M15: an agreed callback isn't held back by the 2-a-day cap ───────────────
async def test_an_agreed_callback_beats_the_daily_cap(crm_off):  # noqa: F811
    cid = _seed_upload(1)
    with Store(load_config().db_path) as s:
        item = s.list_items(cid)[0]
        for _ in range(2):
            call_id = s.start_call("outbound", "", item["phone"])
            s.set_call_brief(call_id, {"campaign_id": cid, "campaign_item_id": item["id"], "no_crm": True})
            s.end_call(call_id, outcome="callback")
        s.update_item(item["id"], {"state": "retry_wait", "next_at": time.time() - 1, "last_outcome": "callback"})
    svc = FakeService()
    await Dialler(svc).tick()
    assert len(svc.dialled) == 1


# ── M18: short numbers never go out through a trunk ──────────────────────────
def test_short_numbers_are_kept_only_for_the_extension_line(crm_off):  # noqa: F811
    parsed = parse_contacts("list.csv", b"name,phone\nDesk,201\nSarah,07700900123\n")
    for line, added in (("sip", 1), ("telnyx", 1), ("extension", 2)):
        cid = _seed_upload(0, line=line)
        with Store(load_config().db_path) as s:
            out = queue_contacts(s, cid, parsed, line=line)
        assert out["added"] == added, line
        if added == 1:
            assert out["invalid_total"] == 1 and "extension" in out["invalid"][0]["reason"]


async def test_the_dialler_skips_a_short_number_on_a_trunk(crm_off):  # noqa: F811
    cid = _seed_upload(0, line="sip")
    with Store(load_config().db_path) as s:
        s.add_campaign_items(cid, [{"applicant_id": None, "phone": "1471", "name": "", "brief": {"no_crm": True}}])
    svc = FakeService()
    await Dialler(svc).tick()
    assert svc.dialled == []
    with Store(load_config().db_path) as s:
        assert s.list_items(cid)[0]["state"] == "skipped"


# ── M19: the xlsx "dimension bomb" ───────────────────────────────────────────
def test_an_xlsx_claiming_a_huge_size_is_read_quickly():
    good = _xlsx([["name", "phone"], ["Sarah", "07700900123"]])
    src, out = zipfile.ZipFile(io.BytesIO(good)), io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename.startswith("xl/worksheets/"):
                data = re.sub(rb'<dimension ref="[^"]*"/>', b'<dimension ref="A1:XFD1048576"/>', data)
            z.writestr(info, data)
    started = time.monotonic()
    parsed = parse_contacts("bomb.xlsx", out.getvalue())
    assert time.monotonic() - started < 3
    assert [r["phone"] for r in parsed["rows"]] == ["+447700900123"]


def test_campaign_items_go_in_as_one_batch(crm_off):  # noqa: F811
    cid = _seed_upload(0)
    rows = [{"applicant_id": None, "phone": f"+4477009{i:05d}", "name": "", "brief": {}} for i in range(2000)]
    with Store(load_config().db_path) as s:
        started = time.monotonic()
        assert s.add_campaign_items(cid, rows) == 2000
        assert time.monotonic() - started < 5


# ── H23: URL secrets never reach the server log ──────────────────────────────
def test_uvicorn_lines_have_url_secrets_masked():
    import logging

    from xplogent.core.logging import RedactFilter, redact

    assert redact("GET /ws/calls?token=abc123&x=1") == "GET /ws/calls?token=***&x=1"
    assert redact("POST /telephony/webhook/s3cr3t-path HTTP/1.1") == "POST /telephony/webhook/*** HTTP/1.1"
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                            ("1.2.3.4:5", "GET", "/voip/live?token=t0k&a=b", "1.1", 200), None)
    RedactFilter().filter(rec)
    assert rec.args[2] == "/voip/live?token=***&a=b" and len(rec.args) == 5     # still unpackable
    assert "t0k" not in rec.getMessage()


# ── M27: config files are replaced whole ─────────────────────────────────────
def test_config_writes_are_atomic(monkeypatch):
    import os

    from xplogent.core import config as config_mod
    from xplogent.core.config import xplogent_home

    save_user_config({"server": {"auth_token": "keep-me"}})
    real_replace = os.replace

    def crash(src, dst):
        raise OSError("disk full")
    monkeypatch.setattr(config_mod.os, "replace", crash)
    try:
        save_user_config({"voip": {"company": "x"}})
    except OSError:
        pass
    monkeypatch.setattr(config_mod.os, "replace", real_replace)
    assert load_config().raw["server"]["auth_token"] == "keep-me"        # the old file is whole
    assert not [p for p in xplogent_home().iterdir() if p.name.endswith(".tmp")]


# ── M28: a blank cap is refused, never saved as "no cap" ─────────────────────
def test_caps_must_be_numbers():
    from fastapi.testclient import TestClient

    from xplogent.interfaces.api.server import create_app

    c = TestClient(create_app())
    assert c.post("/budget", json={"daily_usd": ""}).status_code == 400
    assert c.post("/budget", json={"daily_usd": -1}).status_code == 400
    assert c.post("/budget", json={"on_exceed": "explode"}).status_code == 400
    assert c.post("/budget", json={"daily_usd": 5, "junk": 1}).json()["budget"] == {"daily_usd": 5}
    assert c.patch("/config", json={"updates": {"voip": {"daily_cost_cap": ""}}}).status_code == 400
    assert c.patch("/config", json={"updates": {"voip": {"daily_cost_cap": 12.5}}}).json()["ok"]
    assert load_config().voip["daily_cost_cap"] == 12.5
