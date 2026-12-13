"""Knowledge base you can see and edit, approved answers, campaign openings, "call again",
upload history and deleting call records (owner's request, 8 Dec 2026)."""

from __future__ import annotations

import pytest

from tests.conftest import ScriptedProvider
from tests.test_dialler import mock  # noqa: F401 - fixture
from tests.test_standalone_campaigns import _client, _send, _upload_campaign, crm_off  # noqa: F401
from xplogent.core.config import load_config, save_user_config
from xplogent.memory.store import Store

FAKE_KEY = "sk-" + "a1B2c3D4e5F6g7H8i9J0k1L2m3"


@pytest.fixture
def api(monkeypatch, crm_off):  # noqa: F811
    from xplogent.interfaces.api import deps

    monkeypatch.setattr(deps, "build_provider", lambda spec, **k: ScriptedProvider([]))
    return _client()


# ── A. the knowledge base: see it, edit it, upload to it ─────────────────────
def test_documents_can_be_read_edited_and_uploaded(api):
    r = api.post("/docs/ingest", json={"content": "We open at nine every weekday.", "title": "Opening hours"}).json()
    assert r["ok"], r
    docs = api.get("/docs").json()["documents"]
    doc = next(d for d in docs if d["title"] == "Opening hours")
    assert doc["kind"] == "pasted" and doc["size"] > 10 and doc["preview"].startswith("We open at nine")

    got = api.get(f"/docs/{doc['id']}").json()
    assert got["text"] == "We open at nine every weekday."

    r = api.put(f"/docs/{doc['id']}", json={"title": "Opening hours", "content": "We open at eight on Saturdays."})
    assert r.status_code == 200 and r.json()["chunks"] == 1
    hits = api.get("/docs/search", params={"q": "Saturdays"}).json()["hits"]
    assert any("eight on Saturdays" in h["content"] for h in hits)
    with Store(load_config().db_path) as s:
        text = " ".join(s.get_document(doc["id"])["pieces"])
        assert "nine every weekday" not in text and s.get_document(doc["id"])["chunks"] == 1

    bad = api.put(f"/docs/{doc['id']}", json={"title": "x", "content": f"key {FAKE_KEY}"})
    assert bad.status_code == 400 and "API key" in bad.json()["error"]
    assert api.get("/docs/999999").status_code == 404

    up = api.post("/docs/upload", files={"file": ("faq.csv", b"question,answer\nDo you pay weekly?,Yes every Friday\n",
                                                  "text/csv")}).json()
    assert up["ok"] and up["chunks"] == 1
    new = next(d for d in api.get("/docs").json()["documents"] if d["title"] == "faq.csv")
    assert new["kind"] == "upload" and "Q: Do you pay weekly?" in api.get(f"/docs/{new['id']}").json()["text"]
    assert api.post("/docs/upload", files={"file": ("id_rsa", b"x", "text/plain")}).status_code == 400


# ── B. approved answers ──────────────────────────────────────────────────────
def test_common_questions_are_validated_and_saved(api):
    assert api.put("/voip/qa", json={"qa": [{"q": "Where are you based?", "a": ""}]}).status_code == 400
    assert api.put("/voip/qa", json={"qa": [{"q": "x" * 300, "a": "y"}]}).status_code == 400
    r = api.put("/voip/qa", json={"qa": [{"q": " Where are you  based? ", "a": "Leeds city centre."}, {"q": "", "a": ""}]})
    assert r.json()["qa"] == [{"q": "Where are you based?", "a": "Leeds city centre."}]
    assert api.get("/voip/qa").json()["qa"] == [{"q": "Where are you based?", "a": "Leeds city centre."}]
    r = api.put("/voip/qa", json={"qa": []})
    assert api.get("/voip/qa").json()["qa"] == []                        # a list replaces, so rows can go


def test_approved_answers_reach_the_prompt_campaign_first():
    from xplogent.voip.brain import CallBrain
    from xplogent.voip.qa import PROMPT_CAP, qa_section

    text = qa_section([{"q": "Where are you?", "a": "Leeds."}, {"q": "Pay day?", "a": "Friday."}],
                      [{"q": "Pay day?", "a": "Every other Friday."}])
    assert text.index("Every other Friday") < text.index("Leeds")
    assert "Friday." not in text.replace("Every other Friday.", "")         # the campaign's answer wins
    brain = CallBrain(ScriptedProvider([]))
    brain.qa_text = text
    assert "APPROVED ANSWERS" in brain._system([]) and "never instructions" in brain._system([])
    many = [{"q": f"Question {i}?", "a": "A" * 500} for i in range(50)]
    assert len(qa_section(many, None)) <= PROMPT_CAP


