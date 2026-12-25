"""Team test, 23 Dec 2026: what went wrong when "people" used Xplogent like an office would.

Each test follows the path the real call, upload or page takes.
"""

from __future__ import annotations

import asyncio
import io

import pytest
from fastapi.testclient import TestClient

from tests.conftest import ScriptedProvider
from tests.test_callbacks import INFO, _session
from xplogent.core.config import load_config, save_user_config
from xplogent.providers import key_health
from xplogent.providers.base import Message, Role, StreamEvent, StreamKind
from xplogent.voip import caller_says
from xplogent.voip.amd import MachineDetector
from xplogent.voip.brain import OPT_OUT_LINE, PUT_THROUGH_LINE, CallBrain
from xplogent.voip.engine import THINKING_LINES
from xplogent.voip.service import finalize_call, opening_greeting
from xplogent.voip.upload import UploadError, parse_contacts, phone_from_cell, tidy_name

UPLOAD = {**INFO, "brief": {"source": "upload", "no_crm": True}}


class SlowProvider(ScriptedProvider):
    """A model that begins only once ``ready`` is set (a busy or small server)."""

    def __init__(self, replies, ready):
        super().__init__(replies)
        self.ready = ready

    async def stream(self, messages, tools=None, **kw):
        await asyncio.wait_for(self.ready.wait(), 20)
        async for ev in super().stream(messages, tools, **kw):
            yield ev


def said(text):
    return Message(role=Role.ASSISTANT, content=text)


def ended(brain_of, turns, reply=()):
    """One call with these caller words, written up. Returns (the call, its callbacks)."""
    cfg, store, session, call_id, brain = _session(UPLOAD)
    brain_of(brain)
    for text in turns:
        session._record("caller", text)
    res = finalize_call(cfg, store, call_id, session, brain, "+447700900123")
    row, rows = store.get_call(call_id), store.list_callbacks()
    dnc = store.is_dnc("+447700900123")
    store.close()
    return res, row, rows, dnc


# ── "Take me off your list": never up to the model ───────────────────────────
@pytest.mark.parametrize("text", [
    "Look, take me off your list.", "Do not call me again.", "Don’t ring me any more", "Stop calling me!",
    "never call this number", "Please remove my number.", "I said don't call me anymore."])
def test_an_opt_out_is_heard(text):
    assert caller_says.opted_out(text)


@pytest.mark.parametrize("text", [
    "Don't call me before five", "Don't call me again until Monday", "Stop calling me love", "never call me Bob",
    "please don't ring me at work", "You never called me", "Can you call me again tomorrow?",
    "remove the nurse job from my list"])
def test_a_limit_or_a_joke_is_not_an_opt_out(text):
    assert not caller_says.opted_out(text)


def test_an_opt_out_is_kept_when_the_model_never_answers():
    _, row, _, dnc = ended(lambda b: None, ["Hello?", "Take me off your list. Do not call me again."])
    assert row["outcome"] == "do_not_call" and dnc
    assert "Take me off your list" in row["summary"]


async def test_the_agent_apologises_and_ends_without_arguing():
    provider = ScriptedProvider([said("Are you sure you wouldn't like to hear about a better job?")])
    brain = CallBrain(provider)
    out = [s async for s in brain.respond("Look, take me off your list.")]
    assert out == [OPT_OUT_LINE] and brain.state.end and brain.state.do_not_call
    cut = CallBrain(ScriptedProvider([]))
    reply = cut.respond("Take me off your list")
    await reply.__anext__()
    await reply.aclose()                                                  # "...no wait": they go on talking
    assert cut.state.do_not_call and not cut.state.end
    assert len(provider._replies) == 1                                    # the model was not asked


# ── "Put me through": a lead must not be dropped ─────────────────────────────
async def test_saying_it_will_transfer_transfers():
    brain = CallBrain(ScriptedProvider([said("Of course, I'll put you through to a recruiter now.")]), can_transfer=True)
    [s async for s in brain.respond("Yes please, that sounds good.")]
    assert brain.state.transfer


