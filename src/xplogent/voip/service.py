"""VoipService — wires carrier webhooks and media sockets to CallSession + persistence.

``build_session`` is the testable core: give it config, a store, and (optionally) fake
STT/TTS/LLM and it returns a ready :class:`CallSession` and the new call row id. The
service class adds the real-world plumbing (answer the call, open the stream, run the
socket loop, wrap up the call record, honour do-not-call).
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from typing import Any

from xplogent.core.config import Config, data_dir, load_config
from xplogent.core.logging import get_logger
from xplogent.core.smalltalk import is_small_talk
from xplogent.memory.store import Store
from xplogent.voip import alerts
from xplogent.voip.audio import VAD
from xplogent.voip.brain import CallBrain
from xplogent.voip.control import (
    LiveCall,
    calling_hours_problem,
    clean_number,
    resolve_transfer_number,
)
from xplogent.voip.crm import build_payload, crm_enabled
from xplogent.voip.engine import CallSession
from xplogent.voip.fields import build_collector
from xplogent.voip.providers import build_streaming_stt, build_stt, build_tts
from xplogent.voip.templates import get_template

_log = get_logger("voip.service")


AI_DISCLOSURE = ("You're speaking with an AI assistant, and this call is "
                  "transcribed so we can help you better.")
AI_DISCLOSURE_RECORDED = ("You're speaking with an AI assistant, and this call is "
                          "recorded so we can help you better.")
RECORDING_NOTICE = "This call is recorded."


def recording_enabled(v: dict[str, Any]) -> bool:
    return bool((v.get("recording") or {}).get("enabled", True))


def effective_greeting(v: dict[str, Any]) -> str:
    """The greeting the caller actually hears.

    The AI disclosure is injected by the system, not left to editable greeting
    text: if ``disclose_ai`` is on (the default) and the configured greeting
    doesn't already say it, the disclosure sentence goes in front. An operator
    editing the greeting can therefore never silently remove the disclosure
    (vs-Retell brief C3).

    The same goes for recording: while ``voip.recording`` is on, the caller is
    told the call is *recorded* — a greeting that says "transcribed" is switched
    to "recorded", and one that says neither gets the notice in front.
    """
    import re

    greeting = str(v.get("greeting", "")).replace(
        "{company}", str(v.get("company", "our company")))
    recorded = recording_enabled(v)
    if recorded and "record" not in greeting.lower():
        greeting = re.sub(r"\btranscribed\b", "recorded", greeting)
    if v.get("disclose_ai", True) and "ai assistant" not in greeting.lower():
        disclosure = AI_DISCLOSURE_RECORDED if recorded else AI_DISCLOSURE
        greeting = f"{disclosure} {greeting}".strip()
    elif recorded and "record" not in greeting.lower():
        greeting = f"{RECORDING_NOTICE} {greeting}".strip()
    return greeting


def identity_line(v: dict[str, Any]) -> str:
    """The outbound opening: who we are (AI, recorded) and who we want, nothing else."""
    recorded = ", on a recorded line" if recording_enabled(v) else ""
    return f"Hi, this is {{company}}'s AI assistant{recorded}. Am I speaking with {{first_name}}?"


DEFAULT_OPENING = "Good {time_of_day}, may I speak with [Candidate Name] please?"
_GREETING_WORD = re.compile(r"^\s*(good\s+(?:morning|afternoon|evening)(?:\s*/\s*(?:morning|afternoon|evening))*"
                            r"|hello|hi|hiya)\b[\s,!.]*", re.I)


def time_of_day(v: dict[str, Any], now: Any = None) -> str:
    """morning / afternoon / evening, in the calling-hours time zone."""
    from datetime import datetime

    from xplogent.voip import hours

    tz, _ = hours._zone(v, None)
    hour = (now or datetime.now(tz)).astimezone(tz).hour
    return "morning" if hour < 12 else "afternoon" if hour < 18 else "evening"


def render_script(text: str, *, full_name: str = "", first_name: str = "", agent_name: str = "",
                  company: str = "our company", tod: str = "day") -> str:
    """A campaign script as the owner writes it: [Candidate Name], [Name], [Your Name] and
    "Good morning/afternoon" become this call's words. [Your Name] always says it is an AI
    assistant, so the disclosure stays true wherever the script puts it."""
    who = full_name or first_name or "the person who registered with us"
    me = f"{agent_name}, {company}'s AI assistant" if agent_name else f"{company}'s AI assistant"
    out = text or ""
    out = re.sub(r"good\s+morning\s*/\s*afternoon(?:\s*/\s*evening)?", f"Good {tod}", out, flags=re.I)
    for pattern, value in ((r"\[\s*(?:candidate'?s?|full)\s+name\s*\]", who),
                           (r"\[\s*your\s+name\s*\]", me),
                           (r"\[\s*(?:first\s+)?name\s*\]", first_name or who)):
        out = re.sub(pattern, lambda _m, v=value: v, out, flags=re.I)
    for key, value in (("time_of_day", tod), ("candidate", who), ("first_name", first_name or who),
                       ("agent_name", agent_name or me), ("company", company)):
        out = out.replace("{{" + key + "}}", value).replace("{" + key + "}", value)
    return out


def outreach_opening(v: dict[str, Any], brief: dict[str, Any], now: Any = None) -> str:
    """An uploaded-list campaign's first line, with the AI (and recording) disclosure always in
    it: "Good afternoon, this is Emma, Acme's AI assistant, on a recorded line. May I speak
    with Sarah Khan please?"."""
    cand = brief.get("candidate") or {}
    full = str(cand.get("name") or "").strip()
    first = str(cand.get("first_name") or (full.split() or [""])[0])
    company = str(v.get("company") or "our company")
    agent = str(brief.get("agent_name") or "").strip()
    text = render_script(str(brief.get("opening") or "").strip() or DEFAULT_OPENING, full_name=full,
                         first_name=first, agent_name=agent, company=company, tod=time_of_day(v, now))
    recorded = recording_enabled(v)
    if "ai assistant" not in text.lower():
        me = f"{agent}, {company}'s AI assistant" if agent else f"{company}'s AI assistant"
        clause = f"this is {me}{', on a recorded line' if recorded else ''}"
        m = _GREETING_WORD.match(text)
        if m:
            rest = text[m.end():].strip()
            greet = " ".join(m.group(1).split())
            text = f"{greet[0].upper()}{greet[1:]}, {clause}." + (f" {rest[0].upper()}{rest[1:]}" if rest else "")
        else:
            text = f"Hello, {clause}. {text}"
    elif recorded and "record" not in text.lower():
        text = f"{text} This call is recorded."
    return text


def render_template(text: str, variables: dict[str, Any]) -> str:
    """Fill ``{{name}}`` / ``{name}`` placeholders from ``variables`` (C9 dynamic
    variables). Unknown placeholders are left untouched so a typo is visible in
    testing rather than silently blanked."""
    out = text or ""
    for key, value in variables.items():
        if value is None:
            continue
        out = out.replace("{{" + key + "}}", str(value)).replace("{" + key + "}", str(value))
    return out


# A greeting written for people who ring us, and what to say instead when we ring them.
_INBOUND_WORDS = re.compile(r"\b(?:thank(?:s| you)[^.?!]{0,20}\bfor (?:calling|ringing|your call)|how (?:can|may) i help)\b", re.I)
OUTBOUND_GREETING = "Hello, this is {company}'s AI assistant{recorded}. Is now a good time to talk?"


