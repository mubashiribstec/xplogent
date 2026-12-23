"""Phone calling agent: carrier webhook, media stream, calls, contacts, do-not-call."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import time
from pathlib import Path

from fastapi import APIRouter, Request, UploadFile, WebSocket
from fastapi.responses import JSONResponse

from xplogent.core.config import load_config
from xplogent.interfaces.api import deps
from xplogent.interfaces.api.security import token_matches
from xplogent.memory.store import Store

# Pages that only read the database are plain ``def``: FastAPI runs them on a worker thread, so a
# slow query never holds up the event loop that carries the calls' audio.
router = APIRouter()


# ── Phone calling agent (VoIP) ───────────────────────────────────────────


@router.post("/telephony/webhook/{secret}")
async def telephony_webhook(secret: str, request: Request):

    import json

    from xplogent.voip.service import get_service
    from xplogent.voip.telephony.telnyx import verify_signature

    v = load_config().voip or {}
    expected = str(v.get("webhook_secret", ""))
    if not expected or not token_matches(secret, expected):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    body = await request.body()
    public_key = str(v.get("telnyx_public_key") or "").strip()
    # The path secret alone is not enough: a leaked URL would let anyone fake "call answered"
    # and start paid Telnyx actions. Without the account's public key nothing is accepted.
    problem = verify_signature(public_key, request.headers.get("telnyx-signature-ed25519", ""),
                               request.headers.get("telnyx-timestamp", ""), body) if public_key \
        else "no Telnyx public key set (Calls → Phone lines → Telnyx)"
    if problem:
        deps.audit_event("voip_webhook_rejected", target=problem, risk="high", allowed=False)
        return JSONResponse({"error": "bad signature" if public_key else "signature check not set up"},
                            status_code=403)
    try:
        payload = json.loads(body)
    except ValueError:
        return JSONResponse({"error": "bad json"}, status_code=400)
    return await get_service().handle_webhook(payload)


@router.websocket("/ws/telephony/{token}")
async def ws_telephony(websocket: WebSocket, token: str) -> None:
    # The carrier can't send our dashboard token; the one-time stream token
    # (issued only after a verified webhook) authorises this socket instead.
    from xplogent.voip.service import get_service

    await get_service().run_media_socket(websocket, token)


@router.get("/voip/status")
async def voip_status() -> dict:
    from xplogent.voip.service import get_service

    cfg = load_config()
    v = cfg.voip or {}
    with Store(cfg.db_path) as store:
        out = {"enabled": bool(v.get("enabled")), "public_url": v.get("public_url", ""),
               "has_secret": bool(v.get("webhook_secret")),
               "webhook_path": "/telephony/webhook/<your webhook_secret>",
               "contacts": store.count_contacts(), "calls": store.count_calls(),
               "active": [c.summary() for c in get_service().active.values()]}
    from xplogent.voip.telephony.sip import current_line

    out["capacity"] = {line: {k: t.status()[k] for k in ("calls", "max_calls", "busy_24h", "last_busy_at")}
                       for line in ("trunk", "extension") if (t := current_line(line)) is not None}
    from xplogent.voip.service import spend_today

    out["spend_today"] = spend_today(cfg)
    out["daily_cost_cap"] = float(v.get("daily_cost_cap") or 0)
    return out


@router.post("/voip/sip/busy/clear")
async def voip_sip_busy_clear(body: dict | None = None) -> dict:
    """Acknowledge the "callers got busy" warning for a line (or both)."""
    from xplogent.voip.telephony.sip import current_line

    lines = [str((body or {}).get("line"))] if (body or {}).get("line") else ["trunk", "extension"]
    for line in lines:
        if (t := current_line(line)) is not None:
            t.clear_busy()
    return {"ok": True}


@router.get("/voip/readiness")
async def voip_readiness() -> dict:
    """Checklist of what's missing before Telnyx calls can work (Calls view)."""
    from xplogent.voip.readiness import checklist
    from xplogent.voip.telephony.sip import current_line, current_trunk

    cfg = load_config()
    trunk = current_trunk()
    ext = current_line("extension")
    items = checklist(cfg.voip or {}, cfg.model, sip_status=trunk.status() if trunk else None,
                      sip_extension_status=ext.status() if ext else None)
    from xplogent.voip import alerts

    day = alerts.recent(50, since=time.time() - 86400)
    items.append({"id": "alerts", "label": "No alerts in the last 24 hours", "ok": not day,
                  "required": False,
                  "detail": "" if not day else f"{len(day)} alert(s); latest: {day[0]['text'][:160]}"})
    return {"ready": all(i["ok"] for i in items if i["required"]), "items": items}


# ── campaigns (voip/dialler.py) ─────────────────────────────────────────────────
def _campaign_fields(body: dict, current: dict | None = None) -> tuple[dict, str]:
    """Validated campaign settings from a request (clamped to sane ranges)."""
    from xplogent.voip import crm
    from xplogent.voip.dialler import CONSENT, LINES
    from xplogent.voip.templates import TEMPLATES

    out: dict = {}

    def num(key, lo, hi, cast=float):
        if key in body:
            try:
                value = float(body[key])
            except (TypeError, ValueError):
                raise ValueError(f"{key} must be a number") from None
            if value != value or value in (float("inf"), float("-inf")) or isinstance(body[key], bool):
                raise ValueError(f"{key} must be a number")
            out[key] = cast(min(hi, max(lo, value)))

    try:
        num("max_concurrent", 1, 20, int)
        num("calls_per_min", 1, 60, int)
        num("radius_km", 1, 80)
        num("daily_cost_cap", 0, 100_000)
        num("per_call_cost_cap", 0, 100)
        num("max_call_seconds", 120, 1800, int)
    except ValueError as exc:
        return {}, str(exc)
    if "name" in body:
        out["name"] = " ".join(str(body["name"] or "").split())[:80]
    if "line" in body:
        if body["line"] not in LINES:
            return {}, "line must be telnyx, sip or extension"
        out["line"] = body["line"]
    if "consent_basis" in body:
        if body["consent_basis"] not in CONSENT:
            return {}, "consent_basis must be applied, registered or cold"
        out["consent_basis"] = body["consent_basis"]
        if body["consent_basis"] != "cold":
            out["cold_signoff"] = {}
    if "template" in body:
        if body["template"] and body["template"] not in TEMPLATES:
            return {}, "unknown template"
        out["template"] = body["template"] or ""
    if "retry_policy" in body:
        rp = body["retry_policy"] or {}
        try:
            gaps = [min(168.0, max(0.5, float(g))) for g in (rp.get("gaps_hours") or [2, 22, 24])][:5]
            out["retry_policy"] = {"max_attempts": int(min(5, max(1, int(rp.get("max_attempts") or 3)))),
                                   "gaps_hours": gaps}
        except (TypeError, ValueError):
            return {}, "retry_policy needs max_attempts and gaps_hours (numbers)"
    if "sale" in body and isinstance(body["sale"], dict):
        out["sale"] = crm._pick(body["sale"], crm.SALE_SPEC)
    if "sale_id" in body and current is None:
        try:
            out["sale_id"] = int(body["sale_id"])
        except (TypeError, ValueError):
            return {}, "sale_id must be a number"
    if "source" in body and current is None:               # fixed once the campaign exists
        if body["source"] not in ("crm", "upload"):
            return {}, "source must be crm or upload"
        out["source"] = body["source"]
    if "script" in body:
        script = str(body["script"] or "").replace("\r\n", "\n").strip()
        if len(script) > 2000:
            return {}, "the script is too long (at most 2,000 characters)"
        out["script"] = script
    if "agent_name" in body:
        out["agent_name"] = " ".join(str(body["agent_name"] or "").split())[:40]
    if "opening" in body:
        opening = " ".join(str(body["opening"] or "").split())
        if len(opening) > 300:
            return {}, "the opening line is too long (at most 300 characters)"
        out["opening"] = opening
    if "max_sentences" in body:
        try:
            n = int(body["max_sentences"] or 0)
        except (TypeError, ValueError):
            return {}, "max_sentences must be a number (0 = no cap)"
        out["max_sentences"] = 0 if n <= 0 else min(30, max(3, n))
    if "transfer_to" in body:
        target = transfer_target(str(body["transfer_to"] or ""))
        if body["transfer_to"] and not target:
            return {}, "transfer_to must be an extension or queue number (e.g. 201, 600) or a +country number"
        out["transfer_to"] = target
    if "faq" in body:
        from xplogent.voip.qa import clean_qa

        pairs, problem = clean_qa(body["faq"])
        if problem:
            return {}, problem
        out["faq"] = pairs
    return out, ""


def transfer_target(raw: str) -> str:
    """A campaign's transfer number: E.164 (+44…), or a PBX extension / queue (201, 600)."""
    from xplogent.voip.control import clean_number

    raw = raw.strip()
    if not raw:
        return ""
    short = re.sub(r"[\s()-]", "", raw)
    if re.fullmatch(r"[0-9*#]{2,15}", short) and not short.startswith("00"):
        return short
    return clean_number(raw)


def _campaign_view(store, c: dict, cfg) -> dict:
    import time as _time
    from datetime import datetime

    from xplogent.voip import hours
    from xplogent.voip.dialler import enable_problem

    tz, _ = hours._zone(cfg.voip or {}, None)
    midnight = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    preview = ""
    if c.get("source") == "upload" or str(c.get("opening") or "").strip():
        from xplogent.voip.dialler import campaign_brief
        from xplogent.voip.service import outreach_opening

        sample = {"candidate": {"name": "Sarah Khan", "first_name": "Sarah"}}
        preview = outreach_opening(cfg.voip or {}, campaign_brief(c, sample, test=True))
    return {**c, "counts": store.item_counts(c["id"]), "spend_today": store.campaign_spend_since(c["id"], midnight),
            "calls_last_minute": store.campaign_calls_since(c["id"], _time.time() - 60),
            "enable_problem": enable_problem(cfg, c), "opening_preview": preview}


@router.get("/voip/campaigns")
def voip_campaigns() -> dict:
    cfg = load_config()
    with Store(cfg.db_path) as store:
        rows = [_campaign_view(store, c, cfg) for c in store.list_campaigns()]
    return {"campaigns": rows, "stop_all": bool(((cfg.voip or {}).get("campaigns") or {}).get("stop_all")),
            "agent_on": bool((cfg.voip or {}).get("enabled"))}


