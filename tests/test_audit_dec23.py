"""Audit 23 Dec 2026: regression tests. Each goes through the path real calls take."""

from __future__ import annotations

import asyncio
import time

import pytest

from tests.conftest import ScriptedProvider
from tests.test_callbacks import INFO, _session
from tests.test_dialler import FakeService, campaign, items, mock  # noqa: F401 - mock is a fixture
from tests.test_standalone_campaigns import _client, _seed_upload, _send, _upload_campaign, crm_off  # noqa: F401
from xplogent.core.config import load_config, save_user_config
from xplogent.memory.store import Store
from xplogent.providers.base import Message, Role
from xplogent.voip.dialler import Dialler, unanswered_outcome


def classify_failure(r):
    from xplogent.voip import dialler
    return dialler.classify_failure(r)


def db():
    return Store(load_config().db_path)


@pytest.fixture
def api(monkeypatch, crm_off):  # noqa: F811
    from xplogent.interfaces.api import deps

    monkeypatch.setattr(deps, "build_provider", lambda spec, **k: ScriptedProvider([]))
    return _client()


# ── A1/B1/B2: whose fault a failed dial was ──────────────────────────────────
@pytest.mark.parametrize("reason,who,outcome", [
    ("Telnyx: timeout", "callee", "no_answer"),                      # Telnyx's "nobody picked up"
    ("Telnyx: user_busy", "callee", "busy"),
    ("Telnyx: not_found", "callee", "number_unobtainable"),
    ("call to +447700900123: 408 Request Timeout", "callee", "no_answer"),
    ("call to 403: 480 Temporarily Unavailable", "callee", "no_answer"),   # an extension, not a code
    ("call to 600: 480 Temporarily Unavailable", "callee", "no_answer"),
    ("call to 404: 486 Busy Here", "callee", "busy"),
    ("call to 501: 487 Request Terminated", "callee", "no_answer"),
    ("call to +447700900123: 404 Not Found", "callee", "number_unobtainable"),
    ("call to +447700900123: 403 Forbidden", "line", ""),
    ("call to +447700900123: 503 Service Unavailable", "ours", ""),
    ("call to 201: no response from the phone server", "ours", ""),
    ("call to 201: ", "ours", ""),
    ("Telnyx refused the call: timed out", "ours", ""),
    ("Telnyx refused the call: 403 Forbidden", "line", ""),
    ("Telnyx refused the call: 422 invalid destination", "callee", "no_answer"),
    ("too many calls on the SIP trunk line right now", "ours", ""),
    ("not a valid phone number (use +countrycode…)", "number", ""),
])
def test_failed_dials_are_put_down_to_the_right_side(reason, who, outcome):
    assert classify_failure(reason) == who
    if outcome:
        assert unanswered_outcome(reason) == outcome


async def test_an_unanswered_telnyx_call_counts_as_a_try_and_reaches_the_crm(mock):  # noqa: F811
    """Telnyx says hangup_cause=timeout when nobody picks up: through the real webhook."""
    from xplogent.voip.service import VoipService

    save_user_config({"voip": {"from_number": "+441130000000", "connection_id": "c"}})
    cid = campaign(line="telnyx")
    svc = VoipService()
    d = svc.dialler
    placed = {}

    async def dial(number, meta, v):
        svc.telnyx._remember(svc.telnyx.outbound, "cc-1", meta)
        placed["n"] = number
        return {"ok": True}
    svc.telnyx.dial = dial
    await d.tick()
    await svc.handle_webhook({"data": {"event_type": "call.hangup",
                                       "payload": {"call_control_id": "cc-1", "hangup_cause": "timeout"}}})
    await asyncio.sleep(0.3)
    it = next(i for i in items(cid).values() if i["phone"] == placed["n"])
    assert it["attempts"] == 1 and it["last_outcome"] == "no_answer"
    assert it["next_at"] > time.time() + 3000                          # the campaign's gap, not 15 minutes
    assert [e["outcome"] for e in mock.events.values()] == ["no_answer"]


async def test_a_dead_phone_server_is_not_the_persons_no_answer():
    """Nothing heard at all from the PBX: said as such, so it never costs the person a try."""
    from xplogent.voip.telephony import sip

    told = []

    class Service:
        def not_answered(self, meta, why):
            told.append(why)
    trunk = sip.SipTrunk(sip.SipSettings(server="127.0.0.1", username="u", ring_timeout=0), service=Service())
    trunk.server_addr, trunk.local_ip, trunk.dial_wait_s = ("127.0.0.1", 9), "127.0.0.1", 0.05

    async def silent(build, cseq, **kw):
        build(cseq, None)
        await asyncio.sleep(0.1)
        raise TimeoutError("no answer to INVITE from 127.0.0.1:9")
    trunk._with_auth = silent
    await trunk.dial("201", {})
    await asyncio.sleep(0.3)
    assert told and classify_failure(told[0]) == "ours"