def opening_greeting(v: dict[str, Any], info: dict[str, Any], contact: dict[str, Any] | None,
                     variables: dict[str, Any], template: dict[str, Any] | None) -> tuple[str, str]:
    """The call's first line, and the first name it checks ("" when there is no identity
    check). One place, so the warm-up synthesises exactly what the call will say."""
    greeting_v = {**v, "greeting": template["greeting"]} if template else v
    if info.get("via_queue") and str(v.get("queue_greeting") or "").strip():
        greeting_v = {**greeting_v, "greeting": v["queue_greeting"]}   # disclosure rules still apply
    greeting = render_template(effective_greeting(greeting_v), variables)
    realtime_mode = str(v.get("mode") or "cascaded") == "realtime"
    out_cfg = v.get("outbound") or {}
    first_name = variables.get("first_name") or (str((contact or {}).get("name") or "").split() or [""])[0]
    brief = info.get("brief") if isinstance(info.get("brief"), dict) else {}
    if is_outbound(info) and (brief.get("source") == "upload"
                              or (brief.get("campaign_id") and str(brief.get("opening") or "").strip())):
        # The campaign's own opening line (the disclosure is put in if it isn't there). A CRM
        # campaign without one keeps the identity line below.
        return outreach_opening(v, brief), first_name
    if is_outbound(info) and not info.get("test") and not template and not first_name \
            and _INBOUND_WORDS.search(greeting_v.get("greeting") or ""):
        # We rang them: "thanks for calling" is the greeting for people who ring us.
        line = str(out_cfg.get("greeting") or "").strip() or OUTBOUND_GREETING.replace(
            "{recorded}", ", on a recorded line" if recording_enabled(v) else "")
        return render_template(effective_greeting({**v, "greeting": line}), variables), ""
    if is_outbound(info) and out_cfg.get("identity_check", True) and first_name and not realtime_mode:
        # Privacy: who are we speaking to, before any word about a job or an application.
        line = str(out_cfg.get("identity_line") or "").strip() or identity_line(v)
        return render_template(effective_greeting({**v, "greeting": line}),
                               {**variables, "first_name": first_name}), first_name
    return greeting, ""


def call_template(v: dict[str, Any], info: dict[str, Any]) -> dict[str, Any] | None:
    """The call template for this direction (an outbound script never greets an inbound caller)."""
    template = get_template(v.get("template"))
    if template and template["direction"] != ("outbound" if is_outbound(info) else "inbound"):
        return None
    return template


def voicemail_message(vm: dict[str, Any], variables: dict[str, Any]) -> str:
    """The message left on an answering machine, filled from the call; "" (hang up silently)
    when it is blank or a placeholder has no value (e.g. no callback number set yet): a
    message with a hole in it is never left."""
    values = {**variables, "callback_number": str(vm.get("callback_number") or "").strip()}
    # Only real values: an empty one must leave its placeholder, so the check below sees the hole.
    text = render_template(str(vm.get("message") or "").strip(),
                           {k: val for k, val in values.items() if val not in (None, "")})
    if not text or re.search(r"\{\{?\s*\w+\s*\}?\}", text):
        return ""
    return text


def call_variables(v: dict[str, Any], info: dict[str, Any],
                   contact: dict[str, Any] | None, customer: str) -> dict[str, Any]:
    """The variables available to greeting/persona/playbook templates on a call."""
    variables: dict[str, Any] = {
        "company": v.get("company", "our company"),
        "caller_name": (contact or {}).get("name", ""),
        "caller_phone": customer,
        "direction": "outbound" if is_outbound(info) else "inbound",
        "line": str(info.get("line", "")),
        "original_called_number": str(info.get("original_called_number") or ""),
        "queue_wait_s": info.get("queue_wait_s") or "",
    }
    brief = info.get("brief") if isinstance(info.get("brief"), dict) else {}
    sale, cand = brief.get("sale") or {}, brief.get("candidate") or {}
    if cand.get("first_name") or cand.get("name"):
        variables["candidate_name"] = cand.get("first_name") or str(cand["name"]).split()[0]
        variables["first_name"] = variables["candidate_name"]
    if sale.get("job_title"):
        variables["role"] = sale["job_title"]
    if sale.get("site_name") or sale.get("postcode_district"):
        variables["location"] = sale.get("site_name") or sale["postcode_district"]
    for key in ("salary", "timing", "position_type"):
        if sale.get(key):
            variables[key] = sale[key]
    for key, value in ((contact or {}).get("fields") or {}).items():
        variables.setdefault(str(key), value)
    return variables


_LOCK_KEYS = ("lock_token", "lock_phone", "manual_lock")


async def release_manual_lock(cfg: Config, brief: dict[str, Any]) -> None:
    """Free the CRM dial lock a manual call took (only its own token can)."""
    from xplogent.voip import crm

    try:
        await crm.dial_unlock(cfg, str(brief.get("lock_phone") or ""), str(brief.get("lock_token") or ""))
    except Exception:  # noqa: BLE001 - the lock expires by itself
        _log.warning("could not release the CRM dial lock for %s", brief.get("lock_phone"))


def _release_soon(cfg: Config, brief: dict[str, Any]) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return                       # no loop: the lock's TTL frees it
    task = loop.create_task(release_manual_lock(cfg, brief))
    _BG.add(task)
    task.add_done_callback(_BG.discard)


_BG: set[asyncio.Task] = set()


def brief_from_lookup(crm_contact: dict[str, Any]) -> dict[str, Any]:
    """A CRM-known caller with no campaign brief (inbound, manual dial): enough for the
    summary to name the applicant and for the agent to know their history."""
    if not crm_contact.get("applicant_id"):
        return {}
    return {"applicant_id": crm_contact["applicant_id"],
            "candidate": {k: crm_contact.get(k) for k in ("first_name", "postcode_district",
                                                         "job_title", "flags", "cv_excerpt")
                          if crm_contact.get(k)},
            "history": crm_contact.get("history") or [],
            "applications": crm_contact.get("applications") or [],
            "interviews": crm_contact.get("interviews") or [],
            "crm_calls": crm_contact.get("calls") or [],
            "callback_note": crm_contact.get("callback_note") or ""}


SPEECH_TO_SPEECH = ("realtime", "voice_agent")


def speech_to_speech(v: dict[str, Any]) -> bool:
    """A mode where one engine hears and speaks (no separate speech-to-text / voice)."""
    return str(v.get("mode") or "cascaded") in SPEECH_TO_SPEECH


def _session_class(v: dict[str, Any], session_kw: dict[str, Any]) -> tuple[type, dict[str, Any]]:
    """The normal engine, the OpenAI realtime one (``voip.mode: realtime``) or the Deepgram
    Voice Agent (``voip.mode: voice_agent``).

    Tests may pass ``rt_url`` / ``rt_api_key`` / ``va_url`` / ``va_api_key`` in ``session_kw``
    to point them at a fake server."""
    overrides = {k: session_kw.pop(k) for k in ("rt_url", "rt_api_key", "va_url", "va_api_key")
                 if k in session_kw}
    mode = str(v.get("mode") or "cascaded")
    if mode == "voice_agent":
        from xplogent.voip.voice_agent import DEFAULT_URL, DeepgramAgentSession

        va = v.get("voice_agent") or {}
        return DeepgramAgentSession, {
            "va_url": overrides.get("va_url", str(va.get("url") or DEFAULT_URL)),
            "va_api_key": overrides.get("va_api_key", os.environ.get("DEEPGRAM_API_KEY", "")),
            "va_settings": dict(va)}
    if mode != "realtime":
        return CallSession, {}
    from urllib.parse import urlencode

    from xplogent.voip.realtime import RealtimeSession

    rt = v.get("realtime") or {}
    model = str(rt.get("model") or "gpt-realtime")
    url = str(rt.get("url") or "wss://api.openai.com/v1/realtime")
    url += ("&" if "?" in url else "?") + urlencode({"model": model})
    return RealtimeSession, {"rt_url": overrides.get("rt_url", url), "rt_model": model,
                             "rt_api_key": overrides.get("rt_api_key", os.environ.get("OPENAI_API_KEY", "")),
                             "rt_voice": str(rt.get("voice") or "marin"),
                             "rt_transcription_model": str(rt.get("transcription_model") or "gpt-4o-transcribe")}