@router.post("/voip/campaigns")
async def voip_campaign_create(body: dict) -> dict:
    fields, problem = _campaign_fields(body)
    if problem:
        return {"ok": False, "error": problem}
    if fields.get("source") == "upload":
        return _create_upload_campaign(fields)
    if not fields.get("sale_id"):
        return {"ok": False, "error": "pick a vacancy (sale_id)"}
    cfg = load_config()
    mode = str((cfg.voip or {}).get("telephony") or "telnyx")
    fields.setdefault("line", {"sip": "sip", "extension": "extension"}.get(mode, "telnyx"))
    fields.setdefault("template", "kingsbury_outbound_screener")
    fields.setdefault("name", f"{(fields.get('sale') or {}).get('job_title') or 'Vacancy'} #{fields['sale_id']}")
    fields.setdefault("retry_policy", {"max_attempts": 3, "gaps_hours": [2, 22, 24]})
    fields["enabled"] = 0
    with Store(cfg.db_path) as store:
        cid = store.create_campaign(fields)
        view = _campaign_view(store, store.get_campaign(cid), cfg)
    deps.audit_event("voip_campaign_create", target=f"{cid}: sale {fields['sale_id']}", risk="medium")
    return {"ok": True, "campaign": view}


def _create_upload_campaign(fields: dict) -> dict:
    """A standalone campaign: its own uploaded list, no vacancy and no CRM."""
    if not fields.get("name"):
        return {"ok": False, "error": "give the campaign a name"}
    if not fields.get("consent_basis"):
        return {"ok": False, "error": "pick the consent basis (applied, registered or cold)"}
    cfg = load_config()
    mode = str((cfg.voip or {}).get("telephony") or "telnyx")
    fields.setdefault("line", {"sip": "sip", "extension": "extension"}.get(mode, "telnyx"))
    fields.update(template="", sale_id=None, enabled=0)
    fields.setdefault("max_call_seconds", 240)          # short outreach calls
    fields.setdefault("retry_policy", {"max_attempts": 3, "gaps_hours": [2, 22, 24]})
    with Store(cfg.db_path) as store:
        cid = store.create_campaign(fields)
        view = _campaign_view(store, store.get_campaign(cid), cfg)
    deps.audit_event("voip_campaign_create", target=f"{cid}: upload list", risk="medium")
    return {"ok": True, "campaign": view}


@router.post("/voip/campaigns/{campaign_id}/items/upload")
async def voip_campaign_upload(campaign_id: int, request: Request, file: UploadFile):
    """An Excel (.xlsx) or CSV list of Name + Phone for an upload campaign. Bad rows are skipped
    and reported; numbers already in the campaign are skipped, or with ``?requeue=1`` ("call
    again") put back in the queue as new (never a do-not-call number or one in a call)."""
    from xplogent.voip import upload

    requeue = str(request.query_params.get("requeue") or "").lower() in ("1", "true", "yes", "on")

    try:
        if int(request.headers.get("content-length") or 0) > upload.MAX_BYTES + 64 * 1024:
            return JSONResponse({"ok": False, "error": "the file is too large (at most 5 MB)"}, status_code=400)
    except ValueError:
        pass
    cfg = load_config()
    with Store(cfg.db_path) as store:
        c = store.get_campaign(campaign_id)
    if c is None:
        return JSONResponse({"ok": False, "error": "no such campaign"}, status_code=404)
    if c.get("source") != "upload":
        return JSONResponse({"ok": False, "error": "this campaign takes its candidates from the CRM, not a file"},
                            status_code=400)
    data = await file.read(upload.MAX_BYTES + 1)
    try:                                   # off the event loop: live calls keep their audio
        parsed = await asyncio.to_thread(upload.parse_contacts, file.filename or "", data)
    except upload.UploadError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    def queue() -> dict:
        with Store(cfg.db_path) as store:
            res = upload.queue_contacts(store, campaign_id, parsed, line=str(c.get("line") or ""),
                                        requeue=requeue, filename=file.filename or "")
            res["campaign"] = _campaign_view(store, store.get_campaign(campaign_id), cfg)
            return res

    out = await asyncio.to_thread(queue)
    deps.audit_event("voip_campaign_upload", target=f"{campaign_id}: +{out['added']} "
                     f"({out['requeued']} called again, {out['duplicates_skipped']} duplicate, "
                     f"{out['invalid_total']} invalid)", risk="medium")
    return out


@router.post("/voip/campaigns/{campaign_id}/copy")
def voip_campaign_copy(campaign_id: int):
    """A new campaign (off, with an empty list) with this one's script, answers and settings. A
    cold-calling sign-off is not copied: it was given for that campaign."""
    cfg = load_config()
    with Store(cfg.db_path) as store:
        c = store.get_campaign(campaign_id)
        if c is None:
            return JSONResponse({"ok": False, "error": "no such campaign"}, status_code=404)
        fields = {k: c[k] for k in store._CAMPAIGN_FIELDS if k not in ("enabled", "paused_reason", "cold_signoff")}
        cid = store.create_campaign({**fields, "name": f"{str(c['name'])[:110]} (copy)", "enabled": 0})
        view = _campaign_view(store, store.get_campaign(cid), cfg)
    deps.audit_event("voip_campaign_copy", target=f"{campaign_id} -> {cid}", risk="medium")
    return {"ok": True, "campaign": view}


@router.delete("/voip/campaigns/{campaign_id}")
def voip_campaign_delete(campaign_id: int):
    """Delete a campaign and its list. Its calls stay in the CDR Report, and anyone it promised to
    ring back goes on the callback list for a person."""
    from xplogent.voip.dialler import hand_to_person

    cfg = load_config()
    with Store(cfg.db_path) as store:
        promised = [it for it in store.waiting_callbacks() if it["campaign_id"] == campaign_id]
        if problem := store.delete_campaign(campaign_id):
            return JSONResponse({"ok": False, "error": problem}, status_code=404 if "no such" in problem else 409)
        moved = sum(bool(hand_to_person(cfg, store, it, "Promised by a campaign that has been deleted."))
                    for it in promised)
    deps.audit_event("voip_campaign_delete", target=str(campaign_id), risk="high")
    return {"ok": True, "callbacks_moved": moved}


@router.get("/voip/campaigns/{campaign_id}/uploads")
def voip_campaign_uploads(campaign_id: int) -> dict:
    """Every list uploaded to this campaign: file, when, and what it added."""
    with Store(load_config().db_path) as store:
        return {"uploads": store.list_uploads(campaign_id)}


@router.delete("/voip/campaigns/{campaign_id}/uploads/{upload_id}")
async def voip_campaign_upload_delete(campaign_id: int, upload_id: int) -> dict:
    """Remove an upload and the entries it added (anyone being called right now stays).
    Call records are kept: delete those in the CDR Report."""
    cfg = load_config()
    with Store(cfg.db_path) as store:
        res = store.delete_upload(campaign_id, upload_id)
        view = _campaign_view(store, store.get_campaign(campaign_id), cfg) if store.get_campaign(campaign_id) else None
    deps.audit_event("voip_campaign_upload_delete", target=f"{campaign_id}/{upload_id}: -{res['removed']}",
                     risk="medium")
    return {"ok": True, **res, "campaign": view}


@router.delete("/voip/campaigns/{campaign_id}/items/{item_id}")
async def voip_campaign_item_delete(campaign_id: int, item_id: int):
    with Store(load_config().db_path) as store:
        problem = store.delete_item(campaign_id, item_id)
    if problem:
        return JSONResponse({"ok": False, "error": problem}, status_code=409)
    deps.audit_event("voip_campaign_item_delete", target=f"{campaign_id}/{item_id}", risk="medium")
    return {"ok": True}


@router.delete("/voip/campaigns/{campaign_id}/items")
async def voip_campaign_items_clear(campaign_id: int) -> dict:
    """Empty the campaign's list and its upload history (anyone being called right now stays)."""
    with Store(load_config().db_path) as store:
        res = store.clear_items(campaign_id)
    deps.audit_event("voip_campaign_items_clear", target=f"{campaign_id}: -{res['removed']}", risk="high")
    return {"ok": True, **res}


@router.get("/voip/qa")
async def voip_qa() -> dict:
    """The Common questions: asked on many calls, with the answer to give (every call)."""
    from xplogent.voip.qa import MAX_A, MAX_PAIRS, MAX_Q

    return {"qa": list((load_config().voip or {}).get("common_qa") or []),
            "limits": {"pairs": MAX_PAIRS, "question": MAX_Q, "answer": MAX_A}}


@router.post("/voip/qa/add")
async def voip_qa_add(body: dict):
    """Answer a question from a call: one more Common question. ``gap`` is the wording it was
    asked in, which then leaves the list of unanswered questions."""
    from xplogent.core.config import save_user_config
    from xplogent.voip.qa import clean_qa
    from xplogent.voip.service import settle_knowledge_gap

    now = list((load_config().voip or {}).get("common_qa") or [])
    pair = {"q": str(body.get("q") or ""), "a": str(body.get("a") or "")}
    pairs, problem = clean_qa([*now, pair])
    if not problem and not (pair["q"].strip() and pair["a"].strip()):
        problem = "give both the question and its answer"
    if problem:
        return JSONResponse({"ok": False, "error": problem}, status_code=400)
    save_user_config({"voip": {"common_qa": pairs}})
    if str(body.get("gap") or "").strip():
        settle_knowledge_gap(str(body["gap"]))
    deps.audit_event("voip_common_qa", target=f"{len(pairs)} questions")
    return {"ok": True, "qa": pairs}


@router.get("/voip/knowledge-gaps")
def voip_knowledge_gaps() -> dict:
    """What callers asked that the knowledge base could not answer, most asked first."""
    from xplogent.voip.service import top_knowledge_gaps

    return {"gaps": top_knowledge_gaps(20)}


@router.post("/voip/knowledge-gaps/dismiss")
def voip_knowledge_gap_dismiss(body: dict):
    from xplogent.voip.service import settle_knowledge_gap

    query = str(body.get("query") or "").strip()
    if not query:
        return JSONResponse({"ok": False, "error": "which question?"}, status_code=400)
    settle_knowledge_gap(query)
    return {"ok": True}


