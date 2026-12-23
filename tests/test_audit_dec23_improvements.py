"""23 Dec 2026: unanswered questions become answers, campaigns can be copied and deleted."""

from __future__ import annotations

import time

import pytest

from tests.conftest import ScriptedProvider
from tests.test_dialler import FakeService
from tests.test_standalone_campaigns import _client, _seed_upload, crm_off  # noqa: F401 - crm_off is a fixture
from xplogent.core.config import load_config
from xplogent.memory.store import Store
from xplogent.voip.dialler import Dialler
from xplogent.voip.service import log_knowledge_gap


def db():
    return Store(load_config().db_path)


@pytest.fixture
def api(monkeypatch, crm_off):  # noqa: F811
    from xplogent.interfaces.api import deps

    monkeypatch.setattr(deps, "build_provider", lambda spec, **k: ScriptedProvider([]))
    return _client()


def gaps(api):
    return [g["query"] for g in api.get("/voip/knowledge-gaps").json()["gaps"]]


def test_an_unanswered_question_is_answered_or_dismissed_in_one_step(api):
    for q in ("Do you sponsor visas?", "do you sponsor visas", "Is there parking?", "Do you have a cat?"):
        log_knowledge_gap(q)
    assert gaps(api)[0] == "do you sponsor visas" and len(gaps(api)) == 3       # one question, asked twice
    r = api.post("/voip/qa/add", json={"q": "Do you sponsor visas?", "a": "Yes, for nurses.",
                                       "gap": "do you sponsor visas"}).json()
    assert r["ok"] and api.get("/voip/qa").json()["qa"] == [{"q": "Do you sponsor visas?", "a": "Yes, for nurses."}]
    assert api.post("/voip/knowledge-gaps/dismiss", json={"query": "Do you have a cat?"}).json()["ok"]
    log_knowledge_gap("Do you have a cat?")                                     # asked again: still dismissed
    assert gaps(api) == ["Is there parking?"]
    assert api.post("/voip/qa/add", json={"q": "Is there parking?", "a": " "}).status_code == 400
    assert api.post("/voip/knowledge-gaps/dismiss", json={}).status_code == 400
    assert gaps(api) == ["Is there parking?"] and len(api.get("/voip/qa").json()["qa"]) == 1


def test_a_campaign_is_copied_without_its_list_or_sign_off(api):
    cid = _seed_upload(2, opening="Hello [Name]", consent_basis="cold", cold_signoff={"by": "Ann", "at": 1},
                       faq=[{"q": "Pay?", "a": "£12"}], max_sentences=6)
    c = api.post(f"/voip/campaigns/{cid}/copy").json()["campaign"]
    assert c["id"] != cid and c["name"] == "List (copy)" and not c["enabled"] and not c["counts"]
    assert (c["opening"], c["script"], c["transfer_to"], c["max_sentences"]) == ("Hello [Name]", "Hello script.", "201", 6)
    assert c["faq"] == [{"q": "Pay?", "a": "£12"}] and not c["cold_signoff"]
    assert api.post("/voip/campaigns/999/copy").status_code == 404


def test_deleting_a_campaign_keeps_its_calls_and_its_promises(api):
    cid = _seed_upload(3)
    with db() as s:
        first, second, third = s.list_items(cid)
        call = s.start_call("outbound", "", first["phone"])
        s.set_call_brief(call, {"campaign_id": cid, "campaign_item_id": first["id"]})
        s.update_item(second["id"], {"state": "retry_wait", "last_outcome": "callback", "next_at": time.time() + 9e4})
        s.update_item(third["id"], {"state": "in_call"})
    assert "off first" in api.delete(f"/voip/campaigns/{cid}").json()["error"]
    with db() as s:
        s.update_campaign(cid, {"enabled": 0})
    busy = api.delete(f"/voip/campaigns/{cid}")
    assert busy.status_code == 409 and "right now" in busy.json()["error"]
    with db() as s:
        assert not s.list_callbacks()                                           # refused: nothing moved
        s.update_item(third["id"], {"state": "done"})
    assert api.delete(f"/voip/campaigns/{cid}").json() == {"ok": True, "callbacks_moved": 1}
    with db() as s:
        assert s.get_campaign(cid) is None and not s.list_items(cid) and s.get_call(call)
        rows = s.list_callbacks()
    assert [(r["phone"], r["who"]) for r in rows] == [(second["phone"], "recruiter")]
    assert api.get(f"/voip/cdr?campaign_id={cid}").json()["total"] == 1
    assert api.delete(f"/voip/campaigns/{cid}").status_code == 404


async def test_someone_removed_while_the_checks_run_is_not_rung(crm_off, monkeypatch):  # noqa: F811
    from xplogent.voip import compliance

    cid = _seed_upload(1)

    async def screen(cfg, store, numbers, **kw):
        store.clear_items(cid)                                                  # removed on the dashboard
        return {"ok": True, "results": {}, "error": ""}
    monkeypatch.setattr(compliance, "required", lambda cfg, basis: True)
    monkeypatch.setattr(compliance, "screen", screen)
    svc = FakeService()
    await Dialler(svc).tick()
    assert svc.dialled == []