def merge_crm_contact(contact: dict[str, Any] | None, crm: dict[str, Any], phone: str) -> dict[str, Any]:
    """The CRM's view of the caller on top of the local record (which stays the
    offline fallback and is not changed)."""
    out = dict(contact or {"name": "", "phone": phone, "fields": {}})
    fields = dict(out.get("fields") or {})
    if crm.get("name") and not out.get("name"):
        out["name"] = crm["name"]
    if crm.get("company"):
        fields.setdefault("company", crm["company"])
    if crm.get("last_outcome"):
        fields["last_crm_outcome"] = crm["last_outcome"]
    out["fields"] = fields
    if crm.get("notes"):
        out["crm_notes"] = crm["notes"]
    if crm.get("do_not_call"):
        out["do_not_call"] = True
    out.setdefault("source", "crm")
    return out


def load_playbook() -> str:
    """The distilled playbook (written by the training pipeline), if any."""
    path = data_dir() / "voip" / "playbook.md"
    try:
        return path.read_text(encoding="utf-8") if path.exists() else ""
    except OSError:
        return ""


def call_context_query(v: dict[str, Any], brief: dict[str, Any] | None, contact: dict[str, Any] | None) -> str:
    """What this call is about, as a knowledge search: the vacancy (CRM brief), the caller's
    company, ours. The Voice Agent and realtime modes load its results when the call starts."""
    sale = (brief or {}).get("sale") or {}
    parts = [str(sale.get(k) or "") for k in ("job_title", "position_type", "client_name", "site_name")]
    parts.append(str(((contact or {}).get("fields") or {}).get("company") or ""))
    parts.append(str(v.get("company") or ""))
    seen: list[str] = []
    for p in (x.strip() for x in parts):
        if p and p.lower() not in (s.lower() for s in seen):
            seen.append(p)
    return " ".join(seen)[:300]


_NAME_FIELD = re.compile(r"\b(?:caller_name|candidate_name|full_name|name)=([^;|]{2,80})")


def name_from_calls(calls: list[dict[str, Any]]) -> str:
    """The name a caller gave on an earlier call (the summary's "Fields: caller_name=…")."""
    for c in calls:
        m = _NAME_FIELD.search(str(c.get("summary") or ""))
        if m and m.group(1).strip():
            return m.group(1).strip()
    return ""


def is_outbound(info: dict[str, str]) -> bool:
    return str(info.get("direction", "")).lower() in ("outgoing", "outbound")


def customer_number(info: dict[str, str]) -> str:
    """The customer's number: who called us (inbound) or who we called (outbound).

    Using ``from`` for both put *our own* number on outbound calls, so the contact
    lookup, DNC request and status updates all hit the wrong record.
    """
    return info.get("to", "") if is_outbound(info) else info.get("from", "")


def _recorder(v: dict[str, Any], call_id: int):
    """A recorder for this call, unless ``voip.recording.enabled`` is false."""
    rec = v.get("recording") or {}
    if not rec.get("enabled", True):
        return None
    from xplogent.voip.recording import CallRecorder, recordings_dir

    return CallRecorder(recordings_dir() / f"{call_id}.wav",
                        max_seconds=float(v.get("max_call_seconds", 900)) + 60)


def _speech_stt(v: dict[str, Any]):
    """The call's speech-to-text: retried once, then the fallback (``voip.stt_fallback``,
    or the built-in Whisper when the main one is a remote service)."""
    from xplogent.voip.providers import ResilientSTT, default_stt_fallback

    main_cfg = v.get("stt", {}) or {}
    fb_cfg = v.get("stt_fallback") or default_stt_fallback(main_cfg)
    return ResilientSTT(build_stt(main_cfg), build_stt(fb_cfg) if fb_cfg else None)


def _speech_tts(v: dict[str, Any]):
    """The call's text-to-speech: retried once, then ``voip.tts_fallback`` if set."""
    from xplogent.voip.providers import ResilientTTS

    fb_cfg = v.get("tts_fallback") or None
    return ResilientTTS(build_tts(v.get("tts", {}) or {}), build_tts(fb_cfg) if fb_cfg else None)