@router.put("/voip/qa")
async def voip_qa_save(body: dict):
    from xplogent.core.config import save_user_config
    from xplogent.voip.qa import clean_qa

    pairs, problem = clean_qa((body or {}).get("qa"))
    if problem:
        return JSONResponse({"ok": False, "error": problem}, status_code=400)
    save_user_config({"voip": {"common_qa": pairs}})     # a list replaces the stored one
    deps.audit_event("voip_common_qa", target=f"{len(pairs)} questions")
    return {"ok": True, "qa": pairs}


@router.post("/voip/campaigns/{campaign_id}/test-call")
async def voip_campaign_test_call(campaign_id: int, body: dict) -> dict:
    """Ring a test number with this campaign's script, as a test: no CRM lookup or dial lock,
    not counted, nothing on the list changes, and the 2-a-day rule doesn't apply."""
    from xplogent.voip.dialler import campaign_brief
    from xplogent.voip.service import get_service

    cfg = load_config()
    with Store(cfg.db_path) as store:
        c = store.get_campaign(campaign_id)
    if c is None:
        return {"ok": False, "error": "no such campaign"}
    number = str(body.get("number") or "").strip()
    if not number:
        return {"ok": False, "error": "enter your test number"}
    name = " ".join(str(body.get("name") or "").split())[:80] or "Sarah Khan"
    brief = campaign_brief(c, {"candidate": {"name": name, "first_name": name.split()[0]}}, test=True)
    res = await get_service().dial(number, cfg, test=True, via=str(c.get("line") or "telnyx"), brief=brief)
    deps.audit_event("voip_campaign_test_call", target=f"{campaign_id} -> {number}: {res.get('ok')}", risk="low")
    return res


@router.get("/voip/campaigns/{campaign_id}")
def voip_campaign(campaign_id: int, limit: int = 200) -> dict:
    limit = max(1, min(int(limit), 2000))
    cfg = load_config()
    with Store(cfg.db_path) as store:
        c = store.get_campaign(campaign_id)
        if c is None:
            return JSONResponse({"ok": False, "error": "no such campaign"}, status_code=404)
        items = [{k: it[k] for k in ("id", "applicant_id", "phone", "name", "state", "attempts", "next_at",
                                     "last_outcome", "last_call_id", "skip_reason", "updated_at")}
                 | {"distance_miles": (it["brief"].get("candidate") or {}).get("distance_miles")}
                 for it in store.list_items(campaign_id, max(1, min(limit, 1000)))]
        return {"ok": True, "campaign": _campaign_view(store, c, cfg), "items": items}


@router.patch("/voip/campaigns/{campaign_id}")
async def voip_campaign_update(campaign_id: int, body: dict) -> dict:
    cfg = load_config()
    with Store(cfg.db_path) as store:
        c = store.get_campaign(campaign_id)
        if c is None:
            return {"ok": False, "error": "no such campaign"}
        fields, problem = _campaign_fields(body, c)
        if problem:
            return {"ok": False, "error": problem}
        if fields.get("consent_basis") == "cold" and c.get("consent_basis") != "cold":
            fields["enabled"] = 0                 # a change to cold needs the sign-off again
        store.update_campaign(campaign_id, fields)
        view = _campaign_view(store, store.get_campaign(campaign_id), cfg)
    deps.audit_event("voip_campaign_update", target=f"{campaign_id}: {', '.join(fields)}", risk="low")
    return {"ok": True, "campaign": view}


@router.post("/voip/campaigns/{campaign_id}/enable")
async def voip_campaign_enable(campaign_id: int, body: dict | None = None) -> dict:
    from xplogent.voip.dialler import enable_problem

    on = bool((body or {}).get("on", True))
    cfg = load_config()
    with Store(cfg.db_path) as store:
        c = store.get_campaign(campaign_id)
        if c is None:
            return {"ok": False, "error": "no such campaign"}
        if on and (problem := enable_problem(cfg, c)):
            return {"ok": False, "error": problem}
        store.update_campaign(campaign_id, {"enabled": int(on), "paused_reason": ""})
        view = _campaign_view(store, store.get_campaign(campaign_id), cfg)
    deps.audit_event("voip_campaign_on" if on else "voip_campaign_off", target=str(campaign_id), risk="medium")
    return {"ok": True, "campaign": view}


@router.post("/voip/campaigns/{campaign_id}/cold-signoff")
async def voip_campaign_cold_signoff(campaign_id: int, body: dict) -> dict:
    """An admin confirms cold calling for this campaign is lawful (recorded and audited)."""
    import time as _time

    by = " ".join(str(body.get("by") or "").split())[:80]
    if not by or not body.get("confirm"):
        return {"ok": False, "error": "type your name and tick the confirmation"}
    cfg = load_config()
    with Store(cfg.db_path) as store:
        if store.get_campaign(campaign_id) is None:
            return {"ok": False, "error": "no such campaign"}
        store.update_campaign(campaign_id, {"cold_signoff": {"by": by, "at": _time.time()}})
        view = _campaign_view(store, store.get_campaign(campaign_id), cfg)
    deps.audit_event("voip_campaign_cold_signoff", target=f"{campaign_id} by {by}", risk="high", allowed=True)
    return {"ok": True, "campaign": view}


@router.post("/voip/campaigns/{campaign_id}/refill")
async def voip_campaign_refill(campaign_id: int) -> dict:
    """Ask the CRM for this vacancy's next candidates now."""
    from xplogent.voip.service import get_service

    cfg = load_config()
    with Store(cfg.db_path) as store:
        c = store.get_campaign(campaign_id)
    if c is None:
        return {"ok": False, "error": "no such campaign"}
    if c.get("source") == "upload":
        return {"ok": False, "error": "an upload campaign has no CRM: add people by uploading a file"}
    return await get_service().dialler.refill(cfg, c)


@router.post("/voip/campaigns/stop-all")
async def voip_campaigns_stop_all(body: dict | None = None) -> dict:
    """The big red button (or resume with {"stop": false}). Calls in progress finish."""
    from xplogent.core.config import save_user_config

    stop = bool((body or {}).get("stop", True))
    save_user_config({"voip": {"campaigns": {"stop_all": stop}}})
    deps.audit_event("voip_campaigns_stop_all" if stop else "voip_campaigns_resume_all", risk="high")
    return {"ok": True, "stop_all": stop}


@router.get("/voip/callbacks")
def voip_callbacks(limit: int = 50) -> dict:
    """Callbacks the agent promised: the AI places its own at the agreed time; a recruiter's
    (``who: recruiter``) is for a person to dial by hand."""
    limit = max(1, min(int(limit), 500))
    with Store(load_config().db_path) as store:
        rows = store.list_callbacks(max(1, min(limit, 200)))
    return {"callbacks": [{k: r.get(k) for k in ("id", "call_id", "phone", "via", "at", "spoken", "status",
                                                 "detail", "next_call_id", "note")}
                          | {"who": r.get("who") or "ai", "name": r.get("name") or ""} for r in rows]}


@router.post("/voip/callbacks/{callback_id}/done")
async def voip_callback_done(callback_id: int) -> dict:
    """A person has made this callback (recruiter callbacks are dialled by hand, never by us)."""
    with Store(load_config().db_path) as store:
        store.set_callback_status(callback_id, "done", "called by a person (marked in the dashboard)")
    deps.audit_event("voip_callback_done", target=str(callback_id), risk="low")
    return {"ok": True}


@router.post("/voip/callbacks/{callback_id}/cancel")
async def voip_callback_cancel(callback_id: int) -> dict:
    with Store(load_config().db_path) as store:
        store.set_callback_status(callback_id, "cancelled", "cancelled from the dashboard")
    deps.audit_event("voip_callback_cancel", target=str(callback_id), risk="low")
    return {"ok": True}


@router.get("/voip/alerts")
async def voip_alerts(limit: int = 20) -> dict:
    """Recent alerts and whether a webhook address is saved (never the address itself)."""
    limit = max(1, min(int(limit), 200))
    from xplogent.voip import alerts

    return {"alerts": alerts.recent(max(1, min(limit, 200))),
            "webhook_set": bool(os.environ.get(alerts.WEBHOOK_ENV, "").strip()),
            "min_gap_minutes": ((load_config().voip or {}).get("alerts") or {}).get("min_gap_minutes", 15)}


@router.post("/voip/alerts/test")
async def voip_alerts_test() -> dict:
    """Send a test message to the alert webhook."""
    from xplogent.voip import alerts

    return await alerts.send_test()


@router.get("/voip/hours")
async def voip_hours() -> dict:
    """The calling-hours profile: each weekday's window, open now or not, the next allowed time."""
    from xplogent.voip.hours import describe

    return describe(load_config().voip or {})


@router.post("/voip/hours")
async def voip_hours_save(body: dict | None = None) -> dict:
    """Save weekday windows / bank-holiday rule (validated, so a typo can't open Sunday)."""
    from xplogent.core.config import save_user_config
    from xplogent.voip.hours import DAYS, describe, profile_problems

    body = body or {}
    patch: dict = {}
    if "enabled" in body:
        patch["enabled"] = bool(body["enabled"])
    for key in ("start", "end", "timezone"):
        if key in body:
            patch[key] = str(body[key] or "").strip()
    if isinstance(body.get("days"), dict):
        patch["days"] = {d: str(body["days"][d] or "").strip() for d in DAYS if d in body["days"]}
    if "bank_holidays" in body:
        patch["bank_holidays"] = "closed" if body["bank_holidays"] in (True, "closed") else "open"
    if "bank_holiday_region" in body:
        patch["bank_holiday_region"] = str(body["bank_holiday_region"])
    problems = profile_problems(patch)
    if patch.get("timezone"):
        try:
            from zoneinfo import ZoneInfo

            ZoneInfo(patch["timezone"])
        except Exception:  # noqa: BLE001
            problems.append(f"unknown time zone {patch['timezone']!r} (e.g. Europe/London)")
    if problems:
        return {"ok": False, "error": "; ".join(problems)}
    save_user_config({"voip": {"calling_hours": patch}})
    deps.audit_event("voip_hours_saved", target=json.dumps(patch)[:300], risk="low")
    return {"ok": True, **describe(load_config().voip or {})}