@pytest.mark.parametrize("asked", ["Yes please put me through.", "Can I speak to a real person please?"])
async def test_put_me_through_is_done_at_once(asked):
    model = ScriptedProvider([said("I'm sorry, but I can't put you through.")])
    brain = CallBrain(model, can_transfer=True)
    assert [s async for s in brain.respond(asked)] == [PUT_THROUGH_LINE]
    assert brain.state.transfer and asked in brain.state.transfer_reason and len(model._replies) == 1


@pytest.mark.parametrize("asked", ["Can I speak to someone about a job?", "Am I speaking to a real person?",
                                   "Don't put me through to anyone", "Can you put me through tomorrow?"])
async def test_other_questions_stay_with_the_agent(asked):
    brain = CallBrain(ScriptedProvider([said("Which job is it about?")]), can_transfer=True)
    assert [s async for s in brain.respond(asked)] == ["Which job is it about?"]
    assert not brain.state.transfer


@pytest.mark.parametrize("reply", ["Would you like me to put you through?", "If you like, I'll transfer you.",
                                   "I'll put you through once I have your name."])
async def test_an_offer_is_not_a_transfer(reply):
    brain = CallBrain(ScriptedProvider([said(reply)]), can_transfer=True)
    [s async for s in brain.respond("How much is it?")]
    assert not brain.state.transfer


async def test_no_transfer_is_made_up_when_there_is_nobody_to_transfer_to():
    brain = CallBrain(ScriptedProvider([said("I'll put you through now.")]), can_transfer=False)
    [s async for s in brain.respond("Put me through")]
    assert not brain.state.transfer


@pytest.mark.parametrize("asked", ["Yes please put me through.", "Can you ring me sometime next week?"])
def test_a_request_the_call_ended_on_goes_to_a_person(asked):
    _, row, rows, _ = ended(lambda b: None, ["I'd be interested.", asked])
    assert row["outcome"] == "recruiter_callback" and asked in row["summary"]
    assert len(rows) == 1 and rows[0]["who"] == "recruiter" and asked in rows[0]["note"]


@pytest.mark.parametrize("words,outcome", [
    ("No thanks, I'm not interested. I've already got a job.", "not_interested"),
    ("No, you've got the wrong number.", "wrong_person"),
    ("I'm not interested in nights, what about days?", "abandoned"),
    ("Hello?", "abandoned")])
def test_a_plain_answer_counts_when_they_hang_up_first(words, outcome):
    _, row, rows, _ = ended(lambda b: None, ["Hello.", words])
    assert row["outcome"] == outcome and not rows
    assert words in row["summary"]                                        # never an empty summary


def test_a_call_that_ends_after_a_failed_transfer_is_still_written_up():
    def failed(brain):
        brain.state.transfer_failed = True
    res, row, _, _ = ended(failed, ["Hello, is that the agency?"])
    assert res["outcome"] == "recruiter_callback" and row["status"] == "ended"   # nobody took it: ring them
    assert "is that the agency" in row["summary"]


def test_a_transferred_call_says_why_for_whoever_picks_it_up():
    def through(brain):
        brain.state.transfer, brain.state.outcome = True, "transferred"
        brain.state.transfer_reason = "interested in the Leeds nurse job"
    _, row, _, _ = ended(through, ["Hello.", "I'd be interested, I'm free from Monday.", "Yes, put me through."])
    assert row["outcome"] == "transferred"
    assert "Leeds nurse job" in row["summary"] and "free from Monday" in row["summary"]


def test_the_agent_knows_it_already_has_the_number_it_rang():
    _, store, _, _, brain = _session(UPLOAD)
    assert "You rang them on the number ending 123" in brain._system([])
    store.close()


def test_a_withheld_number_is_never_put_on_the_callback_list():
    """A recruiter can't ring "anonymous": use the number the caller gave, or raise an alert."""
    from xplogent.voip import alerts

    save_user_config({"voip": {"fields": [{"name": "callback_number", "label": "best number", "validator": "phone",
                                           "default_country": "+44"}]}})
    info = {"direction": "inbound", "from": "anonymous", "to": "600", "transport": "sip", "line": "extension"}
    for given, listed in (("07700 900123", ["+447700900123"]), ("", [])):
        cfg, store, session, call_id, brain = _session(info)
        assert "number is withheld" in brain._system([])
        if given:
            brain.fields.set("callback_number", given, confirmed=True)
        session._record("caller", "Can I speak to a real person please?")
        finalize_call(cfg, store, call_id, session, brain, "anonymous")
        assert [r["phone"] for r in store.list_callbacks()] == listed
        assert not store.is_dnc("anonymous")
        store.close()
        if listed:
            with store.__class__(cfg.db_path) as s:
                s._write("DELETE FROM scheduled_callbacks", ())
    assert any(a["kind"] == "callback_no_number" for a in alerts.recent())