def build_session(cfg: Config, store: Store, info: dict[str, Any], *, send_audio, clear_audio=None,
                  hangup=None, transfer=None, stt=None, tts=None, provider=None,
                  retrieve=None, send_dtmf=None, **session_kw: Any) -> tuple[CallSession, int, CallBrain]:
    """Create a CallSession + its call row. Injected parts make this unit-testable.

    ``info`` may carry ``contact_id`` (a manual call to a chosen contact), ``test``
    (a test call: not counted, never changes the contact) and ``transport``.
    """
    v = cfg.voip or {}
    customer = customer_number(info)
    contact = store.get_contact(int(info["contact_id"])) if info.get("contact_id") else None
    if contact is None and customer:
        contact = store.find_contact_by_phone(customer)
    lookup = info.get("crm_lookup") or {}
    if lookup.get("found") and lookup.get("contact"):
        contact = merge_crm_contact(contact, lookup["contact"], customer)
    if contact is not None and store.is_dnc(contact.get("phone") or customer):
        contact = {**contact, "do_not_call": True}
    brief = dict(info.get("brief") or {}) if isinstance(info.get("brief"), dict) else {}
    if lookup.get("found") and lookup.get("contact"):
        card = brief_from_lookup(lookup["contact"])
        if not brief:
            brief = card
        elif card and (not brief.get("applicant_id") or brief.get("applicant_id") == card.get("applicant_id")):
            # A campaign (or other prepared) brief has the vacancy and the candidate, but not the
            # CRM's history, applications, interviews and recruiters' calls: add those, keep the rest.
            for key in ("history", "applications", "interviews", "crm_calls", "callback_note"):
                if card.get(key) and not brief.get(key):
                    brief[key] = card[key]
    info = {**info, "brief": brief} if brief else info
    direction = str(info.get("direction_label") or ("outbound" if is_outbound(info) else "inbound"))
    call_id = store.start_call(direction, info.get("from", ""), info.get("to", ""),
                               provider_call_id=info.get("call_control_id", ""),
                               contact_id=contact.get("id") if contact else None,
                               test=bool(info.get("test")), transport=str(info.get("transport", "")),
                               line=str(info.get("line", "")),
                               original_called_number=str(info.get("original_called_number") or ""),
                               via_queue=bool(info.get("via_queue")),
                               diversion_reason=str(info.get("diversion_reason") or ""),
                               queue_wait_s=info.get("queue_wait_s"))
    if brief:
        store.set_call_brief(call_id, brief)
        if brief.get("campaign_item_id") and not info.get("test"):
            get_service().dialler.call_started(cfg, brief, call_id)

    if provider is None:
        from xplogent.providers.registry import build_provider
        provider = build_provider(v.get("model") or cfg.model)
    if retrieve is None:
        retrieve = _make_retriever(cfg, store, int(v.get("knowledge_top_k", 3)))

    persona = f"You work for {v.get('company', 'our company')}."
    if str(info.get("line", "")) == "extension":
        # The extension line is the office PBX: a colleague's extension, an
        # internal test call, or a caller the FreePBX queue overflowed to the AI.
        persona += (" This call is on the internal PBX extension line, not a direct "
                    "external line: the caller is a colleague, an internal test, or "
                    "someone transferred or overflowed from the office phone system.")
    if info.get("via_queue"):
        waited = info.get("queue_wait_s")
        persona += (" The caller waited in the office phone queue"
                    + (f" for about {int(waited)} seconds" if waited else "")
                    + " before reaching you (nobody was free): briefly thank them for "
                      "waiting, once, then help them.")
    if info.get("original_called_number"):
        persona += f" They dialled {info['original_called_number']}."
    silence_cfg = v.get("silence") or {}
    session_kw.setdefault("idle_prompt_s", float(silence_cfg.get("prompt_after_s", 12.0)))
    session_kw.setdefault("thinking_after_s", float((v.get("thinking") or {}).get("say_after_s", 4) or 0))
    session_kw.setdefault("barge_in_stop_s",
                          float((v.get("barge_in") or {}).get("stop_after_s", 1.2) or 0))
    session_kw.setdefault("idle_hangup_s", float(silence_cfg.get("hangup_after_s", 30.0)))
    session_kw.setdefault("idle_max_prompts", int(silence_cfg.get("max_prompts", 2)))
    dtmf_cfg = v.get("dtmf") or {}
    dtmf_on = bool(dtmf_cfg.get("enabled", True))
    if dtmf_on:
        session_kw.setdefault("dtmf_keys", dtmf_cfg.get("keys") or {})
    # A call from an uploaded list (standalone campaign): the campaign's own script and transfer
    # number, short to-the-point rules, no required fields, nothing from or to the CRM.
    outreach = is_outbound(info) and brief.get("source") == "upload"
    transfer_target = str(brief.get("transfer_to") or "") if outreach else ""
    # A browser test only simulates the hand-over: an extension or queue number counts, as on SIP.
    xfer_transport = "sip" if str(info.get("transport", "")) == "browser" else str(info.get("transport", ""))
    can_transfer = transfer is not None and bool(
        resolve_transfer_number(v, transfer_target, transport=xfer_transport))
    variables = call_variables(v, info, contact, customer)
    template = None if outreach else get_template(v.get("template"))
    if template and template["direction"] != ("outbound" if is_outbound(info) else "inbound"):
        # An outbound screener's script must never greet an inbound caller
        # ("is that {{candidate_name}}?"), nor the other way round.
        template = None
    trained = load_playbook()
    # A template's script leads; what the training calls taught is added to it, never dropped.
    if outreach:
        cand = brief.get("candidate") or {}
        playbook_text = render_script(
            str(brief.get("campaign_script") or ""), full_name=str(cand.get("name") or ""),
            first_name=str(cand.get("first_name") or ""), agent_name=str(brief.get("agent_name") or ""),
            company=str(v.get("company") or "our company"), tod=time_of_day(v))
        training_text = trained
    else:
        playbook_text, training_text = (template["playbook"], trained) if template else (trained, "")
    field_configs = list(template["fields"]) if template else []
    if outreach:
        # Only an optional name (when someone else answers): required fields would hold a short
        # outreach call open.
        field_configs = [{"name": "caller_name", "required": False,
                          "label": "only if someone other than the candidate answered: their name"}]
    else:
        field_configs += list(v.get("fields") or [])
    brain = CallBrain(provider, persona=render_template(persona, variables),
                      playbook=render_template(playbook_text, variables),
                      training=render_template(training_text, variables) if training_text else "",
                      fields=build_collector(field_configs),
                      contact=contact, retrieve=retrieve, store=store, can_transfer=can_transfer,
                      can_send_dtmf=send_dtmf is not None and dtmf_on, brief=brief)
    from xplogent.voip import callbacks as cb

    brain.outreach = outreach
    brain.max_sentences = int(brief.get("max_sentences") or 0) if outreach else 0
    from xplogent.voip.qa import qa_section
    brain.qa_text = render_template(qa_section(v.get("common_qa"), brief.get("faq")), variables)
    brain.context_query = call_context_query(v, brief, contact)
    start_name = str((contact or {}).get("name") or ((brief.get("candidate") or {}).get("name")) or "")
    if start_name:
        store.set_call_cdr(call_id, caller_name=start_name)
    brain.inbound = not is_outbound(info)
    brain.caller_phone = customer
    if customer and not info.get("test"):
        # Our own earlier calls with this number: a caller the CRM doesn't know is still not new
        # to us. A test call never sees real callers' history.
        brain.previous_calls = [c for c in store.recent_calls_for_number(customer) if c["id"] != call_id]
        if not (contact or {}).get("name"):
            brain.known_name = name_from_calls(brain.previous_calls)
    brain.now_line = lambda: cb.now_line(v, contact)
    brain.callback_check = lambda at, who: cb.check(v, contact, at, who)
    guard_cfg = v.get("guard") or {}
    if guard_cfg.get("enabled", True):
        from xplogent.voip.guard import KINDS

        kinds = tuple(k for k in (guard_cfg.get("check") or KINDS) if k in KINDS)
        if kinds:
            brain.enable_guard(kinds)
    greeting, identity = opening_greeting(v, info, contact, variables, template)
    if identity:
        brain.identity_check = identity
    if is_outbound(info) and tts is None and "prepared_audio" not in session_kw:
        from xplogent.voip import warmup

        # Synthesised while the phone rang (warmup.start in dial): the first words play at once.
        session_kw["prepared_audio"] = warmup.take(v, greeting)
    outbound = is_outbound(info)
    realtime_mode = speech_to_speech(v)          # the speech engine itself listens and answers
    out_cfg = v.get("outbound") or {}
    if outbound and not realtime_mode:
        session_kw.setdefault("listen_first", bool(out_cfg.get("listen_first", True)))
        session_kw.setdefault("hello_wait_s", float(out_cfg.get("hello_wait_s", 2.5)))
        vm = v.get("voicemail") or {}
        if vm.get("detect", True) and "amd" not in session_kw:
            from xplogent.voip.amd import MachineDetector

            session_kw["amd"] = MachineDetector(window_s=float(vm.get("window_s", 6)),
                                                long_speech_s=float(vm.get("long_speech_s", 4)),
                                                beep=bool(vm.get("beep", True)))
            if "voicemail_message" not in session_kw:
                session_kw["voicemail_message"] = voicemail_message(vm, variables)
    # Limits: the campaign's, else the template's, else the general maximum call length.
    max_call_s = float(brief.get("max_call_seconds") or (template or {}).get("max_call_seconds")
                       or v.get("max_call_seconds", 900))
    costs = v.get("costs") or {}
    session_kw.setdefault("cost_rates", {"per_minute": float(v.get("cost_per_minute", 0) or 0),
                                         **{k: float(costs.get(k) or 0) for k in
                                            ("tts_per_1k_chars", "llm_input_per_m", "llm_output_per_m",
                                             "voice_agent_per_minute")}})
    session_kw.setdefault("cost_cap", float(brief.get("per_call_cost_cap") or v.get("per_call_cost_cap") or 0))
    session_kw.setdefault("quick_close_s", float(v.get("quick_close_s", 45)))
    vad_cfg = v.get("vad", {}) or {}
    # Live speech-to-text only with the configured provider (an injected stt is a test's).
    stream_stt = session_kw.pop("stream_stt") if "stream_stt" in session_kw else (
        build_streaming_stt(v.get("stt") or {}) if stt is None else None)
    session_cls, rt_kw = _session_class(v, session_kw)
    session = session_cls(
        brain=brain, stt=stt or _speech_stt(v), tts=tts or _speech_tts(v),
        send_audio=send_audio, clear_audio=clear_audio, hangup=hangup, transfer=transfer,
        on_turn=lambda speaker, text: store.add_call_turn(call_id, speaker, text),
        greeting=greeting,
        vad=VAD(threshold=float(vad_cfg.get("threshold", 500)),
                silence_ms=int(vad_cfg.get("silence_ms", 700)),
                min_speech_ms=int(vad_cfg.get("min_speech_ms", 200)),
                max_utterance_ms=int(vad_cfg.get("max_utterance_ms", 15000))),
        max_call_s=max_call_s,
        send_dtmf=send_dtmf if dtmf_on else None, recorder=_recorder(v, call_id),
        stream_stt=stream_stt, **rt_kw, **session_kw)
    session.dtmf_enabled = dtmf_on
    if lookup:
        session.event("crm_lookup", ("found " + (lookup["contact"].get("name") or "a record")
                                     if lookup.get("found") else "no record" if lookup.get("ok")
                                     else f"failed: {lookup.get('error')}")
                      + f" ({lookup.get('ms', 0)} ms{', cached' if lookup.get('cached') else ''})")
    return session, call_id, brain