@router.post("/voip/hours/refresh")
async def voip_hours_refresh() -> dict:
    """Download gov.uk's bank holidays now (normally weekly)."""
    from xplogent.voip.hours import describe, refresh_bank_holidays

    res = await refresh_bank_holidays(force=True)
    return {**res, **describe(load_config().voip or {})}


@router.post("/voip/telnyx/test")
async def voip_telnyx_test() -> dict:
    """Validate the saved Telnyx key (and application ID, and its webhook URL)."""
    import httpx

    from xplogent.voip.telephony.telnyx import TelnyxClient

    v = load_config().voip or {}
    client = TelnyxClient(api_key_env=str(v.get("api_key_env", "TELNYX_API_KEY")))
    if not client.has_key:
        await client.aclose()
        return {"ok": False, "error": "no Telnyx API key saved yet"}
    expected = ""
    if v.get("public_url") and v.get("webhook_secret"):
        expected = f"{str(v['public_url']).rstrip('/')}/telephony/webhook/{v['webhook_secret']}"
    try:
        await client.balance()
        out: dict = {"ok": True, "key": "valid"}
        app_id = str(v.get("connection_id") or "").strip()
        if app_id:
            app = await client.get_application(app_id)
            hook = str(app.get("webhook_event_url") or "")
            out.update(application=app.get("application_name") or app_id, webhook_in_telnyx=hook,
                       webhook_matches=bool(expected) and hook == expected)
            if expected and hook != expected:
                out["warning"] = ("the application's webhook URL in Telnyx is different from "
                                  "the one shown here; paste this one into Telnyx")
        return out
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        msg = {401: "Telnyx rejected the API key", 403: "the API key lacks permission",
               404: "no Voice API application with that ID"}.get(code, f"Telnyx answered HTTP {code}")
        return {"ok": False, "error": msg}
    except httpx.HTTPError as exc:
        return {"ok": False, "error": f"cannot reach Telnyx: {type(exc).__name__}"}
    finally:
        await client.aclose()


@router.post("/voip/speech/test")
async def voip_speech_test(body: dict | None = None) -> dict:
    """Speak a test sentence with the configured voice, then (optionally) transcribe it
    back with the configured speech-to-text: checks both directions end to end.

    ``tts`` previews another voice (e.g. a Voice Agent voice) without saving it, and
    ``play: true`` returns the audio (base64 WAV) so the dashboard can play it."""
    import base64
    import time

    from xplogent.voip.audio import resample
    from xplogent.voip.providers import build_stt, build_tts, pcm_to_wav

    body = body or {}
    v = load_config().voip or {}
    sentence = str(body.get("text") or "Hello, this is a voice test from your phone agent.")[:300]
    out: dict = {"ok": False, "sentence": sentence}
    preview = body.get("tts") if isinstance(body.get("tts"), dict) else {}
    # A preview naming its provider stands alone (no stray URL or model from the saved voice).
    tts_cfg = dict(preview) if preview.get("provider") else {**(v.get("tts", {}) or {}), **preview}
    tts = build_tts(tts_cfg)
    try:
        started = time.monotonic()
        chunks = [c async for c in tts.synthesize(sentence)]
        pcm = b"".join(chunks)
        out["tts_ms"] = round((time.monotonic() - started) * 1000)
        out["audio_seconds"] = round(len(pcm) / 2 / tts.sample_rate, 2)
        if not pcm:
            out["error"] = "text-to-speech returned no audio"
            return out
    except Exception as exc:  # noqa: BLE001 - report, don't 500
        out["error"] = f"text-to-speech failed: {exc}"
        return out
    finally:
        await tts.aclose()
    out["ok"] = True
    if body.get("play"):
        out["wav"] = base64.b64encode(pcm_to_wav(pcm, tts.sample_rate)).decode()
    if body.get("stt", True):
        stt = build_stt(v.get("stt", {}) or {})
        try:
            started = time.monotonic()
            out["transcript"] = await asyncio.wait_for(
                stt.transcribe(resample(pcm, tts.sample_rate, 16000)), timeout=600)
            out["stt_ms"] = round((time.monotonic() - started) * 1000)
        except Exception as exc:  # noqa: BLE001
            out["ok"] = False
            out["error"] = f"speech-to-text failed: {exc or type(exc).__name__}"
        finally:
            await stt.aclose()
    return out


@router.post("/voip/demo")
async def voip_demo(body: dict | None = None) -> dict:
    """Demo mode: ``{"on": true}`` seeds sample calls (badged, never counted or sent),
    ``{"on": false}`` removes them. Real calls are never touched."""
    from xplogent.voip import demo

    with Store(load_config().db_path) as store:
        if (body or {}).get("on"):
            n = demo.seed(store)
            deps.audit_event("voip_demo_on", target=f"{n} sample calls", risk="low")
            return {"ok": True, "demo_calls": n}
        n = store.clear_demo_calls()
    deps.audit_event("voip_demo_off", target=f"{n} sample calls removed", risk="low")
    return {"ok": True, "demo_calls": 0, "removed": n}


@router.get("/voip/speech/voices")
async def voip_speech_voices(provider: str = "") -> dict:
    """Voices for the Speech card's picker (the configured TTS, or ``provider``)."""
    from xplogent.voip.providers import list_voices

    tts = dict((load_config().voip or {}).get("tts") or {})
    if provider:
        tts["provider"] = provider
    try:
        return {"ok": True, "voices": await asyncio.wait_for(list_voices(tts), timeout=15)}
    except Exception as exc:  # noqa: BLE001 - shown in the card
        return {"ok": False, "voices": [], "error": f"{type(exc).__name__}: {exc}"[:300]}


# ── Deepgram Voice Agent (voip.mode: voice_agent) ───────────────────────────────────
@router.get("/voip/voice-agent/models")
async def voip_voice_agent_models() -> dict:
    """The Deepgram-hosted models the Voice Agent can think with (live list, else built in)."""
    from xplogent.voip.voice_agent import think_models

    return {"ok": True, "models": await think_models(os.environ.get("DEEPGRAM_API_KEY", ""))}


@router.get("/voip/voice-agent/voices")
async def voip_voice_agent_voices(provider: str = "deepgram") -> dict:
    """Voices for the Voice Agent's chosen voice provider: Deepgram Aura-2 (UK first), Flux,
    the original Aura, OpenAI's set, or your own ElevenLabs / Cartesia account's voices."""
    from xplogent.voip.providers import (
        AURA_V1_VOICES,
        DEEPGRAM_VOICES,
        FLUX_VOICES,
        OPENAI_VOICES,
        list_voices,
    )

    fixed = {"deepgram": DEEPGRAM_VOICES, "flux": FLUX_VOICES, "aura": AURA_V1_VOICES,
             "openai": [{"id": v, "name": v.title()} for v in OPENAI_VOICES]}
    if provider in fixed:
        return {"ok": True, "voices": [dict(v) for v in fixed[provider]]}
    if provider not in ("elevenlabs", "cartesia"):
        return {"ok": False, "voices": [], "error": f"unknown voice provider: {provider}"}
    try:
        return {"ok": True, "voices": await asyncio.wait_for(list_voices({"provider": provider}), timeout=15)}
    except Exception as exc:  # noqa: BLE001 - shown in the card (usually a missing key)
        return {"ok": False, "voices": [], "error": f"{type(exc).__name__}: {exc}"[:300]}


@router.post("/voip/voice-agent/test")
async def voip_voice_agent_test() -> dict:
    """Connect to the Deepgram Voice Agent with the saved choices, send one typed turn and
    time the first audio (no call is placed)."""
    from xplogent.voip.voice_agent import DEFAULT_URL, probe

    va = dict((load_config().voip or {}).get("voice_agent") or {})
    return await probe(va, os.environ.get("DEEPGRAM_API_KEY", ""), dict(os.environ),
                       url=str(va.get("url") or DEFAULT_URL))


@router.get("/voip/calls")
def voip_calls(limit: int = 100) -> dict:
    limit = max(1, min(int(limit), 1000))
    with Store(load_config().db_path) as store:
        out = store.list_calls(limit)
    return {"calls": out}


def _cdr_filters(request: Request) -> dict:
    """The CDR report's filters from the query string (unknown or bad values are ignored)."""
    p = request.query_params

    def num(key: str) -> float | None:
        try:
            value = float(p[key]) if p.get(key) not in (None, "") else None
        except ValueError:
            return None
        return value if value is not None and abs(value) < 1e15 else None      # not nan or infinity

    camp = num("campaign_id")
    return {"q": p.get("q", ""), "direction": p.get("direction", ""), "outcome": p.get("outcome", "")[:40],
            "line": p.get("line", ""), "answered": p.get("answered", ""), "date_from": num("from"),
            "date_to": num("to"), "campaign_id": int(camp) if camp else None,
            "include_test": p.get("test") in ("1", "true"), "include_demo": p.get("demo") in ("1", "true"),
            "transcripts": p.get("transcripts") in ("1", "true"), "sort": p.get("sort", "newest")}


@router.get("/voip/cdr")
def voip_cdr(request: Request, page: int = 1, per_page: int = 50) -> dict:
    """The CDR report: every AI call, searchable and filterable, with totals."""
    page, per_page = max(1, min(int(page), 100_000)), max(1, min(int(per_page), 500))
    per_page = max(10, min(int(per_page), 200))
    page = max(1, int(page))
    with Store(load_config().db_path) as store:
        out = store.search_calls(**_cdr_filters(request), limit=per_page, offset=(page - 1) * per_page)
        out["outcomes"] = store.cdr_outcomes()
    return {"ok": True, "page": page, "per_page": per_page, **out}


CDR_CSV_MAX = 50_000
CDR_COLUMNS = (("id", "Call ID"), ("started", "Started"), ("ended", "Ended"), ("direction", "Direction"),
               ("number", "Customer number"), ("from_number", "From"), ("to_number", "To"), ("name", "Name"),
               ("job", "Job"), ("campaign_id", "Campaign"), ("applicant_id", "CRM applicant"),
               ("line_label", "Line"), ("duration_s", "Duration (s)"), ("answered", "Answered"),
               ("outcome", "Outcome"), ("end_reason", "Ended by"), ("cost", "Est. cost ($)"),
               ("crm_status", "CRM"), ("recording", "Recording"), ("test", "Test"), ("summary", "Summary"))