# ── A2: approved answers and supervisor notes are facts the agent may say ────
async def test_approved_answers_with_figures_are_spoken_not_blocked():
    save_user_config({"voip": {"company": "Kingsbury", "common_qa": [
        {"q": "How much is the pay?", "a": "Care assistants at {company} earn £12.60 an hour."}]}})
    _cfg, store, _session_, _id, brain = _session({**INFO, "brief": {}})
    brain.provider = ScriptedProvider([Message(role=Role.ASSISTANT, content="It's £12.60 an hour."),
                                       Message(role=Role.ASSISTANT, content="There's a £250 bonus."),
                                       Message(role=Role.ASSISTANT, content="It's £99 an hour.")])
    assert [s async for s in brain.respond("What's the pay?")] == ["It's £12.60 an hour."]
    assert "at Kingsbury earn" in brain.qa_text                         # placeholders are filled in
    brain.instruct("Mention the £250 joining bonus.")
    assert [s async for s in brain.respond("Anything else?")] == ["There's a £250 bonus."]
    assert "£99" not in "".join([s async for s in brain.respond("Really?")])       # inventions still blocked
    store.close()


# ── A3: a document opens as it was written, and saving never grows it ────────
def test_a_long_document_survives_being_opened_and_saved(api):
    text = "\n\n".join(f"Paragraph {n}: " + f"word{n} " * 60 for n in range(30)).strip()
    text = "\n\n".join(p.strip() for p in text.split("\n\n"))
    api.post("/docs/ingest", json={"content": text, "title": "Long"})
    doc = api.get("/docs").json()["documents"][0]
    assert api.get(f"/docs/{doc['id']}").json()["text"] == text
    for _ in range(2):
        api.put(f"/docs/{doc['id']}", json={"title": "Long", "content": api.get(f"/docs/{doc['id']}").json()["text"]})
    assert api.get(f"/docs/{doc['id']}").json()["text"] == text


def test_documents_from_before_the_text_was_kept_are_rejoined_without_the_overlap():
    from xplogent.core.rag import chunk_text, join_pieces

    for text in ("\n\n".join(f"P{n} " + "abc def " * (5 + 37 * n % 90) for n in range(60)),
                 "short", "x" * 12_000, "tiny\n\n" + "y z " * 2000 + "\n\nend"):
        clean = "\n\n".join(p.strip() for p in text.split("\n\n"))
        assert join_pieces(chunk_text(clean)) == clean


def test_an_edited_answer_sheet_keeps_one_answer_per_piece(api):
    api.post("/docs/upload", files={"file": ("faq.csv", b"question,answer\nPay?,Weekly\nNights?,Yes\n", "text/csv")})
    doc = api.get("/docs").json()["documents"][0]
    text = api.get(f"/docs/{doc['id']}").json()["text"]
    r = api.put(f"/docs/{doc['id']}", json={"title": "faq", "content": text.replace("Weekly", "Every Friday")})
    assert r.json()["chunks"] == 2


# ── A4/A5: deleting call records ─────────────────────────────────────────────
def test_deleting_calls_keeps_the_calling_limits(api):
    brief = {"campaign_id": 5, "campaign_item_id": 9, "applicant_id": 123}
    with db() as s:
        ids = []
        for test in (False, False, True):
            c = s.start_call("outbound", "", "+447700900123", test=test, transport="sip")
            s.set_call_brief(c, brief)
            s.end_call(c, outcome="no_answer", cost=0.5)
            ids.append(c)
        day = time.time() - 3600

        def counts():
            return (s.item_dials_since(9, day), s.campaign_dials_to_number_since("+447700900123", day),
                    s.ai_attempts_since(123, day), s.campaign_spend_since(5, day), s.spend_since(day),
                    s.count_test_calls_since(day))
        before = counts()
        assert before == (3, 2, 2, 1.0, 1.5, 1)
    assert sorted(api.post("/voip/calls/delete", json={"ids": ids}).json()["deleted"]) == ids
    with db() as s:
        assert counts_equal(s, day, before)
        s.prune_deleted_calls(now=time.time() + 9 * 86400)
        assert s.item_dials_since(9, 0) == 0                           # and the trace goes after 8 days


def counts_equal(s, day, before):
    return before == (s.item_dials_since(9, day), s.campaign_dials_to_number_since("+447700900123", day),
                      s.ai_attempts_since(123, day), s.campaign_spend_since(5, day), s.spend_since(day),
                      s.count_test_calls_since(day))


def test_a_call_whose_summary_the_crm_hasnt_got_is_not_deleted(api):
    with db() as s:
        waiting = s.start_call("outbound", "", "+447700900123")
        s.end_call(waiting, outcome="do_not_call")
        s.crm_queue(waiting, {"call_id": waiting, "do_not_call": True}, time.time() + 60)
        sent = s.start_call("outbound", "", "+447700900124")
        s.crm_queue(sent, {"call_id": sent}, 0)
        s.set_crm_status(sent, "sent")
    r = api.post("/voip/calls/delete", json={"ids": [waiting, sent]}).json()
    assert r["deleted"] == [sent] and r["kept_unsent"] == [waiting]
    one = api.delete(f"/voip/calls/{waiting}")
    assert one.status_code == 409 and "CRM" in one.json()["error"]