def knowledge_gap_path():
    """Where unanswered caller questions are logged (C10): one JSON object per
    line, ``{"ts": ..., "query": ...}`` — the raw material for the knowledge-gap
    report (which questions callers ask that the knowledge base can't answer)."""
    return data_dir() / "voip" / "knowledge_gaps.jsonl"


def top_knowledge_gaps(limit: int = 20) -> list[dict[str, Any]]:
    """The knowledge-gap report: most-asked questions the knowledge base
    could not answer, most frequent first (with when each was last asked)."""
    from collections import Counter

    from xplogent.voip import jsonl

    counts: Counter[str] = Counter()
    latest: dict[str, tuple[str, float]] = {}   # key -> (wording last used, when)
    settled: set[str] = set()                   # answered or dismissed on the Knowledge page
    for rec in jsonl.read(knowledge_gap_path()):
        query = " ".join(str(rec.get("query", "")).split())
        if rec.get("settled"):
            settled.add(_gap_key(query))
        elif query and not is_small_talk(query):         # "hi" is not a knowledge gap
            counts[_gap_key(query)] += 1
            latest[_gap_key(query)] = (query, float(rec.get("ts") or 0))
    for key in settled:
        counts.pop(key, None)
    return [{"query": latest[k][0], "count": n, "last_ts": latest[k][1]}
            for k, n in counts.most_common(limit)]


def _gap_key(query: str) -> str:
    """The same question however it was punctuated: "Do you pay weekly?" = "do you pay weekly"."""
    return " ".join(re.findall(r"\w+", query.lower())) or query.lower()


def settle_knowledge_gap(query: str) -> None:
    """This question has been answered, or isn't worth answering: leave it out of the report."""
    from xplogent.voip import jsonl

    jsonl.append(knowledge_gap_path(), {"ts": time.time(), "query": " ".join(query.split())[:500], "settled": True})


def log_knowledge_gap(query: str) -> None:
    """Best-effort: a logging failure must never break a live call."""
    import time

    from xplogent.voip import jsonl

    if is_small_talk(query):
        return
    try:
        jsonl.append(knowledge_gap_path(), {"ts": time.time(), "query": query[:500]})
    except Exception:  # noqa: BLE001
        _log.exception("could not log knowledge gap")


class _Retriever:
    """Knowledge lookup for one call; owns an embedding client that must be closed."""

    def __init__(self, cfg: Config, store: Store, k: int, *, embedder=None) -> None:
        from xplogent.memory.vector import Embedder
        from xplogent.providers.registry import build_provider

        self.store, self.k = store, k
        self.embedder = embedder or Embedder(build_provider(cfg.embedding_model))
        self.min_similarity = float((cfg.voip or {}).get("knowledge_min_similarity", 0.3) or 0)

    async def __call__(self, query: str, *, k: int | None = None, log_gap: bool = True) -> list[str]:
        """Relevant chunks, each labelled with its document: a chunk that matched no word of the
        question and is only loosely similar is dropped (the agent then says it doesn't know,
        instead of reading out whatever ranked first)."""
        from xplogent.core.rag import hybrid_search

        hits = await hybrid_search(self.store, self.embedder, query, k=k or self.k)
        hits = [h for h in hits if h.get("keyword") or h.get("similarity", 0.0) >= self.min_similarity]
        if not hits and log_gap:
            log_knowledge_gap(query)
        return [f"[source: {h.get('source') or 'knowledge base'}]\n{h['content']}" for h in hits]

    async def aclose(self) -> None:
        await self.embedder.provider.aclose()


def _make_retriever(cfg: Config, store: Store, k: int):
    return _Retriever(cfg, store, k)


def end_reason(session: Any, st: Any) -> str:
    """How the call ended, for the CDR: the agent's own reason when it hung up, a transfer, or
    the caller putting the phone down."""
    reason = next((e.get("detail") or "" for e in reversed(getattr(session, "timeline", []) or [])
                   if e.get("kind") == "hangup"), None)
    if reason is not None:
        return reason or "the agent ended the call"
    if getattr(st, "transfer", False) and not getattr(st, "transfer_failed", False):
        return "transferred to a person"
    return "caller hung up"