def _csv_cell(value) -> str:
    """Text for a spreadsheet: never a formula (a summary starting with = or + stays text)."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


@router.get("/voip/cdr.csv")
async def voip_cdr_csv(request: Request):
    """The CDR report as a CSV file (the same filters; up to 50,000 rows)."""
    import csv
    import io
    from datetime import datetime

    from fastapi.responses import Response

    filters = _cdr_filters(request)

    def iso(t) -> str:
        return datetime.fromtimestamp(float(t)).isoformat(sep=" ", timespec="seconds") if t else ""

    def build() -> str:                    # up to 50,000 rows: off the event loop
        with Store(load_config().db_path) as store:
            rows = store.search_calls(**filters, limit=CDR_CSV_MAX)["rows"]
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow([label for _, label in CDR_COLUMNS])
        for r in rows:
            r = {**r, "started": iso(r.get("started_at")), "ended": iso(r.get("ended_at")),
                 "answered": "yes" if r.get("answered") else "no",
                 "recording": "yes" if r.get("recording") else "", "test": "yes" if r.get("test") else ""}
            w.writerow([_csv_cell(r.get(key)) for key, _ in CDR_COLUMNS])
        return buf.getvalue()

    body = await asyncio.to_thread(build)
    name = f"xplogent-cdr-{datetime.now():%Y%m%d-%H%M}.csv"
    return Response("\ufeff" + body, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/voip/calls/{call_id}")
def voip_call(call_id: int) -> dict:
    with Store(load_config().db_path) as store:
        out = store.get_call(call_id)
    return {"call": out}


def _delete_calls(ids: list[int]) -> dict:
    """Delete call records (transcript, diagnostics, recording file). A live call is refused."""
    from pathlib import Path

    from xplogent.voip.recording import recordings_dir
    from xplogent.voip.service import get_service

    live = set(get_service().active)
    wanted = [int(i) for i in ids]
    refused = [i for i in wanted if i in live]
    with Store(load_config().db_path) as store:
        unsent = store.unsent_calls([i for i in wanted if i not in live])
        gone = store.delete_calls([i for i in wanted if i not in live])
    base = recordings_dir().resolve()
    for row in gone:
        path = Path(row["recording"]) if row["recording"] else None
        with contextlib.suppress(OSError):
            if path is not None and path.is_file() and base in path.resolve().parents:
                path.unlink()
    return {"deleted": [r["id"] for r in gone], "refused_live": refused, "kept_unsent": unsent}


@router.delete("/voip/calls/{call_id}")
async def voip_call_delete(call_id: int):
    res = _delete_calls([call_id])
    if res["refused_live"]:
        return JSONResponse({"ok": False, "error": "this call is still going on: end it first"}, status_code=409)
    if res["kept_unsent"]:
        return JSONResponse({"ok": False, "error": "this call's summary hasn't reached the CRM yet: it is sent "
                                                   "again automatically, delete the call after that"}, status_code=409)
    if not res["deleted"]:
        return JSONResponse({"ok": False, "error": "no such call"}, status_code=404)
    deps.audit_event("voip_call_delete", target=str(call_id), risk="high")
    return {"ok": True, **res}


@router.post("/voip/calls/delete")
async def voip_calls_delete(body: dict) -> dict:
    """Delete several call records at once (the CDR Report's "Delete selected")."""
    try:
        ids = [int(i) for i in (body or {}).get("ids") or []][:1000]
    except (TypeError, ValueError):
        return {"ok": False, "error": "ids must be call numbers"}
    res = _delete_calls(ids)
    deps.audit_event("voip_calls_delete", target=f"{len(res['deleted'])} call(s)", risk="high")
    return {"ok": True, **res}


@router.post("/voip/calls/delete-tests")
async def voip_calls_delete_tests() -> dict:
    """Delete every test call (browser tests, test numbers, campaign tests)."""
    with Store(load_config().db_path) as store:
        ids = store.test_call_ids()
    res = _delete_calls(ids)
    deps.audit_event("voip_calls_delete_tests", target=f"{len(res['deleted'])} test call(s)", risk="high")
    return {"ok": True, **res}


@router.post("/voip/calls/{call_id}/training")
async def voip_call_to_training(call_id: int):
    """Use this call to train the agent: its transcript becomes training material (searched
    during calls, and read when the playbook is built from calls)."""
    from datetime import datetime

    from xplogent.voip import training

    with Store(load_config().db_path) as store:
        call = store.get_call(call_id)
        if call is None:
            return JSONResponse({"ok": False, "error": "no such call"}, status_code=404)
        turns = call.get("turns") or []
        if not turns:
            return JSONResponse({"ok": False, "error": "this call has no transcript"}, status_code=400)
        when = datetime.fromtimestamp(float(call.get("started_at") or 0)).strftime("%Y-%m-%d %H:%M")
        if there := next((i for i in store.list_training_items()
                          if i["kind"] == "call" and i["filename"].startswith(f"Call {call_id} ")), None):
            return {"ok": True, "item_id": there["id"], "already": True}        # clicked twice
        lines = [f"Call {call_id} ({call.get('direction', '')}, {when}), outcome: {call.get('outcome') or '-'}", ""]
        lines += [f"{'Agent' if t.get('speaker') == 'agent' else 'Caller'}: {t.get('text', '')}" for t in turns]
        folder = training.training_dir()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"call-{call_id}-{int(time.time())}.txt"
        # Every later call can quote what is learnt here: not who this person was.
        path.write_text(training.without_personal_details("\n".join(lines), call), encoding="utf-8")
        item_id = store.add_training_item("call", f"Call {call_id} · {when}", str(path), path.stat().st_size)
    _kick_training()
    deps.audit_event("voip_call_to_training", target=str(call_id))
    return {"ok": True, "item_id": item_id}


@router.get("/voip/calls/{call_id}/debug")
async def voip_call_debug(call_id: int):
    """The Call Debug view: timeline, stage timings, SIP ladder / Telnyx events, RTP."""
    from xplogent.voip import debug
    from xplogent.voip.service import get_service

    live = get_service().active.get(call_id)
    with Store(load_config().db_path) as store:
        call = store.get_call(call_id)
        if call is None:
            return JSONResponse({"error": "no such call"}, status_code=404)
        data = debug.collect(live.session) if live is not None else store.get_call_debug(call_id)
    call.pop("turns", None)
    call.pop("recording", None)
    return {"ok": True, "live": live is not None, "call": call, "debug": data or {},
            "kept": data is not None}


@router.get("/voip/calls/{call_id}/debug/bundle")
async def voip_call_debug_bundle(call_id: int):
    """One redacted JSON file for a bug report (no audio, no secrets)."""
    import json

    from fastapi.responses import Response

    from xplogent.voip import debug
    from xplogent.voip.service import get_service

    cfg = load_config()
    with Store(cfg.db_path) as store:
        doc = debug.bundle(cfg, store, call_id, live=get_service().active.get(call_id))
    if doc is None:
        return JSONResponse({"error": "no such call"}, status_code=404)
    deps.audit_event("voip_debug_bundle", target=str(call_id), risk="medium")
    return Response(json.dumps(doc, indent=2), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="call-{call_id}-debug.json"'})


@router.get("/voip/contacts")
def voip_contacts(q: str = "", limit: int = 500) -> dict:
    limit = max(1, min(int(limit), 5000))
    with Store(load_config().db_path) as store:
        out = store.list_contacts(limit, q)
        total = store.count_contacts()
    return {"contacts": out, "total": total}


@router.post("/voip/contacts/import")
async def voip_import(body: dict) -> dict:
    from xplogent.voip.contacts import import_csv

    def run() -> dict:            # big files: keep the event loop (and live calls) responsive
        with Store(load_config().db_path) as store:
            return import_csv(store, str(body.get("csv", "")), source=str(body.get("source", "csv")))

    res = await asyncio.to_thread(run)
    deps.audit_event("contacts_import", target=f"{res.get('imported', 0)} contacts", risk="medium")
    return res


@router.delete("/voip/contacts/{contact_id}")
async def voip_delete_contact(contact_id: int) -> dict:
    with Store(load_config().db_path) as store:
        store.delete_contact(contact_id)
    return {"ok": True}


@router.post("/voip/dnc")
async def voip_add_dnc(body: dict) -> dict:
    with Store(load_config().db_path) as store:
        store.add_dnc(str(body.get("phone", "")), str(body.get("reason", "manual")))
    return {"ok": True}


# ── Training material (recordings, scripts, Q&A) + playbook ─────────────────
def _kick_training() -> None:
    from xplogent.voip import training

    training.worker.process = lambda item_id, cfg=None: training.process_item(
        item_id, cfg=cfg, make_provider=deps.build_provider)
    training.worker.kick()


@router.get("/voip/training")
async def voip_training() -> dict:
    from xplogent.voip import training

    with Store(load_config().db_path) as store:
        items = store.list_training_items()
    if any(i["status"] in ("queued", "processing") for i in items):
        _kick_training()            # resumes work cut off by a restart
    return {"items": items, "busy": bool(training.worker.task and not training.worker.task.done())}


_upload_slots = asyncio.Semaphore(2)     # training.UPLOAD_SLOTS: big uploads at once


def _upload_error(status: int, error: str) -> JSONResponse:
    return JSONResponse({"ok": False, "error": error, "added": [], "rejected": [{"file": "upload", "error": error}]},
                        status_code=status)


@router.post("/voip/training/upload")
async def voip_training_upload(request: Request) -> JSONResponse:
    """Training files (deep audit P2: bounded). The size, storage quota and free disk are
    checked from the headers before the body is parsed; the copy is capped per file and in
    total; at most two uploads are processed at once; partial files are always removed."""
    import secrets

    from xplogent.core.rag import is_sensitive
    from xplogent.voip import training

    limits = training.upload_limits()
    status, why = training.upload_refusal(request.headers.get("content-length"), limits)
    if status:
        return _upload_error(status, why)
    if _upload_slots.locked():
        return _upload_error(429, "two uploads are already being processed: try again when they finish")
    async with _upload_slots:
        form = await request.form(max_files=50)
        added, rejected = [], []
        total = 0
        try:
            layout = str(form.get("layout") or "agent-left")
            if layout not in training.LAYOUTS:
                layout = "agent-left"
            with Store(load_config().db_path) as store:
                for upload in form.getlist("files"):
                    if isinstance(upload, str):
                        continue
                    name = training.safe_name(upload.filename or "upload")
                    kind = training.classify(name)
                    if not kind or is_sensitive(Path(name)):
                        rejected.append({"file": name, "error": "unsupported file type"})
                        continue
                    dest = training.training_dir() / f"{secrets.token_hex(4)}_{name}"
                    size, error = 0, ""
                    try:
                        with dest.open("wb") as fh:
                            while chunk := await upload.read(1024 * 1024):
                                size += len(chunk)
                                if size > limits["file"]:
                                    error = f"larger than {training._mb(limits['file'])}"
                                    break
                                if total + size > limits["request"]:
                                    error = f"the upload passed {training._mb(limits['request'])} in total"
                                    break
                                fh.write(chunk)
                    except OSError as exc:
                        error = f"could not be saved ({exc.strerror or exc})"
                    except BaseException:             # the client went away mid-file
                        dest.unlink(missing_ok=True)
                        raise
                    finally:
                        await upload.close()
                    if error or size == 0:
                        dest.unlink(missing_ok=True)
                        rejected.append({"file": name, "error": error or "empty file"})
                        continue
                    total += size
                    item_id = store.add_training_item(kind, name, str(dest), size,
                                                      {"layout": layout} if kind == "recording" else {})
                    added.append({"id": item_id, "file": name, "kind": kind})
        finally:
            await form.close()
    if added:
        deps.audit_event("voip_training_upload", target=", ".join(a["file"] for a in added)[:300],
                         risk="low")
        _kick_training()
    return JSONResponse({"ok": bool(added), "added": added, "rejected": rejected},
                        status_code=200 if added or not rejected else 400)


@router.get("/voip/training/{item_id}")
async def voip_training_item(item_id: int) -> dict:
    with Store(load_config().db_path) as store:
        return {"item": store.get_training_item(item_id)}


@router.post("/voip/training/{item_id}/retry")
async def voip_training_retry(item_id: int, body: dict | None = None) -> dict:
    from xplogent.voip import training

    with Store(load_config().db_path) as store:
        item = store.get_training_item(item_id)
        if not item:
            return {"ok": False, "error": "no such item"}
        if item.get("doc_id"):                 # re-processing replaces the old knowledge
            store.delete_document(int(item["doc_id"]))
        opts = dict(item["options"] or {})
        if (body or {}).get("layout") in training.LAYOUTS:
            opts["layout"] = body["layout"]
        store.update_training_item(item_id, status="queued", progress=0, error="", doc_id=None,
                                   chunks=0, transcript="", options=opts)
    _kick_training()
    return {"ok": True}


@router.delete("/voip/training/{item_id}")
async def voip_training_delete(item_id: int) -> dict:
    from xplogent.voip import training

    with Store(load_config().db_path) as store:
        item = store.get_training_item(item_id)
        if item and item["status"] == "processing":
            return {"ok": False, "error": "still processing; delete it when it's done"}
        ok = training.delete_item(store, item_id)
    return {"ok": ok}


@router.get("/voip/playbook")
async def voip_playbook() -> dict:
    from xplogent.voip import training
    from xplogent.voip.service import load_playbook

    return {"content": load_playbook(), "job": training.playbook_job.snapshot()}


@router.put("/voip/playbook")
async def voip_playbook_save(body: dict) -> dict:
    from xplogent.voip import training

    text = str(body.get("content") or "")
    if len(text) > 60_000:
        return {"ok": False, "error": "the playbook is too long (max 60,000 characters)"}
    training.save_playbook(text)
    deps.audit_event("voip_playbook_saved", target=f"{len(text)} chars", risk="low")
    return {"ok": True}


@router.get("/voip/agent")
async def voip_agent() -> dict:
    """Call-agent settings at a glance: template, CRM delivery, knowledge gaps."""
    from xplogent.voip import crm
    from xplogent.voip.service import top_knowledge_gaps
    from xplogent.voip.templates import TEMPLATES

    cfg = load_config()
    c = crm.crm_config(cfg)
    return {
        "templates": [{"name": t["name"], "direction": t["direction"],
                       "fields": [f["name"] for f in t["fields"]]} for t in TEMPLATES.values()],
        "template": str((cfg.voip or {}).get("template") or ""),
        "crm": {"enabled": bool(c.get("enabled")), "base_url": str(c.get("base_url") or ""),
                "token_env": crm.token_env(cfg), "token_set": bool(os.environ.get(crm.token_env(cfg))),
                "deliveries": crm.recent_deliveries(20),
                # How the CRM reaches us (its XPLOGENT_BASE_URL), and a CRM address that can't work here.
                "callback": crm.callback_address(cfg.voip or {}),
                "address_problem": " ".join(crm.loopback_problem(str(c.get("base_url") or "")) or ())},
        "knowledge_gaps": top_knowledge_gaps(20),
    }


@router.post("/voip/calls/{call_id}/crm/resend")
async def voip_call_crm_resend(call_id: int) -> dict:
    """Send a call's summary to the CRM again: the exact payload of the first attempt
    (the receiver dedupes on call_id, so a resend never duplicates the CRM note)."""
    from xplogent.voip import crm

    cfg = load_config()
    if not crm.crm_enabled(cfg):
        return {"ok": False, "error": "switch CRM delivery on and set the CRM address first"}
    with Store(cfg.db_path) as store:
        call = store.get_call(call_id) or {}
        payload = store.get_crm_payload(call_id)
    if call.get("demo"):
        return {"ok": False, "error": "demo calls are never sent to the CRM"}
    if (call.get("brief") or {}).get("no_crm"):
        return {"ok": False, "error": "calls from an uploaded list are never sent to the CRM"}
    if payload is None:
        return {"ok": False, "error": "this call has no stored CRM summary to resend"}
    with Store(cfg.db_path) as store:         # a manual resend restarts the outbox's retries
        store.crm_queue(call_id, payload, time.time() + crm.OUTBOX_LEASE_S)
    out = await crm.send_queued(cfg, call_id, payload, attempts=1)
    deps.audit_event("voip_crm_resend", target=f"{call_id}: {out['status']}", risk="low")
    return {"ok": out["status"] == "sent", "status": out["status"], "detail": out["detail"]}


@router.post("/voip/crm/test")
async def voip_crm_test() -> dict:
    """Send one signed sample summary to the CRM now (marked test, call_id 0)."""
    from xplogent.voip import crm

    cfg = load_config()
    if not crm.crm_enabled(cfg):
        return {"ok": False, "error": "switch CRM delivery on and set the CRM address first"}
    out = await crm.deliver(cfg, {"event": "call.test", "call_id": 0, "test": True,
                                  "summary": "Xplogent test delivery", "transcript": []},
                            attempts=1)
    # API v2 (vacancies, queues, dial locks): one harmless read tells us whether the CRM
    # has the new endpoints and accepts our token, signature and clock.
    v2 = await crm.sales_open(cfg, limit=1)
    v2_out = {"ok": v2["ok"], "status": v2["status"], "ms": v2["ms"], "error": v2["error"],
              "api_version": v2["data"].get("api_version"), "open_vacancies_seen": len(v2["sales"]),
              **crm.explain_failure(v2, base_url=str(crm.crm_config(cfg).get("base_url") or ""))}
    deps.audit_event("voip_crm_test", target=f"{out['status']}; v2 {'ok' if v2['ok'] else v2['error']}",
                     risk="low")
    return {"ok": out["status"] == "sent", "status": out["status"], "detail": out["detail"], "v2": v2_out}


@router.post("/voip/crm/sales")
async def voip_crm_sales(body: dict | None = None) -> dict:
    """Open vacancies from the CRM (campaign picker)."""
    from xplogent.voip import crm

    body = body or {}
    res = await crm.sales_open(load_config(), str(body.get("search") or ""), int(body.get("limit") or 50))
    return {"ok": res["ok"], "sales": res["sales"], "error": res["error"], "message": res["message"],
            **({} if res["ok"] else crm.explain_failure(res))}


@router.post("/voip/crm/queue")
async def voip_crm_queue(body: dict) -> dict:
    """Preview who the CRM would have the agent call for a vacancy (and who it skips, why)."""
    from xplogent.voip import crm

    try:
        sale_id = int(body.get("sale_id"))
    except (TypeError, ValueError):
        return {"ok": False, "error": "sale_id is required"}
    res = await crm.campaign_queue(load_config(), sale_id, radius_km=float(body.get("radius_km") or 15),
                                   limit=int(body.get("limit") or 50))
    # A 409 is the CRM saying why this vacancy can't be called: its own message says it best.
    return {"ok": res["ok"], "sale": res["sale"], "candidates": res["candidates"], "skipped": res["skipped"],
            "error": res["error"], "message": res["message"],
            **({} if res["ok"] or res["status"] == 409 else crm.explain_failure(res))}


@router.post("/voip/playbook/build")
async def voip_playbook_build() -> dict:
    from xplogent.voip import training

    job = training.playbook_job
    if job.task is not None and not job.task.done():
        return {"ok": True, "job": job.snapshot()}
    cfg = load_config()
    spec = (cfg.voip or {}).get("model") or cfg.model

    async def run() -> None:
        provider = deps.build_provider(spec)
        try:
            job.draft = await training.build_playbook(cfg, provider, job=job)
            job.status = "done"
        except Exception as exc:  # noqa: BLE001 - shown in the UI
            job.status, job.error = "error", str(exc)[:500]
        finally:
            await provider.aclose()

    job.reset()
    job.status = "running"
    job.task = asyncio.create_task(run())
    return {"ok": True, "job": job.snapshot()}


# ── Live call control, manual calls, test calls ──────────────────────────────
def _live(call_id: int):
    from xplogent.voip.service import get_service

    return get_service().active.get(call_id)


def _gone() -> JSONResponse:
    return JSONResponse({"ok": False, "error": "that call has ended"}, status_code=404)


@router.post("/voip/calls/{call_id}/hangup")
async def voip_call_hangup(call_id: int):
    live = _live(call_id)
    if live is None:
        return _gone()
    await live.hangup()
    deps.audit_event("voip_call_hangup", target=str(call_id), risk="low")
    return {"ok": True}


@router.post("/voip/calls/{call_id}/transfer")
async def voip_call_transfer(call_id: int, body: dict | None = None):
    from xplogent.voip.control import resolve_transfer_number

    live = _live(call_id)
    if live is None:
        return _gone()
    number = resolve_transfer_number(load_config().voip or {}, str((body or {}).get("to") or ""),
                                     transport=live.transport)
    if not number:
        return {"ok": False, "error": "no valid transfer number (set the hand-off number or enter one)"}
    try:
        await live.transfer(number)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:300]}
    deps.audit_event("voip_call_transfer", target=f"{call_id} -> {number}", risk="medium")
    return {"ok": True, "to": number}