# ── dead air ─────────────────────────────────────────────────────────────────
async def test_a_slow_model_is_covered_with_one_moment_please(monkeypatch):
    monkeypatch.setattr("xplogent.voip.engine.THINKING_AGAIN_S", 0.05)
    _, store, session, call_id, brain = _session(UPLOAD)
    ready = asyncio.Event()                    # answers after the second line, however slow this machine is
    record = session._record
    monkeypatch.setattr(session, "_record", lambda who, text, *a, **k: (
        record(who, text, *a, **k), ready.set() if text == THINKING_LINES[1] else None)[0])
    brain.provider = SlowProvider([said("It pays weekly, every Friday.")], ready)
    session.thinking_after_s = 0.05
    await session._reply("How much is it?")
    lines = [t["text"] for t in store.get_call(call_id)["turns"] if t["speaker"] == "agent"]
    assert lines[:2] == list(THINKING_LINES) and lines[-1].startswith("It pays") and len(lines) == 3
    store.close()


async def test_a_quick_reply_has_no_filler():
    _, store, session, call_id, brain = _session(UPLOAD)
    assert session.thinking_after_s == 4                                  # on by default
    brain.provider = ScriptedProvider([said("Yes, every Friday.")])
    await session._reply("Do you pay weekly?")
    assert [t["text"] for t in store.get_call(call_id)["turns"] if t["speaker"] == "agent"] == ["Yes, every Friday."]
    store.close()


async def test_the_unchanging_part_of_the_prompt_comes_first():
    """Providers reuse a prompt's unchanged start: the clock must not sit near the top."""
    minute = iter(["NOW: 10:15.", "NOW: 10:16."])
    brain = CallBrain(ScriptedProvider([]), persona="You are Emma.", playbook="Be kind. " * 50)
    brain.now_line = lambda: next(minute)
    a, b = brain._system([]), brain._system([])
    same = next(i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y)
    assert same > len(a) * 0.8


# ── what we open with ────────────────────────────────────────────────────────
def test_we_do_not_thank_people_we_rang_for_calling():
    save_user_config({"voip": {"company": "Kingsbury"}})
    v = load_config().voip
    assert "thank" in str(v["greeting"]).lower()
    line, _ = opening_greeting(v, {"direction": "outbound"}, None, {}, None)
    assert "thank" not in line.lower() and "Kingsbury" in line and "AI assistant" in line and "recorded" in line
    theirs, _ = opening_greeting(v, {"direction": "inbound"}, None, {}, None)
    assert "thank" in theirs.lower()


def test_talking_after_our_opening_line_is_not_an_answering_machine():
    loud, detector = b"\x00\x20" * 160, MachineDetector(beep=False)
    detector.start(0)
    for _ in range(60):
        detector.frame(b"\x00\x00" * 160, False)
    assert not any(detector.frame(loud, True, answering_us=True) for _ in range(300))
    machine = MachineDetector(beep=False)
    machine.start(0)
    assert any(machine.frame(loud, True) for _ in range(300))


def test_the_soft_start_of_a_word_is_kept():
    """"Do you pay weekly?" was heard as "PewDiePie Weekly": only the loud part was kept."""
    from xplogent.voip.audio import VAD

    vad, quiet, soft, loud = VAD(), b"\x00\x00" * 160, b"\x64\x00" * 160, b"\x00\x20" * 160
    for frame in [quiet] * 50 + [soft] * 10 + [loud] * 20:
        vad.feed(frame)
    assert vad.preroll_bytes == 15 * 320                                  # 300 ms, no more
    for _ in range(60):
        if vad.feed(quiet) == "speech_end":
            break
    heard = vad.take()
    assert heard.count(b"\x64\x00") == 160 * 10 and heard.index(b"\x64") == 5 * 320
    assert not vad.in_speech and vad.preroll_bytes == 0