def finalize_call(cfg: Config, store: Store, call_id: int, session: CallSession,
                  brain: CallBrain, contact_phone: str = "") -> dict[str, Any]:
    """Write the end-of-call record. What must never be lost comes first (do-not-call, the
    outcome, moving the campaign on); each later step may fail without taking the others with it."""
    st = brain.state
    before = store.get_call(call_id) or {}
    if getattr(session, "transfer_unconfirmed", False):    # they hung up while the employee was being asked
        st.transfer, st.transfer_failed = False, True
        st.outcome = "" if st.outcome == "transferred" else st.outcome
    withheld = sum(ch.isdigit() for ch in contact_phone) < 2        # "anonymous", "Unavailable"
    if st.do_not_call and contact_phone and not withheld and not before.get("test"):
        store.add_dnc(contact_phone, "asked on call")

    def attempt(what: str, step: Any) -> Any:
        try:
            return step()
        except Exception:  # noqa: BLE001 - the rest of the write-up still has to happen
            _log.exception("call %s write-up: could not %s", call_id, what)
            return None

    minutes = session.duration_s / 60.0
    cost = (session.cost_estimate() if hasattr(session, "cost_estimate")
            else round(minutes * float((cfg.voip or {}).get("cost_per_minute", 0.0)), 4))
    outcome = st.outcome or ("callback" if st.callback else
                             "transfer_failed" if st.transfer_failed else "abandoned")
    asked = str(getattr(st, "asked", "") or "")
    said = [t["text"] for t in before.get("turns") or [] if t.get("speaker") == "caller"]
    last_words = f"Their last words: “{said[-1][:160]}”" if said else ""
    if st.transfer_failed and not st.callback and outcome in ("transfer_failed", "interested") \
            and not st.do_not_call and not before.get("test"):
        # They were on their way to a colleague and nobody took the call: someone must ring them.
        st.callback_who, st.callback = "recruiter", "as soon as you can"
        st.callback_note = " ".join(x for x in (
            "They were being put through, but nobody took the call.",
            f"They asked: “{asked}”" if asked else last_words) if x)
        outcome = "recruiter_callback" if outcome == "transfer_failed" else outcome
    elif outcome in ("abandoned", "transfer_failed") and asked and not st.do_not_call and not before.get("test"):
        # They asked for a person or a call back and it never happened: a person must ring them,
        # not a retry as if nobody had answered.
        outcome, st.callback_who = "recruiter_callback", "recruiter"
        from xplogent.voip.caller_says import asks_for_person

        st.callback = st.callback or ("as soon as you can" if asks_for_person(asked) else "when they asked: see the note")
        st.callback_note = f"They asked: “{asked}”. The call ended before the agent had arranged it."
    summary = (st.summary or st.callback_note if outcome == "recruiter_callback" else st.summary) or (
        f"Callback requested: {st.callback}" if st.callback else "")
    if outcome == "abandoned":
        from xplogent.voip.caller_says import closing_words

        outcome = closing_words(said) or outcome
    if not summary and st.transfer and not st.transfer_failed:       # for whoever picked it up
        why = str(getattr(st, "transfer_reason", "") or "").strip().rstrip(".")
        why = "" if why.startswith("they asked:") else why             # it is in their words below
        words = " ".join(f"“{x[:160]}”" for x in said[-3:])
        summary = " ".join(x for x in ("The AI put them through.", f"Reason: {why}." if why else "",
                                       f"They said: {words}" if words else "") if x)
    elif not summary and not st.outcome and not st.callback:
        summary = ("The transfer failed." if outcome == "transfer_failed" else "They hung up.") + (
            f" {last_words}" if said else " They did not speak.")
    fields_report = (attempt("read the recorded fields", brain.fields.report)
                     if getattr(brain, "fields", None) is not None else None)
    if fields_report is not None and outcome != "voicemail":     # nobody to ask on a machine
        bits = [f"{k}={v}" for k, v in fields_report["values"].items()]
        if fields_report["missing_required"]:
            bits.append("missing: " + ", ".join(fields_report["missing_required"]))
        if st.exit_path:
            bits.append(f"exit: {st.exit_path}")
        if bits:
            summary = (summary + " | Fields: " + "; ".join(bits)).strip(" |")
    blocked = len(getattr(brain, "guard_blocked", []) or [])
    if blocked:
        summary = (summary + f" | Guard: {blocked} sentence(s) with an unconfirmed figure replaced").strip(" |")
    store.end_call(call_id, outcome=outcome, summary=summary, cost=cost)
    call = store.get_call(call_id) or {}
    test = bool(call.get("test"))
    brief = call.get("brief") if isinstance(call.get("brief"), dict) else {}
    in_campaign = bool(brief.get("campaign_item_id")) and not test
    if in_campaign:         # the campaign item carries the retry / callback, not scheduled_callbacks
        attempt("move the campaign on", lambda: get_service().dialler.call_finished(
            cfg, brief, outcome, call_id, st.callback_at if st.callback_who == "ai" else ""))
    if brief.get("manual_lock"):                   # a manual call's CRM dial lock ends with the call
        attempt("release the dial lock", lambda: _release_soon(cfg, brief))

    values = (fields_report or {}).get("values") or {}
    given = next((str(values[k]) for k in ("caller_name", "candidate_name", "full_name", "name")
                  if values.get(k)), "")
    attempt("save the call details", lambda: store.set_call_cdr(
        call_id, caller_name=given or None, end_reason=end_reason(session, st)))
    if withheld and st.callback and not test:
        from xplogent.voip.upload import to_e164

        contact_phone = next((p for k, x in values.items() if ("phone" in k or "number" in k) and (p := to_e164(x))), "")
        if not contact_phone and not st.do_not_call:
            alerts.alert("callback_no_number", f"A caller with a withheld number wants a call back (call {call_id}): "
                         "see the call for what they said.", force=True)
    if contact_phone and not test and not st.do_not_call:
        attempt("schedule the callback",
                lambda: _schedule_callback(store, call_id, st, brief, contact_phone, outcome, in_campaign))
    if call.get("contact_id") and not test:        # a test call never changes customer records
        status = {"do_not_call": "do_not_call", "interested": "interested",
                  "not_interested": "not_interested", "callback": "callback"}.get(outcome)
        if status or st.callback:
            attempt("update the contact", lambda: store.update_contact_status(
                call["contact_id"], status or "callback", st.callback))
    keep_days = float(((cfg.voip or {}).get("recording") or {}).get("retention_days", 90))

    def save_debug() -> None:                      # the debug view's record of the call (voip/debug.py)
        from xplogent.voip import debug

        debug.save(store, call_id, session)
        store.prune_call_debug(keep_days)

    def save_recording() -> None:
        from xplogent.voip.recording import prune

        path = session.recorder.close()
        if path:
            store.set_call_recording(call_id, str(path))
        prune(keep_days)
    attempt("save the debug trace", save_debug)
    if getattr(session, "recorder", None) is not None:
        attempt("save the recording", save_recording)
    if not test:
        attempt("check the speech services", lambda: alerts.session_result(session.turn_timings))
    result = {"call_id": call_id, "outcome": outcome, "cost": cost, "fields": fields_report,
              "latency_ms": session.latencies_ms, **({"test": True} if test else {})}
    # Post-call CRM push (Part 3a): fire-and-forget, retried in crm.deliver; a CRM outage never
    # blocks or loses the call record. Never for an uploaded list.
    if crm_enabled(cfg) and not brief.get("no_crm"):
        from xplogent.voip.crm import queue_summary

        payload = build_payload(cfg, store, call_id, result, brain, session)
        queue_summary(cfg, store, call_id, payload)          # stored first: the outbox retries it
    return result


def _schedule_callback(store: Store, call_id: int, st: Any, brief: dict[str, Any], phone: str,
                       outcome: str, in_campaign: bool) -> None:
    """The callback agreed on this call: placed by us at its exact time, or put on the list for
    a person. A campaign's own timed callback is kept on its item instead."""
    from datetime import datetime

    if not st.callback:
        return
    call = store.get_call(call_id) or {}
    via = "extension" if call.get("line") == "extension" else (
        "sip" if call.get("transport") == "sip" else "telnyx")
    kept = {k: val for k, val in brief.items() if k not in _LOCK_KEYS}
    note = st.callback_note or st.summary or ""
    at = datetime.fromisoformat(st.callback_at).timestamp() if st.callback_at else time.time()
    if st.callback_at and st.callback_who != "recruiter":
        if in_campaign or outcome != "callback":
            return
        kept["callback_note"] = f"They asked us to call back {st.callback}." + (f" ({note[:200]})" if note else "")
        store.add_scheduled_callback(call_id, phone, at, via=via, spoken=st.callback, note=note[:300], brief=kept)
        return
    # A person must ring them: a recruiter callback, or one without an exact time ("next week"),
    # which the agent said a recruiter will arrange. The callback list is the hand-over.
    if st.callback_who != "recruiter" and outcome in ("not_interested", "no_job", "wrong_person"):
        return
    name = str(call.get("caller_name") or call.get("contact_name")
               or (brief.get("candidate") or {}).get("name") or "")
    store.add_scheduled_callback(call_id, phone, at, via=via, spoken=st.callback, note=note[:300],
                                 brief=kept, who="recruiter", name=name)


def spend_today(cfg: Config) -> float:
    """Dollars spent on real calls since midnight (calling-hours time zone)."""
    from datetime import datetime

    from xplogent.voip import hours

    tz, _ = hours._zone(cfg.voip or {}, None)
    midnight = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    with Store(cfg.db_path) as store:
        return store.spend_since(midnight.timestamp())


# The AI never rings emergency services, on any line (999/112 UK and EU, 911 US, 000 AU).
EMERGENCY_NUMBERS = {"999", "112", "911", "000"}


def is_test_number(cfg: Config, number: str, via: str = "") -> bool:
    """A saved test number, a PBX test extension, or a short internal extension on a SIP
    line (internal calls don't reach the public network)."""
    v = cfg.voip or {}
    key = Store.phone_key(number)
    if key and key in {Store.phone_key(str(n)) for n in (v.get("test_numbers") or [])}:
        return True
    if via in ("sip", "extension"):
        testers = {str(t) for t in ((v.get("sip_extension") or {}).get("test_callers") or [])}
        return number in testers or bool(re.fullmatch(r"[0-9*#]{2,6}", number))
    return False


def test_call_problem(cfg: Config, number: str, via: str) -> str:
    """Why this test call may not be placed ("" = fine). Test calls skip the calling hours
    and the stats, so they only go to your own test numbers, a limited number of times a day."""
    v = cfg.voip or {}
    if not is_test_number(cfg, number, via):
        return ("test calls only go to your own test numbers: add this number under Calls → Call now → "
                "Test numbers first")
    limit = int(v.get("test_calls_per_day", 30) or 0)
    from datetime import datetime

    from xplogent.voip import hours

    tz, _ = hours._zone(v, None)
    midnight = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    with Store(cfg.db_path) as store:
        made = store.count_test_calls_since(midnight)
    if limit and made >= limit:
        return f"today's limit of {limit} test calls is reached (voip.test_calls_per_day)"
    return ""