@router.post("/voip/calls/{call_id}/say")
async def voip_call_say(call_id: int, body: dict):
    live = _live(call_id)
    if live is None:
        return _gone()
    text = str(body.get("text") or "").strip()[:1000]
    if not text:
        return {"ok": False, "error": "nothing to say"}
    await live.say(text)
    deps.audit_event("voip_call_say", target=f"{call_id}: {text[:80]}", risk="low")
    return {"ok": True}


@router.post("/voip/calls/{call_id}/instruct")
async def voip_call_instruct(call_id: int, body: dict):
    live = _live(call_id)
    if live is None:
        return _gone()
    text = str(body.get("text") or "").strip()
    if not text:
        return {"ok": False, "error": "empty instruction"}
    live.instruct(text)
    return {"ok": True, "notes": list(live.brain.notes)}


@router.post("/voip/calls/{call_id}/pause-ai")
async def voip_call_pause(call_id: int, body: dict | None = None):
    live = _live(call_id)
    if live is None:
        return _gone()
    paused = bool((body or {}).get("paused", not live.brain.paused))
    live.pause(paused)
    return {"ok": True, "paused": paused}


@router.post("/voip/dial")
async def voip_dial(body: dict):
    """Manual call (or "call me" test call) to a number or a contact."""
    from xplogent.voip.service import get_service

    mode = (load_config().voip or {}).get("telephony")
    default_via = {"sip": "sip", "extension": "extension"}.get(str(mode), "telnyx")
    via = str(body.get("via") or default_via)
    if via not in ("telnyx", "sip", "extension"):
        return {"ok": False, "error": "via must be telnyx, sip or extension"}
    contact_id = body.get("contact_id")
    if contact_id not in (None, ""):
        try:
            contact_id = int(contact_id)
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "contact_id must be a number"}, status_code=400)
    number = str(body.get("number") or "")
    if contact_id and not number:
        with Store(load_config().db_path) as store:
            contact = store.get_contact(int(contact_id))
        number = (contact or {}).get("phone", "")
    brief = body.get("brief")              # a CRM call brief (campaign queue preview → "Call")
    if brief is not None and (not isinstance(brief, dict) or len(json.dumps(brief, default=str)) > 16_000):
        return JSONResponse({"ok": False, "error": "brief must be an object under 16 KB"}, status_code=400)
    if body.get("ignore_hours") and not body.get("test"):
        deps.audit_event("voip_dial_hours_override", target=f"{number} via {via}", risk="high",
                         detail="an operator placed a call outside the calling hours")
    res = await get_service().dial(
        number, contact_id=int(contact_id) if contact_id else None, test=bool(body.get("test")),
        via=via, ignore_hours=bool(body.get("ignore_hours")), brief=brief or None)
    deps.audit_event("voip_dial", target=f"{number} via {via}{' (test)' if body.get('test') else ''}",
                     risk="medium", allowed=bool(res.get("ok")), detail=str(res.get("error", ""))[:200])
    return res