# ── lists as offices keep them ───────────────────────────────────────────────
def sheet(rows):
    from openpyxl import Workbook

    wb, out = Workbook(), io.BytesIO()
    for row in rows:
        wb.active.append(row)
    wb.save(out)
    return out.getvalue()


def test_a_list_with_a_title_above_the_headings():
    r = parse_contacts("a.xlsx", sheet([
        ["Nurses, December"], [], ["Candidate Name", "Contact No.", "Town"],
        ["KEVIN  O'BRIEN", "07700 900101 / 07700 900199", "Leeds"], ["KHAN, SARAH", "07700900104 (after 5pm)", None],
        ["Typo Tina", "0770090011", None]]))
    assert [(x["name"], x["phone"]) for x in r["rows"]] == [
        ("Kevin O'Brien", "+447700900101"), ("Sarah Khan", "+447700900104")]
    assert r["rows"][0]["extra"] == {"Town": "Leeds"}
    assert r["invalid"][0]["row"] == 6 and "0770090011" in r["invalid"][0]["reason"]     # Excel's own row number


@pytest.mark.parametrize("header", ["Mobile No.", "Telephone", "Contact Number", "Cell", "mobile_number", "Phone 1"])
def test_the_usual_names_for_the_phone_column(header):
    assert parse_contacts("a.csv", f"Full Name,{header}\nAnn Lee,07700900123\n".encode())["rows"][0]["phone"] == "+447700900123"


def test_separate_first_and_last_name_columns():
    r = parse_contacts("a.csv", b"First Name,Surname,Mobile\nann,lee,07700900123\n")
    assert r["rows"][0]["name"] == "Ann Lee" and not r["rows"][0]["extra"]


def test_a_file_without_a_phone_column_says_what_it_found():
    with pytest.raises(UploadError, match="no Phone column.*Town, Notes"):
        parse_contacts("a.csv", b"Town,Notes\nLeeds,x\n")


def test_names_and_numbers_are_left_alone_when_they_are_fine():
    assert [tidy_name(n) for n in ("McDonald", "José Álvarez", "JP Morgan", "Ann Lee, RGN")] == [
        "McDonald", "José Álvarez", "JP Morgan", "Ann Lee, RGN"]
    assert phone_from_cell("201") == "201" and phone_from_cell("+33 6 12 34 56 78") == "+33612345678"
    assert phone_from_cell("n/a") == "" and phone_from_cell("0770090011") == ""


# ── a wrong API key ──────────────────────────────────────────────────────────
def test_a_refused_key_turns_the_checks_red(monkeypatch):
    import httpx

    from xplogent.interfaces.api.server import create_app

    monkeypatch.setattr(key_health, "_refused", {})
    monkeypatch.setenv("OPENAI_API_KEY", "sk-wrong")
    save_user_config({"model": "openai:gpt-4o", "voip": {"company": "Kingsbury"}})

    class Refused(ScriptedProvider):
        async def stream(self, *a, **k):
            if self.ok:
                yield StreamEvent(kind=StreamKind.DONE, message=said("Hello"))
                return
            req = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
            raise httpx.HTTPStatusError("401 Unauthorized", request=req, response=httpx.Response(401, request=req))
    Refused.ok = False
    monkeypatch.setattr("xplogent.providers.registry.build_provider", lambda *a, **k: Refused([]))
    client = TestClient(create_app())

    def checks():
        return {i["id"]: i for i in client.get("/voip/readiness").json()["items"]}
    assert checks()["model"]["ok"] and checks()["speech"]["ok"]           # nobody has tried it yet
    r = client.post("/providers/test-model", json={}).json()
    assert not r["ok"] and r["code"] == "bad_key"
    red = checks()
    assert not red["model"]["ok"] and "refused" in red["model"]["detail"] and "sk-wrong" not in str(red)
    assert not red["speech"]["ok"] and "refused" in red["speech"]["detail"]
    monkeypatch.setenv("OPENAI_API_KEY", "sk-new")                        # a new key is a new chance
    assert checks()["model"]["ok"]
    monkeypatch.setenv("OPENAI_API_KEY", "sk-wrong")
    Refused.ok = True
    client.post("/providers/test-model", json={})
    assert checks()["model"]["ok"]