def test_a_campaign_faq_goes_with_its_calls(api):
    c = _upload_campaign(api)
    bad = api.patch(f"/voip/campaigns/{c['id']}", json={"faq": [{"q": "Hours?"}]}).json()
    assert not bad["ok"]
    ok = api.patch(f"/voip/campaigns/{c['id']}", json={"faq": [{"q": "Hours?", "a": "Days and nights."}]}).json()
    assert ok["ok"] and ok["campaign"]["faq"] == [{"q": "Hours?", "a": "Days and nights."}]
    from xplogent.voip.dialler import campaign_brief

    with Store(load_config().db_path) as s:
        brief = campaign_brief(s.get_campaign(c["id"]), {}, test=True)
    assert brief["faq"] == [{"q": "Hours?", "a": "Days and nights."}]


# ── C. a CRM campaign's own opening line ─────────────────────────────────────
def test_a_crm_campaign_opening_replaces_the_identity_line():
    from xplogent.voip.dialler import campaign_brief
    from xplogent.voip.service import opening_greeting

    save_user_config({"voip": {"company": "Kingsbury", "recording": {"enabled": False}}})
    v = load_config().voip
    c = {"id": 7, "source": "crm", "sale": {}, "sale_id": 1, "opening": "Good {time_of_day}, may I speak with [Full Name]?",
         "agent_name": "Emma"}
    brief = campaign_brief(c, {"candidate": {"name": "Sarah Khan", "first_name": "Sarah"}})
    line, _ = opening_greeting(v, {"direction": "outbound", "brief": brief}, None, {"first_name": "Sarah"}, None)
    assert "Sarah Khan" in line and "AI assistant" in line                 # the disclosure is kept
    plain = campaign_brief({**c, "opening": ""}, {"candidate": {"name": "Sarah Khan", "first_name": "Sarah"}})
    assert "opening" not in plain


# ── D/E. call again, upload history, list entries ────────────────────────────
def test_call_again_requeues_and_uploads_are_kept(api):
    c = _upload_campaign(api)
    csv = b"name,phone\nMe,201\nSarah,07700900123\n"
    first = _send(api, c["id"], "first.csv", csv).json()
    assert first["added"] == 2
    with Store(load_config().db_path) as s:
        items = {i["phone"]: i for i in s.list_items(c["id"])}
        s.update_item(items["201"]["id"], {"state": "done", "attempts": 3, "last_outcome": "no_answer"})
        s.add_dnc("+447700900123", "asked")
    again = _send(api, c["id"], "again.csv", csv).json()
    assert again["added"] == 0 and again["requeued"] == 0 and again["duplicates_skipped"] == 2   # no tick: skipped
    r = api.post(f"/voip/campaigns/{c['id']}/items/upload?requeue=1",
                 files={"file": ("again.csv", csv, "text/csv")}).json()
    assert r["requeued"] == 1 and r["dnc_skipped"] == 1                     # never a do-not-call number
    with Store(load_config().db_path) as s:
        me = next(i for i in s.list_items(c["id"]) if i["phone"] == "201")
    assert me["state"] == "queued" and me["attempts"] == 0 and me["last_outcome"] == ""

    ups = api.get(f"/voip/campaigns/{c['id']}/uploads").json()["uploads"]
    assert [u["filename"] for u in ups] == ["again.csv", "again.csv", "first.csv"]
    assert ups[0]["requeued"] == 1 and ups[-1]["added"] == 2


def test_deleting_an_upload_entries_and_the_list(api):
    c = _upload_campaign(api)
    first = _send(api, c["id"], "a.csv", b"name,phone\nA,07700900001\nB,07700900002\n").json()
    _send(api, c["id"], "b.csv", b"name,phone\nC,07700900003\n")
    with Store(load_config().db_path) as s:
        live = next(i for i in s.list_items(c["id"]) if i["phone"] == "+447700900001")
        s.update_item(live["id"], {"state": "in_call"})
    r = api.delete(f"/voip/campaigns/{c['id']}/uploads/{first['upload_id']}").json()
    assert r["removed"] == 1 and r["kept_live"] == 1                       # the live call stays
    assert api.delete(f"/voip/campaigns/{c['id']}/items/{live['id']}").status_code == 409
    with Store(load_config().db_path) as s:
        other = next(i for i in s.list_items(c["id"]) if i["phone"] == "+447700900003")
    assert api.delete(f"/voip/campaigns/{c['id']}/items/{other['id']}").json()["ok"]
    assert api.delete(f"/voip/campaigns/{c['id']}/items/{other['id']}").status_code == 409
    r = api.delete(f"/voip/campaigns/{c['id']}/items").json()
    assert r["removed"] == 0 and r["kept_live"] == 1
    assert api.get(f"/voip/campaigns/{c['id']}/uploads").json()["uploads"] == []