_CRM_DIAL_TIMES: list[float] = []
CRM_DIAL_PER_MINUTE = 20


def _crm_audit(action: str, target: str, allowed: bool, detail: str = "") -> None:
    try:
        with Store(load_config().db_path) as store:
            store.add_audit("crm", action, target[:200], "medium", allowed, detail[:200])
    except Exception:  # noqa: BLE001 - auditing must never break a request
        pass


@router.post("/voip/crm/dial")
async def voip_crm_dial(request: Request):
    """The CRM's Agent call page asks the AI to call one candidate about one vacancy.

    Server to server: no dashboard token, but the request must be signed with the CRM
    token (the same scheme Xplogent uses towards the CRM) and is accepted once. The call
    goes through ``service.dial`` like any other, so the do-not-call lists, calling
    hours, cost caps and the CRM dial lock all apply."""
    from xplogent.voip import crm
    from xplogent.voip.service import get_service

    cfg = load_config()
    body = await request.body()
    if len(body) > 32_000:
        return JSONResponse({"ok": False, "error": "request too large"}, status_code=413)
    status, problem = crm.verify_inbound(cfg, body, request.headers)
    if status:
        _crm_audit("crm_dial_rejected", problem, False)
        return JSONResponse({"ok": False, "error": problem}, status_code=status)
    now = time.monotonic()
    _CRM_DIAL_TIMES[:] = [t for t in _CRM_DIAL_TIMES if now - t < 60]
    if len(_CRM_DIAL_TIMES) >= CRM_DIAL_PER_MINUTE:
        return JSONResponse({"ok": False, "error": f"at most {CRM_DIAL_PER_MINUTE} CRM calls a minute"},
                            status_code=429)
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        return JSONResponse({"ok": False, "error": "the body is not JSON"}, status_code=400)
    if isinstance(data, dict) and data.get("test") is True:
        # The CRM checking the way back (php artisan xplogent:check): address, firewall, token
        # and clocks are all proven by getting this far. Nothing is dialled.
        _CRM_DIAL_TIMES.append(now)
        v = cfg.voip or {}
        _crm_audit("crm_dial_test", str(data.get("requested_by") or "CRM")[:100], True)
        from xplogent.core.repo_info import build_info

        return {"ok": True, "test": True, "agent_enabled": bool(v.get("enabled")),
                "telephony": str(v.get("telephony") or "telnyx"), "revision": build_info().get("revision", "")}
    try:
        if any(isinstance(data.get(k), bool) for k in ("applicant_id", "sale_id")):
            raise TypeError("an id can't be true/false")
        applicant_id, sale_id = int(data["applicant_id"]), int(data["sale_id"])
        phone = str(data["phone"]).strip()
        if not phone or len(phone) > 40:             # checked, not cut: a cut number is a wrong one
            raise ValueError("bad phone")
    except (ValueError, TypeError, KeyError):
        return JSONResponse({"ok": False, "error": "phone, applicant_id and sale_id are required"},
                            status_code=400)
    if not isinstance(data, dict) or applicant_id <= 0 or sale_id <= 0:
        return JSONResponse({"ok": False, "error": "applicant_id and sale_id must be positive"}, status_code=400)
    requested_by = str(data.get("requested_by") or "CRM")[:100]
    brief = crm.clean_crm_brief(data.get("brief"), applicant_id, sale_id, requested_by)
    _CRM_DIAL_TIMES.append(now)
    mode = (cfg.voip or {}).get("telephony")
    via = {"sip": "sip", "extension": "extension"}.get(str(mode), "telnyx")
    res = await get_service().dial(phone, cfg, via=via, brief=brief)
    _crm_audit("crm_dial", f"applicant {applicant_id}, sale {sale_id} via {via}, asked by {requested_by}",
               bool(res.get("ok")), str(res.get("error", "")))
    out = {"ok": bool(res.get("ok")), "error": res.get("error") or None,
           "locked_by": res.get("locked_by") if res.get("locked") else None,
           "warning": res.get("warning") or None,
           "call": None}
    if res.get("ok"):
        line = res.get("call") if isinstance(res.get("call"), dict) else {}
        out["call"] = {"state": "dialling", "via": via,
                       **{k: str(line[k])[:120] for k in ("sip_call_id", "call_control_id") if line.get(k)}}
    return JSONResponse(out, status_code=409 if res.get("locked") else 200)


@router.get("/voip/test-numbers")
async def voip_test_numbers() -> dict:
    v = load_config().voip or {}
    return {"numbers": list(v.get("test_numbers") or []), "per_day": int(v.get("test_calls_per_day", 30) or 0)}


@router.post("/voip/test-numbers")
async def voip_test_numbers_save(body: dict) -> dict:
    """Add or remove one of your own test phones (audited: test calls may ring only these)."""
    from xplogent.core.config import save_user_config
    from xplogent.voip.control import clean_number

    v = load_config().voip or {}
    numbers = [str(n) for n in (v.get("test_numbers") or [])]
    if body.get("add"):
        raw = str(body["add"]).strip()
        number = clean_number(raw) or (re.sub(r"[\s()-]", "", raw) if re.fullmatch(r"[0-9*#\s()-]{2,15}", raw) else "")
        if not number:
            return {"ok": False, "error": "not a phone number or extension"}
        if number not in numbers:
            if len(numbers) >= 10:
                return {"ok": False, "error": "at most 10 test numbers"}
            numbers.append(number)
    if body.get("remove"):
        numbers = [n for n in numbers if n != str(body["remove"]).strip()]
    save_user_config({"voip": {"test_numbers": numbers}})
    deps.audit_event("voip_test_numbers", target=", ".join(numbers)[:300], risk="high")
    return {"ok": True, "numbers": numbers}