# ── A6: "call me next week" goes on someone's list ───────────────────────────
def test_a_callback_without_a_time_goes_to_a_person():
    from xplogent.voip.service import finalize_call

    cfg, store, session, call_id, brain = _session({**INFO, "brief": {"source": "upload", "no_crm": True}})
    for _ in range(2):                          # refused once ("ask for a time"), then taken as said
        brain._run_tool("book_callback", {"when": "sometime next week"})
    finalize_call(cfg, store, call_id, session, brain, "+447700900123")
    rows = store.list_callbacks()
    assert len(rows) == 1 and rows[0]["who"] == "recruiter" and "next week" in rows[0]["spoken"]
    store.close()


# ── A7: one person can't hold a campaign up ──────────────────────────────────
async def test_a_number_the_line_refuses_doesnt_block_the_others(crm_off):  # noqa: F811
    cid = _seed_upload(3, max_concurrent=1)
    phones = [f"+44770090010{i}" for i in range(3)]

    class Line(FakeService):
        async def dial(self, number, cfg=None, **kw):
            self.dialled.append((number, kw))
            if number == phones[0]:
                return {"ok": False, "error": f"call to {number}: 403 Forbidden"}
            return {"ok": True, "state": "ringing"}
    svc = Line()
    d = Dialler(svc)
    now = time.time()
    for i in range(4):
        await d.tick(now=now + i * 61)
        with db() as s:                         # calls that connected end at once
            for it in s.list_items(cid):
                if it["state"] == "dialling":
                    s.update_item(it["id"], {"state": "done"})
    assert {n for n, _ in svc.dialled} == set(phones)
    for i in range(3):                          # later tries: still refused while others go through
        d._last_ok[cid] = time.time() + 10
        await d.tick(now=now + 2000 * (i + 1) + 3000)
    with db() as s:
        bad = next(it for it in s.list_items(cid) if it["phone"] == phones[0])
    assert bad["state"] == "skipped" and "refuses this number" in bad["skip_reason"]


async def test_a_tps_gap_for_one_number_moves_on_to_the_next(crm_off, monkeypatch):  # noqa: F811
    from xplogent.voip import compliance

    cid = _seed_upload(2, max_concurrent=1)
    monkeypatch.setattr(compliance, "required", lambda cfg, basis: True)

    async def screen(cfg, store, numbers, **kw):
        if numbers[0].endswith("0"):
            return {"ok": False, "results": {}, "error": "the TPS service gave no answer for 1 number(s)"}
        return {"ok": True, "results": {numbers[0]: {"tps": False, "ctps": False}}, "error": ""}
    monkeypatch.setattr(compliance, "screen", screen)
    svc = FakeService()
    d = Dialler(svc)
    await d.tick()
    await d.tick()
    assert [n for n, _ in svc.dialled] == ["+447700900101"]
    with db() as s:
        waiting = next(it for it in s.list_items(cid) if it["phone"].endswith("0"))
    assert waiting["state"] == "queued" and waiting["next_at"] > time.time() + 200      # still fails closed


# ── A8: an opt-out survives a failing write-up ───────────────────────────────
def test_do_not_call_is_saved_even_if_the_recording_cant_be(monkeypatch):
    from xplogent.voip.service import finalize_call

    cfg, store, session, call_id, brain = _session(INFO)

    class Broken:
        def close(self):
            raise OSError("disk full")
    session.recorder = Broken()
    brain._run_tool("log_outcome", {"outcome": "do_not_call", "summary": "asked not to be called"})
    brain._run_tool("log_outcome", {"outcome": "not_interested", "summary": "no thanks"})
    res = finalize_call(cfg, store, call_id, session, brain, "+447700900123")
    assert store.is_dnc("+447700900123")
    assert res["outcome"] == "do_not_call" and store.get_call(call_id)["outcome"] == "do_not_call"
    store.close()


async def test_a_finished_call_is_never_swept_as_no_answer(mock):  # noqa: F811
    cid = campaign()
    svc = FakeService()
    d = Dialler(svc)
    await d.tick()
    it = items(cid)[123]
    with db() as s:
        call = s.start_call("outbound", "", it["phone"])
        s.set_call_brief(call, svc.dialled[0][1]["brief"])
        s.end_call(call, outcome="not_interested")
        s.update_item(it["id"], {"state": "in_call", "last_call_id": call})
        s._write("UPDATE campaign_items SET updated_at=? WHERE id=?", (time.time() - 3600, it["id"]))
    await d.sweep_stale(load_config(), time.time())
    it = items(cid)[123]
    assert it["state"] == "done" and it["last_outcome"] == "not_interested"
    with db() as s:
        assert len(s.list_calls()) == 1                                 # no made-up "no answer" call