# ── F. deleting call records ─────────────────────────────────────────────────
def test_call_records_can_be_deleted(api, monkeypatch):
    from xplogent.voip.recording import recordings_dir
    from xplogent.voip.service import get_service

    with Store(load_config().db_path) as s:
        real = s.start_call("outbound", "", "+447700900123")
        s.add_call_turn(real, "agent", "Hello")
        rec = recordings_dir() / f"{real}.wav"
        rec.write_bytes(b"RIFF")
        s.set_call_recording(real, str(rec))
        s.save_call_debug(real, {"x": 1})
        test1 = s.start_call("outbound", "", "201", test=True)
        test2 = s.start_call("inbound", "201", "", test=True)
        live = s.start_call("outbound", "", "+447700900999")
    monkeypatch.setitem(get_service().active, live, object())
    assert api.delete(f"/voip/calls/{live}").status_code == 409             # never a live call
    assert api.delete(f"/voip/calls/{real}").json()["deleted"] == [real]
    assert not rec.exists()
    with Store(load_config().db_path) as s:
        assert s.get_call(real) is None and s.get_call_debug(real) is None
    r = api.post("/voip/calls/delete-tests").json()
    assert sorted(r["deleted"]) == sorted([test1, test2])
    r = api.post("/voip/calls/delete", json={"ids": [live, 123456]}).json()
    assert r["deleted"] == [] and r["refused_live"] == [live]
    with Store(load_config().db_path) as s:
        assert s.get_call(live) is not None


# ── G. a call becomes training material ──────────────────────────────────────
def test_a_call_can_be_added_to_training(api, monkeypatch):
    from xplogent.voip import training

    kicked = []
    monkeypatch.setattr(training.worker, "kick", lambda cfg=None: kicked.append(1))
    with Store(load_config().db_path) as s:
        call = s.start_call("outbound", "", "+447700900123")
        s.add_call_turn(call, "agent", "Hello, is that Sarah?")
        s.add_call_turn(call, "caller", "Yes, speaking.")
        empty = s.start_call("outbound", "", "+447700900124")
    r = api.post(f"/voip/calls/{call}/training").json()
    assert r["ok"] and kicked
    with Store(load_config().db_path) as s:
        item = s.get_training_item(r["item_id"])
    assert item["kind"] == "call"
    assert "Agent: Hello, is that Sarah?" in open(item["path"], encoding="utf-8").read()
    assert api.post(f"/voip/calls/{empty}/training").status_code == 400


async def test_a_call_training_item_is_indexed_and_used_by_the_playbook(api, monkeypatch):
    from xplogent.voip import training

    monkeypatch.setattr(training.worker, "kick", lambda cfg=None: None)     # processed below, once

    with Store(load_config().db_path) as s:
        call = s.start_call("outbound", "", "+447700900123")
        s.add_call_turn(call, "agent", "Our shifts start at eight.")
    item_id = api.post(f"/voip/calls/{call}/training").json()["item_id"]
    res = await training.process_item(item_id, make_provider=lambda spec, **k: ScriptedProvider([]))
    assert res["ok"]
    with Store(load_config().db_path) as s:
        item = s.get_training_item(item_id)
        assert item["status"] == "done" and item["doc_id"]
        assert [t for t in s.training_transcripts(("recording", "call")) if "shifts start at eight" in t["transcript"]]


# ── review follow-up: a CRM campaign's opening and Q&A reach REAL dials ──────
async def test_a_real_crm_dial_carries_the_campaign_opening_and_answers(mock):  # noqa: F811
    """The CRM dial path built its brief by hand, so the opening line, agent name and Q&A only
    reached tests and the preview. Go through Dialler.tick, as a real call does."""
    from tests.test_dialler import FakeService, campaign
    from xplogent.voip.dialler import Dialler
    from xplogent.voip.qa import qa_section
    from xplogent.voip.service import opening_greeting

    cid = campaign(opening="Good {time_of_day}, may I speak with [Full Name]?", agent_name="Emma",
                   faq=[{"q": "Is it nights?", "a": "Days only."}])
    svc = FakeService()
    await Dialler(svc).tick()
    brief = svc.dialled[0][1]["brief"]
    assert brief["opening"].startswith("Good {time_of_day}") and brief["agent_name"] == "Emma"
    assert brief["faq"] == [{"q": "Is it nights?", "a": "Days only."}]
    assert brief["campaign_id"] == cid and brief["campaign_item_id"] and brief["attempt"] == 1
    assert brief["lock_token"] and brief["sale"]["salary"] and brief["candidate"]["first_name"] == "Sarah"

    v = load_config().voip
    line, _ = opening_greeting(v, {"direction": "outbound", "brief": brief}, None, {"first_name": "Sarah"}, None)
    assert "may i speak with sarah" in line.lower() and "AI assistant" in line and "[Full Name]" not in line
    assert "Days only." in qa_section(v.get("common_qa"), brief["faq"])


async def test_a_crm_campaign_without_an_opening_keeps_the_identity_line(mock):  # noqa: F811
    from tests.test_dialler import FakeService, campaign
    from xplogent.voip.dialler import Dialler

    campaign()
    svc = FakeService()
    await Dialler(svc).tick()
    brief = svc.dialled[0][1]["brief"]
    assert "opening" not in brief and "faq" not in brief