@router.websocket("/ws/voip/test")
async def ws_voip_test(websocket: WebSocket) -> None:
    from xplogent.voip.testcall import run_test_call

    if not deps.ws_authorized(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    try:
        provider = _test_provider()
    except Exception as exc:  # noqa: BLE001 - bad model spec / unknown server: say so, don't just close
        with contextlib.suppress(Exception):
            await asyncio.wait_for(websocket.receive_text(), timeout=5)
            await websocket.send_text(json.dumps({"type": "error",
                                                  "error": f"the call model can't start: {exc}"[:300]}))
        with contextlib.suppress(Exception):
            await websocket.close()
        return
    await run_test_call(websocket, provider=provider, retrieve=None)


@router.websocket("/ws/voip/ping")
async def ws_voip_ping(websocket: WebSocket) -> None:
    """Run checks' connection test: the same WebSocket path and auth as a test call,
    through any reverse proxy, without starting (or storing) a call."""
    if not deps.ws_authorized(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(websocket.receive_text(), timeout=5)
        await websocket.send_text(json.dumps({"type": "pong"}))
    with contextlib.suppress(Exception):
        await websocket.close()


def _test_provider():
    """The call model, through deps so tests can script it (None: build_session decides)."""
    cfg = load_config()
    return deps.build_provider((cfg.voip or {}).get("model") or cfg.model)


# ── SIP trunk (built-in client) ──────────────────────────────────────────────
_SIP_FIELDS = {"server": str, "port": int, "username": str, "auth_username": str, "domain": str,
               "caller_id": str, "public_ip": str, "local_port": int, "rtp_start": int, "rtp_end": int,
               "register": bool, "expires": int, "max_calls": int, "strict_source": bool,
               "ring_timeout": int}


def _extension_status() -> dict:
    from xplogent.voip.telephony.sip import current_line

    v = load_config().voip or {}
    ext = v.get("sip_extension") or {}
    trunk = current_line("extension")
    base = {"enabled": bool(ext.get("enabled")),
            "configured": bool(ext.get("server") and ext.get("username")),
            "password_set": bool(os.environ.get("SIP_EXTENSION_PASSWORD"))}
    if trunk is None:
        return {**base, "running": False, "registered": False,
                "error": "" if base["configured"] else "not set up"}
    return {**base, **trunk.status()}


def _sip_status() -> dict:
    from xplogent.voip.telephony.sip import current_trunk, wants_sip

    v = load_config().voip or {}
    trunk = current_trunk()
    base = {"telephony": v.get("telephony") or "telnyx", "configured": wants_sip(v),
            "password_set": bool(os.environ.get("SIP_PASSWORD"))}
    if trunk is None:
        out = {**base, "running": False, "registered": False,
               "error": "" if base["configured"] else "not set up"}
    else:
        out = {**base, **trunk.status()}
    out["extension"] = _extension_status()
    return out


@router.get("/voip/sip/status")
async def voip_sip_status() -> dict:
    return _sip_status()


def _sip_updates(body: dict, fields: dict) -> tuple[dict, str]:
    """Validate a SIP settings body (shared by the trunk and extension cards).
    Returns (updates, error): error is "" when the updates are usable."""
    updates: dict = {}
    for key, kind in fields.items():
        if key not in body:
            continue
        try:
            updates[key] = kind(body[key]) if kind is not bool else bool(body[key])
        except (TypeError, ValueError):
            return {}, f"{key} must be a {kind.__name__}"
        if kind is str:
            updates[key] = updates[key].strip()
    for key in ("allow_from", "queue_numbers", "test_callers"):
        if key in body:
            raw = body[key]
            updates[key] = [str(a).strip() for a in (raw if isinstance(raw, list) else str(raw).split(","))
                            if str(a).strip()]
    if any(not re.fullmatch(r"\+?[0-9*#]{1,20}", q) for q in updates.get("queue_numbers", [])):
        return {}, "queue numbers must be extension/queue numbers like 600"
    if any(not re.fullmatch(r"\+?[0-9*#]{1,20}", q) for q in updates.get("test_callers", [])):
        return {}, "test callers must be extension numbers like 201"
    host = updates.get("server", "")
    if host and not re.fullmatch(r"[A-Za-z0-9.\-]+", host):
        return {}, "server must be a host name or IP (no sip:, no port)"
    for key in ("port", "local_port", "rtp_start", "rtp_end"):
        if key in updates and not 1 <= updates[key] <= 65535:
            return {}, f"{key} must be a port number"
    if updates.get("rtp_start", 0) and updates.get("rtp_end", 0) and updates["rtp_end"] <= updates["rtp_start"]:
        return {}, "the RTP range end must be above its start"
    return updates, ""


@router.post("/voip/sip/settings")
async def voip_sip_settings(body: dict) -> dict:
    """Save the SIP account (password goes to the encrypted secrets) and restart the trunk."""
    from xplogent.core.config import save_env, save_user_config
    from xplogent.voip.telephony import sip as sip_mod

    updates, error = _sip_updates(body, _SIP_FIELDS)
    if error:
        return {"ok": False, "error": error}
    patch: dict = {"sip": updates}
    if body.get("telephony") in ("telnyx", "sip", "both", "extension"):
        patch["telephony"] = body["telephony"]
    save_user_config({"voip": patch})
    if body.get("password"):
        save_env({"SIP_PASSWORD": str(body["password"])})
    deps.audit_event("voip_sip_settings", target=f"{updates.get('username', '')}@{updates.get('server', '')}",
                     risk="medium")
    await sip_mod.apply_settings()
    return {"ok": True, "status": _sip_status()}


@router.post("/voip/sip/extension/settings")
async def voip_sip_extension_settings(body: dict) -> dict:
    """Save the PBX extension login (its own secret) and rebuild ONLY that line."""
    from xplogent.core.config import save_env, save_user_config
    from xplogent.voip.telephony import sip as sip_mod

    updates, error = _sip_updates(body, {**_SIP_FIELDS, "enabled": bool})
    if error:
        return {"ok": False, "error": error}
    save_user_config({"voip": {"sip_extension": updates}})
    if body.get("password"):
        save_env({"SIP_EXTENSION_PASSWORD": str(body["password"])})
    deps.audit_event("voip_sip_extension_settings",
                     target=f"{updates.get('username', '')}@{updates.get('server', '')}", risk="medium")
    await sip_mod.apply_settings(line="extension")
    return {"ok": True, "status": _sip_status()["extension"]}


@router.post("/voip/sip/extension/test")
async def voip_sip_extension_test() -> dict:
    """Restart the extension line and wait for the registration result."""
    from xplogent.voip.telephony import sip as sip_mod

    trunk = await sip_mod.apply_settings(line="extension")
    if trunk is None:
        return {"ok": False, "error": "switch the extension line on and enter the PBX address "
                                      "and extension number first",
                "status": _sip_status()["extension"]}
    if not trunk.started:
        return {"ok": False, "error": trunk.reg_error, "status": _sip_status()["extension"]}
    if not trunk.s.register:
        return {"ok": True, "status": _sip_status()["extension"],
                "note": "registration is off: calls are accepted from the server"}
    ok = await trunk.wait_registered(10.0)
    st = _sip_status()["extension"]
    return {"ok": ok, "status": st, "error": "" if ok else (st.get("error") or "no answer from the server")}


@router.post("/voip/sip/test")
async def voip_sip_test() -> dict:
    """Restart the trunk and wait for the registration result."""
    from xplogent.voip.telephony import sip as sip_mod

    trunk = await sip_mod.apply_settings()
    if trunk is None:
        return {"ok": False, "error": "choose SIP trunk (or both) and enter the server and username first",
                "status": _sip_status()}
    if not trunk.started:
        return {"ok": False, "error": trunk.reg_error, "status": _sip_status()}
    if not trunk.s.register:
        return {"ok": True, "status": _sip_status(), "note": "registration is off: calls are accepted from the server"}
    ok = await trunk.wait_registered(10.0)
    st = _sip_status()
    return {"ok": ok, "status": st, "error": "" if ok else (st.get("error") or "no answer from the server")}


@router.get("/voip/sip/detect-ip")
async def voip_sip_detect_ip() -> dict:
    """This server's LAN address (for a PBX on the same network) and its internet address."""
    import os
    import socket

    import httpx

    lan = os.environ.get("XPLOGENT_HOST_IP", "")
    if not lan:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("10.255.255.255", 9))
                lan = s.getsockname()[0]
        except OSError:
            lan = ""
    internet = ""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get("https://api.ipify.org")
            if r.status_code == 200 and re.fullmatch(r"[0-9.]+", r.text.strip()):
                internet = r.text.strip()
    except httpx.HTTPError:
        pass
    in_docker = bool(os.environ.get("XPLOGENT_IN_DOCKER")) and not os.environ.get("XPLOGENT_HOST_IP")
    return {"lan": lan, "internet": internet,
            "note": "inside Docker the LAN address is the container's: run `xplogent-docker sip on` "
                    "so the host address is known" if in_docker else ""}


# ── Call recordings ──────────────────────────────────────────────────────────
def _recording_path(call_id: int) -> Path | None:
    from xplogent.voip.recording import recordings_dir

    with Store(load_config().db_path) as store:
        call = store.get_call(call_id) or {}
    path = Path(call.get("recording") or "")
    # Only ever serve files from the recordings folder.
    if not call.get("recording") or not path.is_file() or recordings_dir().resolve() not in path.resolve().parents:
        return None
    return path


@router.get("/voip/calls/{call_id}/recording")
async def voip_call_recording(call_id: int):
    from fastapi.responses import FileResponse

    path = _recording_path(call_id)
    if path is None:
        return JSONResponse({"error": "no recording for this call"}, status_code=404)
    return FileResponse(path, media_type="audio/wav", filename=f"call-{call_id}.wav")


@router.delete("/voip/calls/{call_id}/recording")
async def voip_call_recording_delete(call_id: int) -> dict:
    path = _recording_path(call_id)
    if path is not None:
        path.unlink(missing_ok=True)
    with Store(load_config().db_path) as store:
        store.set_call_recording(call_id, "")
    deps.audit_event("voip_recording_deleted", target=str(call_id), risk="low")
    return {"ok": True}


@router.post("/voip/calls/{call_id}/recording/train")
async def voip_call_recording_train(call_id: int) -> dict:
    """Add a recorded call to the training material (caller left, agent right)."""
    import shutil

    from xplogent.voip import training

    path = _recording_path(call_id)
    if path is None:
        return {"ok": False, "error": "no recording for this call"}
    dest = training.training_dir() / f"call-{call_id}.wav"
    await asyncio.to_thread(shutil.copyfile, path, dest)
    with Store(load_config().db_path) as store:
        item_id = store.add_training_item("recording", f"call-{call_id}.wav", str(dest),
                                          dest.stat().st_size, {"layout": "agent-right"})
    _kick_training()
    return {"ok": True, "item_id": item_id}