def daily_cap_problem(cfg: Config) -> str:
    """Why no new outbound call may start today ("" = fine); alerts once at 80 % of the cap."""
    cap = float((cfg.voip or {}).get("daily_cost_cap") or 0)
    if cap <= 0:
        return ""
    spent = spend_today(cfg)
    if spent >= cap:
        alerts.alert("daily_cost_cap", f"Today's call spending (${spent:.2f}) reached the cap of ${cap:.2f}: "
                                       "no new outbound calls until midnight.")
        return f"today's spending cap is reached (${spent:.2f} of ${cap:.2f}); calls resume tomorrow"
    if spent >= 0.8 * cap:
        alerts.alert("daily_cost_80", f"Today's call spending is ${spent:.2f}, 80 % of the ${cap:.2f} cap.")
    return ""


def recover_interrupted_calls(cfg: Config | None = None, live_ids: set[int] | None = None) -> list[int]:
    """At start-up: calls left 'active' by a stop mid-call become 'interrupted', their
    transcript so far goes to the CRM, and an alert says how many were cut off."""
    cfg = cfg or load_config()
    with Store(cfg.db_path) as store:
        ids = store.recover_interrupted_calls(live_ids or set())
        for call_id in ids:
            call = store.get_call(call_id) or {}
            item_id = (call.get("brief") or {}).get("campaign_item_id")
            item = store.get_item(int(item_id)) if item_id else None
            if item and item["state"] in ("dialling", "in_call"):
                # The person was talking to us: never ring them again on the strength of a
                # crash (they may have said "don't call"). The stale sweep skips a done item.
                store.update_item(int(item_id), {"state": "done", "last_outcome": "interrupted",
                                                 "last_call_id": call_id})
            if crm_enabled(cfg) and not call.get("test") and not (call.get("brief") or {}).get("no_crm"):
                from xplogent.voip.crm import queue_summary

                payload = build_payload(cfg, store, call_id, {"outcome": "interrupted"})
                queue_summary(cfg, store, call_id, payload)
    if ids:
        alerts.alert("calls_interrupted",
                     f"{len(ids)} call(s) were cut off because the server stopped during the call "
                     f"(call {', '.join(map(str, ids[:10]))}). They are marked 'interrupted'.")
    return ids


def passing_failure(error: str) -> bool:
    """A callback dial that failed for a reason that passes: our line or the CRM, or a
    recruiter on the phone to the person right now."""
    from xplogent.voip.dialler import line_fault, our_fault

    return our_fault(error) or line_fault(error) or "calling this person right now" in error


def crm_asked(brief: dict[str, Any] | None) -> bool:
    """A call the CRM's Agent call page asked for (not a campaign item)."""
    return bool(brief) and brief.get("source") == "crm_agent_call" and not brief.get("campaign_item_id")


class VoipService:
    """Transport-agnostic call service: live-call registry and outbound policy.

    Telnyx specifics live in :class:`~xplogent.voip.telephony.telnyx_trunk.TelnyxTrunk`,
    SIP in :class:`~xplogent.voip.telephony.sip.SipTrunk` (the running lines set
    ``sip_dialer`` / ``sip_extension_dialer``).
    """

    def __init__(self) -> None:
        from xplogent.voip.telephony.telnyx_trunk import TelnyxTrunk

        self.active: dict[int, LiveCall] = {}             # call row id -> live call controls
        self.telnyx = TelnyxTrunk(self)
        # Set by the SIP lines when they are running: async (number, meta) -> result.
        self.sip_dialer: Any = None                       # trunk line (via="sip")
        self.sip_extension_dialer: Any = None             # extension line (via="extension")
        from xplogent.voip.dialler import Dialler

        self.dialler = Dialler(self)                      # campaigns (automatic calling)

    # -- outbound ---------------------------------------------------------------------
    async def dial(self, to_number: str, cfg: Config | None = None, *, contact_id: int | None = None,
                   test: bool = False, via: str = "telnyx",
                   ignore_hours: bool = False, brief: dict[str, Any] | None = None) -> dict[str, Any]:
        """Place an outbound call. The do-not-call list is checked *before* dialing:
        ringing a number that opted out is already the violation. Calling hours are
        checked too (in the contact's time zone) unless overridden or a test call."""
        cfg = cfg or load_config()
        v = cfg.voip or {}
        if not v.get("enabled") and not test:
            return {"ok": False, "error": "the phone agent is switched off (Calls → Setup); "
                                          "test calls still work"}
        number = clean_number(to_number)
        if not number and via in ("sip", "extension"):   # PBX extensions are short: 100, *43, 2001
            short = re.sub(r"[\s()-]", "", to_number or "")
            number = short if re.fullmatch(r"[0-9*#+]{2,15}", short) else ""
        if not number:
            return {"ok": False, "error": "not a valid phone number (use +countrycode…)"}
        if number.lstrip("+") in EMERGENCY_NUMBERS:
            return {"ok": False, "error": "the AI never dials emergency numbers"}
        store = Store(cfg.db_path)
        try:
            if store.is_dnc(number):
                return {"ok": False, "error": "number is on the do-not-call list"}
            contact = store.get_contact(contact_id) if contact_id else store.find_contact_by_phone(number)
        finally:
            store.close()
        if not test and not ignore_hours:
            problem = calling_hours_problem(v, contact)
            if problem:
                return {"ok": False, "error": problem, "hours": True}
        if test and (test_problem := test_call_problem(cfg, number, via)):
            return {"ok": False, "error": test_problem, "test_policy": True}
        if cap_problem := daily_cap_problem(cfg):             # test calls cost money too
            return {"ok": False, "error": cap_problem, "cost_cap": True}
        # Both SIP lines share the "sip" transport; the line tag keeps them apart.
        meta = {"contact_id": contact["id"] if contact else None, "test": test, "number": number,
                "transport": "sip" if via in ("sip", "extension") else via}
        if brief and not brief.get("campaign_item_id"):   # a lease from an earlier call is never reused
            brief = {k: val for k, val in brief.items() if k not in _LOCK_KEYS}
        if brief:                        # campaign call: the vacancy and the candidate (CRM v2)
            meta["brief"] = brief
        if not test and not (brief or {}).get("no_crm"):    # an uploaded list never touches the CRM
            from xplogent.voip import crm

            if crm.lookup_enabled(cfg):
                found = await crm.lookup(cfg, number, direction="outbound",
                                         line="extension" if via == "extension" else via,
                                         sale_id=(brief or {}).get("sale_id"))
                if found.get("found") and (found.get("contact") or {}).get("do_not_call"):
                    return {"ok": False, "error": "the CRM marks this number do-not-call"}
                # A call about a CRM candidate needs the CRM's say before it goes out. One the CRM
                # asked for was vetted there (blocked / do-not-call) and must still take the lock
                # below; a dashboard call naming an applicant has only this lookup, so without it
                # do-not-call is unknown: refuse. Campaigns stop here too; a plain manual dial
                # goes ahead with a warning.
                crm_candidate = crm_asked(brief) or bool((brief or {}).get("applicant_id"))
                if not found.get("ok") and crm_candidate and not crm_asked(brief):
                    return {"ok": False, "error": "the CRM can't be reached to check do-not-call "
                                                  f"({found.get('error') or 'no answer'}): not dialling, try again"}
                meta["crm_lookup"] = found
                person = found.get("contact") or {}
                # Who the CRM says this is; a call the CRM asked for (or a campaign preview) names the
                # applicant itself, so a slow lookup never means calling without the lock.
                applicant_id = (person.get("applicant_id") if found.get("found") else None) \
                    or (brief or {}).get("applicant_id")
                if applicant_id and not (brief or {}).get("campaign_item_id"):
                    # A manual call to a CRM candidate takes the dial lock too (campaigns take their own),
                    # so a recruiter and the AI never ring the same person at once.
                    lock = await crm.dial_lock(cfg, number, int(applicant_id),
                                               ttl_seconds=int(v.get("max_call_seconds") or 900) + 300)
                    if lock["status"] == 409:
                        return {"ok": False, "locked": True, "locked_by": lock["locked_by"] or "a recruiter",
                                "error": f"{lock['locked_by'] or 'a recruiter'} is calling this person right now "
                                         "(CRM dial lock): try again in a few minutes"}
                    if lock["locked"]:
                        brief = {**(brief or brief_from_lookup(person)), "lock_token": lock["lock_token"],
                                 "lock_phone": number, "manual_lock": True}
                        meta["brief"] = brief
                    elif crm_candidate:  # a recruiter could be ringing them right now: don't
                        return {"ok": False, "error": "the CRM dial lock can't be checked "
                                                      f"({lock.get('error') or lock['status']}): not dialling, try again"}
                    else:                # a plain manual dial: a person chose to call, so go ahead and warn
                        meta["lock_warning"] = f"CRM dial lock unavailable ({lock.get('error') or lock['status']})"
                        _log.warning("calling %s without the CRM dial lock: %s", number, meta["lock_warning"])
        if via in ("sip", "extension"):
            meta["line"] = via if via == "extension" else "trunk"
        if not test and meta.get("brief"):
            from xplogent.voip import warmup

            warmup.start(cfg, number, meta)          # the opening line, while the phone rings
        if via in ("sip", "extension"):
            dialer = self.sip_dialer if via == "sip" else self.sip_extension_dialer
            if dialer is None:
                return {"ok": False, "error": "the SIP trunk is not set up (Calls → Telephony)"
                        if via == "sip" else
                        "the PBX extension line is not set up or not switched on (Calls → Telephony)"}
            res = await dialer(number, meta)
        else:
            res = await self.telnyx.dial(number, meta, v)
        if not test:
            alerts.dial_result(res)          # 5 carrier/line failures in a row → alert
        if not res.get("ok") and not test and crm_asked(brief):
            # Refused before it rang for long (busy, unavailable, a carrier API error): the CRM
            # still hears about it. Our own line faults are skipped inside.
            self.record_crm_unanswered(cfg, number, brief or {}, str(res.get("error") or "dial failed"))
        if not res.get("ok") and (brief or {}).get("manual_lock"):
            await release_manual_lock(cfg, brief)
        if meta.get("lock_warning") and res.get("ok"):
            res = {**res, "warning": meta["lock_warning"]}
        return res

    def record_crm_unanswered(self, cfg: Config, phone: str, brief: dict[str, Any], reason: str) -> int | None:
        """A call the CRM asked for (Agent call page) that was busy, rang out or failed at the
        callee: log it and send the CRM a call summary, as a campaign attempt does. Our own
        line failing (credentials, line off) is not the candidate's outcome: nothing is sent."""
        from xplogent.voip.dialler import line_fault, log_unanswered_call, our_fault

        if line_fault(reason) or our_fault(reason):
            return None
        try:
            call_id, outcome = log_unanswered_call(cfg, phone, brief, reason)
        except Exception:  # noqa: BLE001 - bookkeeping must never break the dial path
            _log.exception("could not record the unanswered CRM call to %s", phone)
            return None
        _log.info("CRM-asked call to %s not answered (%s): %s", phone, outcome, reason[:120])
        return call_id

    def not_answered(self, meta: dict[str, Any], reason: str) -> None:
        """A line says a placed call rang out, was busy or failed (campaign bookkeeping, and
        calls the CRM asked for)."""
        self.dialler.not_answered(meta, reason)
        brief = meta.get("brief") or {}
        if crm_asked(brief) and not meta.get("test"):
            self.record_crm_unanswered(load_config(), str(meta.get("number") or ""), brief, reason)
        if (meta.get("brief") or {}).get("manual_lock"):
            _release_soon(load_config(), meta["brief"])

    # -- callbacks we promised ---------------------------------------------------------
    async def run_due_callbacks(self, cfg: Config | None = None, now: float | None = None) -> list[dict[str, Any]]:
        """Place the AI callbacks that are due (exact times agreed on earlier calls)."""
        import time

        from xplogent.voip import hours

        cfg = cfg or load_config()
        v = cfg.voip or {}
        if not v.get("enabled") or not (v.get("callbacks") or {}).get("auto_dial", True):
            return []
        now = time.time() if now is None else now
        with Store(cfg.db_path) as store:
            due = store.due_callbacks(now)
        done = []
        for cb in due:
            with Store(cfg.db_path) as store:
                if store.is_dnc(cb["phone"]):         # they opted out since: nobody should ring them
                    store.set_callback_status(cb["id"], "cancelled", "on the do-not-call list")
                    continue
                if now - float(cb.get("due_at") or cb["at"]) > 6 * 3600:      # e.g. the server was off: too late now
                    store.set_callback_status(cb["id"], "missed", "more than 6 hours late")
                    alerts.alert("callback_missed", f"A promised callback to {cb['phone']} "
                                 f"({cb['spoken']}) was missed: call them yourself.")
                    continue
                res = await self.dial(cb["phone"], cfg, via=cb["via"] or "telnyx", brief=cb["brief"] or None)
                if not res.get("ok") and res.get("hours"):
                    # Hours changed since it was agreed: the next allowed time instead.
                    from datetime import datetime

                    nxt = hours.next_allowed(v, None, datetime.fromtimestamp(now).astimezone())
                    if nxt is not None:
                        store.reschedule_callback(cb["id"], nxt.timestamp())
                        continue
                err = str(res.get("error") or "")
                if not res.get("ok") and passing_failure(err):
                    # Our side or someone else on the line right now: try again in 10 minutes
                    # (the 6-hour rule above still ends it, with an alert).
                    store.reschedule_callback(cb["id"], now + 600, retry=True)
                    _log.info("callback %s to %s held for 10 minutes: %s", cb["id"], cb["phone"], err[:120])
                    continue
                store.set_callback_status(cb["id"], "dialled" if res.get("ok") else "failed",
                                          err or str(res.get("state") or ""))
                if not res.get("ok"):
                    alerts.alert("callback_failed", f"A promised callback to {cb['phone']} ({cb['spoken']}) "
                                 f"could not be placed ({err[:120]}): call them yourself.")
            done.append({**cb, "result": res})
        return done

    async def callback_loop(self, every_s: float = 30.0) -> None:
        import asyncio

        while True:
            await asyncio.sleep(every_s)
            try:
                await self.run_due_callbacks()
            except Exception:  # noqa: BLE001 - keep the loop alive
                _log.exception("callback runner failed")
            try:
                from xplogent.voip import warmup

                warmup.sweep()                  # staged data of calls never answered (> 1 day)
                with Store(load_config().db_path) as store:
                    store.prune_deleted_calls()
            except Exception:  # noqa: BLE001
                _log.exception("clean-up sweep failed")

    # -- live calls -----------------------------------------------------------------------
    def live_by_ref(self, ref: str) -> LiveCall | None:
        if not ref:
            return None
        return next((c for c in self.active.values() if c.ref == ref), None)

    def register(self, live: LiveCall) -> None:
        self.active[live.call_id] = live

    def unregister(self, call_id: int) -> None:
        self.active.pop(call_id, None)

    # -- Telnyx entry points (routes) -----------------------------------------------------
    async def handle_webhook(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self.telnyx.handle_webhook(payload)

    async def run_media_socket(self, websocket, token: str) -> None:
        await self.telnyx.run_media_socket(websocket, token)


_SERVICE: VoipService | None = None


def get_service() -> VoipService:
    global _SERVICE
    if _SERVICE is None:
        _SERVICE = VoipService()
    return _SERVICE
