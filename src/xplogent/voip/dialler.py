"""Campaigns: the automatic dialler for one vacancy's candidates (CRM API v2), or for a list
of names and numbers uploaded as Excel / CSV (``source: upload``: no CRM at all, see
:meth:`Dialler._dial_upload_item`).

Every few seconds :meth:`Dialler.tick` looks at each switched-on campaign and dials only
when **all** of these hold:
- the phone agent is on and **Stop all** isn't pressed;
- it's inside the calling hours;
- the campaign's and today's spending caps aren't reached;
- the campaign has fewer than ``max_concurrent`` calls in progress and has started fewer than
  ``calls_per_min`` in the last minute.

Candidates come from the CRM's ``campaigns/queue``. Right before each dial the item is
checked again:
1. a fresh contact lookup (do-not-call, blocked / not interested / no job);
2. the local do-not-call list;
3. TPS when the campaign needs it (fail closed);
4. the CRM dial lock, so no recruiter rings the same person at the same moment.

When the call ends, the item moves on by outcome: no answer, busy, voicemail or abandoned
get another try later (``retry_policy``), an agreed callback is dialled at its time, and
everything else is final.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta
from typing import Any

from xplogent.core.config import Config, load_config
from xplogent.core.logging import get_logger
from xplogent.memory.store import Store
from xplogent.voip import alerts, compliance, crm, hours

_log = get_logger("voip.dialler")

RETRY_OUTCOMES = {"no_answer", "busy", "voicemail", "abandoned"}
DEFAULT_POLICY = {"max_attempts": 3, "gaps_hours": [2, 22, 24]}
MAX_AI_ATTEMPTS_7D = 3                     # across every campaign, per candidate
REFILL_BELOW = 10
REFILL_EVERY_S = 300
LINES = ("telnyx", "sip", "extension")
CONSENT = ("applied", "registered", "cold")


# ── whose fault was it? ─────────────────────────────────────────────────────────────
# "call to <number>: <SIP status or our own error>" is what a SIP line reports; "Telnyx: <cause>"
# is Telnyx's hangup cause for a call it placed; anything else is our own error text.
_CALL_TO = re.compile(r"^\s*call to [^:]*:\s*", re.I)
_LINE_CODES = {401, 402, 403, 407}
_OUR_CODES = {500, 502, 503, 504}
_LINE_FAULT = re.compile(r"\b(401|402|403|407)\b|unauthori[sz]ed|forbidden|proxy authentication|not set up"
                         r"|not switched on|not registered|voip is disabled|set your telnyx|application id"
                         r"|insufficient (funds|balance|credit)", re.I)
_OUR_FAULT = re.compile(r"too many calls|\bRTP\b:|no response from the phone server|connection attempts failed"
                        r"|connecterror|can't be reached|can't be checked|\b(500|502|503|504)\b|timed? ?out"
                        r"|timeouterror|connection (refused|reset|error)|refused the call:\s*$", re.I)
_BAD_NUMBER = re.compile(r"not a valid phone number|never dials emergency", re.I)
OUR_FAULT_RETRIES = 3                    # then it counts as a normal failed attempt (no endless loop)
OUR_FAULT_WAIT_S = 900
LINE_FAULT_WAIT_S = 900                  # the person goes to the back of the queue this long
LINE_FAULT_HOLD_S = 60                   # and the campaign leaves the line alone for a minute
LINE_FAULT_STRIKES = 3                   # refused this often while others go through: skip the number
CALLBACK_LATE_S = 6 * 3600               # a promised callback this late goes to a person
CHECK_RETRY_S = 300                      # a CRM / TPS check that gave no answer for one person


def _what_failed(reason: str) -> str:
    """The reason without "call to <number>:": an extension such as 403 or 600 is a number, not
    a SIP status."""
    return _CALL_TO.sub("", reason or "").strip()


def classify_failure(reason: str) -> str:
    """Why a dial failed: ``callee`` (their answer: it counts as a try), ``line`` (our line
    refused it: credentials, not set up), ``ours`` (a passing problem on our side) or ``number``
    (it can never be dialled)."""
    text = reason or ""
    if _BAD_NUMBER.search(text):
        return "number"
    if re.match(r"\s*telnyx:", text, re.I):
        return "callee"                  # Telnyx placed the call; "timeout" = nobody picked up
    rest = _what_failed(text)
    if _CALL_TO.match(text):
        if not rest:
            return "ours"                # the attempt broke without a word from the phone server
        if m := re.match(r"(\d{3})\b", rest):
            code = int(m.group(1))
            return "line" if code in _LINE_CODES else "ours" if code in _OUR_CODES else "callee"
    if _LINE_FAULT.search(rest):
        return "line"
    return "ours" if _OUR_FAULT.search(rest) else "callee"


def line_fault(reason: str) -> bool:
    """The dial failed because of our line (credentials, line off), not the callee."""
    return classify_failure(reason) == "line"


def our_fault(reason: str) -> bool:
    """The dial failed on our side for a passing reason (line full, no RTP port, the carrier or
    the CRM down, a network timeout): no attempt, no call row, no summary."""
    return classify_failure(reason) == "ours"


def invalid_number(reason: str) -> bool:
    return classify_failure(reason) == "number"


def unanswered_outcome(reason: str) -> str:
    """A failed or unanswered dial → the CRM outcome (SIP status codes or Telnyx causes)."""
    text = _what_failed(reason).lower().replace("_", " ")
    if re.search(r"\b486\b|\b600\b|busy", text):
        return "busy"
    if re.search(r"\b(404|410|484|604)\b|unallocated|invalid number|not found|unobtainable", text):
        return "number_unobtainable"
    return "no_answer"


def log_unanswered_call(cfg: Config, phone: str, brief: dict[str, Any], reason: str) -> tuple[int, str]:
    """Record a dial that never became a conversation as an ended call, and queue its
    summary for the CRM (which writes the call log and ends the dial lock).
    Returns ``(call_id, outcome)``."""
    outcome = unanswered_outcome(reason)
    with Store(cfg.db_path) as store:
        call_id = store.start_call("outbound", "", phone, transport="", line="")
        store.set_call_brief(call_id, brief)
        store.end_call(call_id, outcome=outcome, summary=f"Not answered ({reason[:120]})")
        store.set_call_cdr(call_id, caller_name=str((brief.get("candidate") or {}).get("name") or ""),
                           end_reason=f"not answered: {reason[:150]}")
        if crm.crm_enabled(cfg) and not brief.get("no_crm"):
            payload = crm.build_payload(cfg, store, call_id, {"outcome": outcome})
            crm.queue_summary(cfg, store, call_id, payload)
    return call_id, outcome


def line_not_ready(line: str) -> str:
    """A SIP line that is set up to register but isn't registered yet (e.g. just after a
    restart): wait for it instead of failing dials. A line that isn't set up at all still
    fails the dial, which raises the line alert."""
    if line not in ("sip", "extension"):
        return ""
    from xplogent.voip.telephony import sip

    trunk = sip.current_line("trunk" if line == "sip" else "extension")
    if trunk is not None and trunk.s.register and not trunk.registered:
        return f"waiting for the {line} line to register"
    return ""


def policy(campaign: dict[str, Any]) -> dict[str, Any]:
    p = {**DEFAULT_POLICY, **(campaign.get("retry_policy") or {})}
    p["max_attempts"] = max(1, int(p.get("max_attempts") or 3))
    p["gaps_hours"] = [float(g) for g in (p.get("gaps_hours") or DEFAULT_POLICY["gaps_hours"])] or [24.0]
    return p


def is_upload(campaign: dict[str, Any]) -> bool:
    """A standalone campaign: its own uploaded list, no vacancy, nothing to or from the CRM."""
    return str(campaign.get("source") or "crm") == "upload"


UPLOAD_DIALS_PER_DAY = 2                   # an uploaded contact is rung at most twice a day


def campaign_brief(c: dict[str, Any], base: dict[str, Any] | None = None, *, test: bool = False) -> dict[str, Any]:
    """What a call from this campaign knows: the person (``base``), the campaign's limits and,
    for an uploaded list, its script, opening line, agent name and transfer number. Used for
    real dials and for tests (``test``: no campaign item, so nothing on the list changes)."""
    # The person's brief is kept between tries: what the campaign says comes from the campaign as
    # it is now, or a cleared opening line or an old rate of pay would live on in the retries.
    kept = {k: v for k, v in (base or {}).items() if k not in ("opening", "agent_name", "faq", "campaign_script")}
    b: dict[str, Any] = {**kept, "campaign_id": c["id"], "campaign_name": str(c.get("name") or ""),
                         "max_call_seconds": int(c.get("max_call_seconds") or (240 if is_upload(c) else 480)),
                         "per_call_cost_cap": float(c.get("per_call_cost_cap") or 0)}
    if is_upload(c):
        b.update(source="upload", no_crm=True, campaign_script=str(c.get("script") or ""),
                 transfer_to=str(c.get("transfer_to") or ""), agent_name=str(c.get("agent_name") or ""),
                 opening=str(c.get("opening") or ""), max_sentences=int(c.get("max_sentences") or 0))
    else:
        b["sale"] = c.get("sale") or b.get("sale") or {}
        b.setdefault("sale_id", c.get("sale_id"))
        if str(c.get("opening") or "").strip():          # optional: else the identity line
            b.update(opening=str(c["opening"]), agent_name=str(c.get("agent_name") or ""))
    if c.get("faq"):
        b["faq"] = list(c["faq"])
    if test:
        b["test_campaign"] = True
        for key in ("campaign_item_id", "attempt", "final_attempt", "lock_token"):
            b.pop(key, None)
    return b


def hand_to_person(cfg: Config, store: Store, item: dict[str, Any], note: str) -> str:
    """Put a campaign's promised callback on the callback list for a person. Returns its time as
    spoken, or "" when they have opted out since."""
    from xplogent.voip.callbacks import spoken

    if store.is_dnc(item["phone"]):
        store.update_item(item["id"], {"state": "skipped", "skip_reason": "do-not-call list"})
        return ""
    due = float(item["brief"].get("callback_due") or item["next_at"])
    at = spoken(datetime.fromtimestamp(due, hours._zone(cfg.voip or {}, None)[0]))
    store.update_item(item["id"], {"state": "done", "skip_reason": "on the callback list for a person"})
    store.add_scheduled_callback(
        int(item.get("last_call_id") or 0), item["phone"], due, spoken=at, note=note,
        brief={k: v for k, v in item["brief"].items() if k != "lock_token"}, who="recruiter",
        name=str(item.get("name") or (item["brief"].get("candidate") or {}).get("name") or ""))
    return at


def enable_problem(cfg: Config, campaign: dict[str, Any]) -> str:
    """Why this campaign can't be switched on ("" = it can)."""
    upload = is_upload(campaign)
    if not upload and not campaign.get("sale_id"):
        return "pick a vacancy first"
    if campaign.get("line") not in LINES:
        return "pick the phone line the campaign calls on"
    consent = campaign.get("consent_basis") or "applied"
    if consent not in CONSENT:
        return "pick the consent basis (applied, registered or cold)"
    if consent == "cold" and not (campaign.get("cold_signoff") or {}).get("by"):
        return "cold calling needs an admin's legal sign-off first"
    if compliance.required(cfg, consent) and not compliance.configured(cfg):
        return "this campaign must be TPS-screened: set up TPS screening (Campaigns → TPS screening) first"
    if upload:
        target = str(campaign.get("transfer_to") or "").strip()
        if not target:
            return "set the number to put interested people through to (an extension, queue or +number)"
        if not target.startswith("+") and campaign.get("line") == "telnyx":
            return "an extension or queue number only works on a SIP line: pick the SIP trunk or PBX extension line"
        if campaign.get("id") is not None:
            with Store(cfg.db_path) as store:
                counts = store.item_counts(int(campaign["id"]))
            if not counts.get("queued", 0) and not counts.get("retry_wait", 0):
                return "upload a list of names and numbers first"
        return ""
    if not crm.crm_enabled(cfg):
        return "the CRM link is off (Calls → Call agent → CRM)"
    return ""


class Dialler:
    def __init__(self, service: Any) -> None:
        self.service = service
        self._dials: dict[int, deque[float]] = defaultdict(deque)   # campaign -> dial start times
        self._refilled: dict[int, float] = {}                         # campaign -> last CRM refill
        self._line_hold: dict[int, float] = {}        # campaign -> its line refused a dial: wait until
        self._last_ok: dict[int, float] = {}          # campaign -> when its line last took a call
        self._busy = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()

    # -- the loop ------------------------------------------------------------------
    async def loop(self) -> None:
        while True:
            try:
                every = float(((load_config().voip or {}).get("campaigns") or {}).get("tick_s", 5))
            except Exception:  # noqa: BLE001 - a bad config value must not stop every campaign
                _log.exception("campaigns.tick_s unreadable: ticking every 5 s")
                every = 5.0
            await asyncio.sleep(max(1.0, every if every == every else 5.0))      # NaN-safe
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - keep dialling tomorrow even if today broke
                _log.exception("dialler tick failed")

    async def tick(self, cfg: Config | None = None, now: float | None = None) -> dict[str, Any]:
        cfg = cfg or load_config()
        v = cfg.voip or {}
        now = time.time() if now is None else now
        self.hand_over_missed_callbacks(cfg, now)      # also while campaigns are off or stopped
        if not v.get("enabled"):
            return {"stopped": "the phone agent is off"}
        if (v.get("campaigns") or {}).get("stop_all"):
            return {"stopped": "Stop all is on"}
        if self._busy.locked():
            return {"stopped": "previous tick still running"}
        async with self._busy:
            await self.sweep_stale(cfg, now)
            with Store(cfg.db_path) as store:
                campaigns = [c for c in store.list_campaigns() if c["enabled"]]
            out = {}
            for c in campaigns:
                try:
                    out[c["id"]] = await self._run_campaign(cfg, c, now)
                except Exception as exc:  # noqa: BLE001 - one broken campaign must not stop the rest
                    _log.exception("campaign %s failed", c["id"])
                    out[c["id"]] = f"error: {exc}"
            return out

    def hand_over_missed_callbacks(self, cfg: Config, now: float) -> int:
        """Callbacks agreed on campaign calls that are over 6 hours late (the campaign was switched
        off, paused at its cap, the server was down…): a person gets them, with an alert."""
        with Store(cfg.db_path) as store:
            late = [it for it in store.waiting_callbacks()
                    if now - float(it["brief"].get("callback_due") or it["next_at"]) > CALLBACK_LATE_S]
            for it in late:
                at = hand_to_person(cfg, store, it, "We promised to ring them back at this time and didn't.")
                if at:
                    alerts.alert("campaign_callback_missed", f"A callback promised to {it['phone']} ({at}) was "
                                 "missed: its campaign wasn't calling. It is on the callback list: call them yourself.")
        return len(late)

    async def _run_campaign(self, cfg: Config, c: dict[str, Any], now: float) -> str:
        v = cfg.voip or {}
        if problem := hours.problem(v, None, datetime.fromtimestamp(now).astimezone()):
            return problem
        tz, _ = hours._zone(v, None)
        midnight = datetime.fromtimestamp(now, tz).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        with Store(cfg.db_path) as store:
            spent = store.campaign_spend_since(c["id"], midnight)
            counts = store.item_counts(c["id"])
        cap = float(c.get("daily_cost_cap") or 0)
        if cap and spent >= cap:
            self._pause(cfg, c, f"today's cap of ${cap:.2f} is reached (spent ${spent:.2f})")
            return "paused: cost cap"
        if cap and spent >= 0.8 * cap:
            alerts.alert(f"campaign_{c['id']}_80", f"Campaign '{c['name']}' has spent ${spent:.2f} today, "
                                                   f"80 % of its ${cap:.2f} cap.")
        from xplogent.voip.service import daily_cap_problem

        if problem := daily_cap_problem(cfg):
            return problem
        if problem := line_not_ready(c.get("line", "")):
            return problem
        if now < self._line_hold.get(c["id"], 0):
            return "waiting a minute: the line refused a call"
        in_flight = counts.get("dialling", 0) + counts.get("in_call", 0)
        recent = self._dials[c["id"]]
        while recent and now - recent[0] >= 60:
            recent.popleft()
        slots = min(int(c.get("max_concurrent") or 1) - in_flight, int(c.get("calls_per_min") or 1) - len(recent))
        if (not is_upload(c) and counts.get("queued", 0) < REFILL_BELOW
                and now - self._refilled.get(c["id"], 0) >= REFILL_EVERY_S):
            self._refilled[c["id"]] = now                   # at most every 5 minutes: spare the CRM
            await self.refill(cfg, c, now)
        if slots <= 0:
            return "at its limit"
        with Store(cfg.db_path) as store:
            due = store.due_items(c["id"], now, slots)
        placed = 0
        for item in due:
            result = await self._dial_item(cfg, c, item, now)
            if result == "stop":                    # TPS or the CRM unreachable: fail closed
                return "stopped this round (checks unavailable)"
            placed += result == "dialled"
        return f"dialled {placed}"

    def _pause(self, cfg: Config, c: dict[str, Any], why: str) -> None:
        with Store(cfg.db_path) as store:
            store.update_campaign(c["id"], {"enabled": 0, "paused_reason": why})
        alerts.alert(f"campaign_{c['id']}_paused", f"Campaign '{c['name']}' paused: {why}. Calls in progress finish.")

    # -- candidates ------------------------------------------------------------------
    async def refill(self, cfg: Config, c: dict[str, Any], now: float | None = None) -> dict[str, Any]:
        """Queue the CRM's next candidates for this vacancy (duplicates are ignored)."""
        now = time.time() if now is None else now
        res = await crm.campaign_queue(cfg, int(c["sale_id"]), radius_km=float(c.get("radius_km") or 15), limit=50)
        if not res["ok"]:
            if res["error"] == "sale_not_callable":
                self._pause(cfg, c, "the vacancy is closed, on hold or has reached its CV limit")
            return {"ok": False, "error": res["error"], "added": 0}
        rows, too_many = [], 0
        with Store(cfg.db_path) as store:
            if res["sale"]:
                store.update_campaign(c["id"], {"sale": res["sale"]})
            for cand in res["candidates"]:
                if store.ai_attempts_since(cand["applicant_id"], now - 7 * 86400) >= MAX_AI_ATTEMPTS_7D:
                    too_many += 1
                    continue
                rows.append({"applicant_id": cand["applicant_id"], "phone": cand["phone_e164"],
                             "name": cand.get("name", ""),
                             "brief": {"applicant_id": cand["applicant_id"], "sale_id": c["sale_id"],
                                       "sale": res["sale"] or c.get("sale") or {}, "candidate": cand}})
            added = store.add_campaign_items(c["id"], rows)
        return {"ok": True, "added": added, "skipped": {**res["skipped"], "called_3_times_this_week": too_many}}

    def _hold_for_rule(self, cfg: Config, item_id: int, attempt: int, res: dict[str, Any], now: float) -> None:
        """The dial was refused by calling hours (e.g. the contact's own time zone) or a cost
        cap: not an attempt, and not retried every tick (each try repeats the CRM lookup, TPS
        check and dial lock). Calling hours: wait 30 minutes; a cost cap: an hour."""
        wait = 1800 if res.get("hours") else 3600
        with Store(cfg.db_path) as store:
            store.update_item(item_id, {"state": "retry_wait", "attempts": max(0, attempt - 1),
                                        "next_at": now + wait, "skip_reason": str(res.get("error") or "")[:160]})

    def _defer(self, cfg: Config, item: dict[str, Any], now: float, why: str) -> str:
        """A check gave no answer for this person: don't dial them now (fail closed), and let the
        next person be tried instead of standing first in the queue for ever."""
        with Store(cfg.db_path) as store:
            store.update_item(item["id"], {"next_at": now + CHECK_RETRY_S, "skip_reason": why[:160]})
        return "stop"

    @staticmethod
    def _start_item(cfg: Config, item_id: int, attempt: int, brief: dict[str, Any]) -> bool:
        """Mark the person as being rung; False if they were taken off the list during the checks."""
        with Store(cfg.db_path) as store:
            store.update_item(item_id, {"state": "dialling", "attempts": attempt, "brief": brief, "skip_reason": ""})
            return store.get_item(item_id) is not None

    def _skip(self, cfg: Config, item: dict[str, Any], reason: str) -> str:
        with Store(cfg.db_path) as store:
            store.update_item(item["id"], {"state": "skipped", "skip_reason": reason})
        return "skipped"

    async def _dial_item(self, cfg: Config, c: dict[str, Any], item: dict[str, Any], now: float) -> str:
        if is_upload(c):
            return await self._dial_upload_item(cfg, c, item, now)
        phone = item["phone"]
        if item.get("applicant_id") and item.get("last_outcome") != "callback":
            with Store(cfg.db_path) as store:      # other campaigns may have rung them since refill
                week = store.ai_attempts_since(int(item["applicant_id"]), now - 7 * 86400)
            if week >= MAX_AI_ATTEMPTS_7D:
                with Store(cfg.db_path) as store:
                    store.update_item(item["id"], {"state": "retry_wait", "next_at": now + 86400,
                                                   "skip_reason": f"{MAX_AI_ATTEMPTS_7D} AI calls in 7 days: "
                                                                  "trying again tomorrow"})
                return "held"
        found = await crm.lookup(cfg, phone, direction="outbound", sale_id=c.get("sale_id"))
        if not found["ok"]:                                # can't confirm do-not-call: don't dial
            return self._defer(cfg, item, now, f"the CRM check failed: {found.get('error') or 'no answer'}")
        contact = found.get("contact") or {}
        if contact.get("do_not_call"):
            return self._skip(cfg, item, "do not call (CRM)")
        flags = contact.get("flags") or {}
        for flag, why in (("blocked", "blocked in the CRM"), ("temp_not_interested", "not interested"),
                          ("no_job", "not looking for work")):
            if flags.get(flag):
                return self._skip(cfg, item, why)
        with Store(cfg.db_path) as store:
            if store.is_dnc(phone):
                return self._skip(cfg, item, "do-not-call list")
            if compliance.required(cfg, c.get("consent_basis") or "applied"):
                tps = await compliance.screen(cfg, store, [phone])
                if not tps["ok"]:
                    alerts.alert("tps_unreachable", f"TPS screening failed, so campaign '{c['name']}' is not "
                                                    f"dialling: {tps['error']}")
                    return self._defer(cfg, item, now, f"TPS check: {tps['error']}")
                if reg := compliance.registered(tps["results"].get(phone)):
                    return self._skip(cfg, item, f"registered with {reg.upper()}")
        max_s = int(c.get("max_call_seconds") or 480)
        lock = await crm.dial_lock(cfg, phone, item["applicant_id"], ttl_seconds=max_s + 300)
        if lock["status"] == 409:
            with Store(cfg.db_path) as store:
                store.update_item(item["id"], {"state": "retry_wait", "next_at": now + 2 * 3600,
                                               "skip_reason": f"being called by {lock['locked_by'] or 'someone'}"})
            return "locked"
        if not lock["ok"]:
            return self._defer(cfg, item, now, f"the CRM dial lock failed: {lock.get('error') or 'no answer'}")
        p = policy(c)
        attempt = int(item["attempts"]) + 1
        # Through campaign_brief, as uploads, tests and the preview do: the campaign's own opening
        # line, agent name and Q&A must reach real calls too, not only tests.
        brief = {**campaign_brief(c, item["brief"]), "campaign_item_id": item["id"], "attempt": attempt,
                 "final_attempt": attempt >= p["max_attempts"], "max_call_seconds": max_s,
                 "per_call_cost_cap": float(c.get("per_call_cost_cap") or 0), "lock_token": lock["lock_token"]}
        if not self._start_item(cfg, item["id"], attempt, brief):
            await crm.dial_unlock(cfg, phone, lock["lock_token"])
            return "removed"
        self._dials[c["id"]].append(now)
        res = await self.service.dial(phone, cfg, via=c["line"], brief=brief)
        if res.get("ok"):
            self._last_ok[c["id"]] = time.time()
            return "dialled"
        if res.get("hours") or res.get("cost_cap"):           # a rule changed in between: not an attempt
            self._hold_for_rule(cfg, item["id"], attempt, res, now)
            await crm.dial_unlock(cfg, phone, lock["lock_token"])
            return "held"
        if "do-not-call" in str(res.get("error")):
            await crm.dial_unlock(cfg, phone, lock["lock_token"])
            return self._skip(cfg, item, "do-not-call list")
        if line_fault(str(res.get("error"))):
            await self._line_fault(cfg, c, item["id"], attempt, phone, lock["lock_token"], str(res.get("error")))
            return "stop"
        if invalid_number(str(res.get("error"))):
            await crm.dial_unlock(cfg, phone, lock["lock_token"])
            return self._skip(cfg, item, str(res.get("error")))
        if await self._our_fault(cfg, item["id"], attempt, phone, lock["lock_token"], str(res.get("error"))):
            return "held"
        await self.record_unanswered(cfg, item["id"], str(res.get("error") or "dial failed"))
        return "failed"

    async def _line_fault(self, cfg: Config, c: dict[str, Any], item_id: int, attempt: int, phone: str,
                          lock_token: str, error: str) -> None:
        """Our line refused the dial: no try is used, the person goes to the back of the queue and
        someone is told. A number refused again and again while the line takes other calls is the
        number's problem (barred, wrong): it is skipped, with the reason."""
        cid, now = int(c.get("id") or 0), time.time()
        self._line_hold[cid] = now + LINE_FAULT_HOLD_S
        with Store(cfg.db_path) as store:
            item = store.get_item(item_id) or {}
            brief = dict(item.get("brief") or {})
            strikes, first = int(brief.get("line_faults") or 0) + 1, float(brief.get("line_fault_at") or now)
            brief.update(line_faults=strikes, line_fault_at=first)
            fields = {"state": "queued", "attempts": max(0, attempt - 1), "next_at": now + LINE_FAULT_WAIT_S,
                      "brief": brief, "skip_reason": f"line problem: {error[:120]}"}
            refused = strikes >= LINE_FAULT_STRIKES and self._last_ok.get(cid, 0) > first
            if refused:
                fields.update(state="skipped", skip_reason=f"the line refuses this number: {error[:120]}")
            store.update_item(item_id, fields)
        if lock_token:                       # an uploaded contact has no CRM lock
            await crm.dial_unlock(cfg, phone, lock_token)
        alerts.alert("campaign_line", f"Campaign '{c.get('name', '')}' can't dial: the {c.get('line', '')} line "
                                      f"refused the call ({error[:160]}). Check the line in Calls → Telephony; "
                                      "nobody's attempts were used up.")

    async def _our_fault(self, cfg: Config, item_id: int, attempt: int, phone: str, lock_token: str,
                         error: str) -> bool:
        """Our side failed for a passing reason: put the item back to try again in a while,
        without using an attempt. After OUR_FAULT_RETRIES in a row it counts as an attempt
        (False), so a number that always fails can't loop for ever."""
        if not our_fault(error):
            return False
        with Store(cfg.db_path) as store:
            item = store.get_item(item_id)
            if item is None:
                return True
            brief = dict(item["brief"])
            faults = int(brief.get("our_faults") or 0) + 1
            if faults > OUR_FAULT_RETRIES:
                return False
            brief["our_faults"] = faults
            store.update_item(item_id, {"state": "retry_wait", "attempts": max(0, attempt - 1),
                                        "next_at": time.time() + OUR_FAULT_WAIT_S, "brief": brief,
                                        "skip_reason": f"our side: {error[:120]}"})
        if lock_token:
            try:
                await crm.dial_unlock(cfg, phone, lock_token)
            except Exception:  # noqa: BLE001 - the lock expires by itself
                pass
        _log.info("campaign item %s: our side failed (%s); trying again later", item_id, error[:120])
        return True

    # -- results ---------------------------------------------------------------------
    async def _dial_upload_item(self, cfg: Config, c: dict[str, Any], item: dict[str, Any], now: float) -> str:
        """An uploaded contact: no CRM at all (no lookup, no dial lock). The local do-not-call
        list and TPS still apply, and nobody is rung more than twice in a calendar day."""
        from xplogent.voip.service import is_test_number

        phone = item["phone"]
        v = cfg.voip or {}
        tz, _ = hours._zone(v, None)
        today = datetime.fromtimestamp(now, tz).replace(hour=0, minute=0, second=0, microsecond=0)
        if c.get("line") != "extension" and re.fullmatch(r"[0-9*#]{2,6}", phone or ""):
            return self._skip(cfg, item, "a short extension number: only dialled on the PBX extension line")
        with Store(cfg.db_path) as store:
            if store.is_dnc(phone):
                return self._skip(cfg, item, "do-not-call list")
            # A time the person asked for, or your own extension / saved test number: no daily limit.
            agreed = item.get("last_outcome") == "callback" or is_test_number(cfg, phone, c.get("line") or "")
            rung = max(store.item_dials_since(item["id"], today.timestamp()),
                       store.campaign_dials_to_number_since(phone, today.timestamp()))
            if not agreed and rung >= UPLOAD_DIALS_PER_DAY:
                tomorrow = today + timedelta(days=1)
                nxt = hours.next_allowed(v, None, tomorrow) or tomorrow
                store.update_item(item["id"], {"state": "retry_wait", "next_at": nxt.timestamp(),
                                               "skip_reason": f"rung {UPLOAD_DIALS_PER_DAY} times today: tomorrow"})
                return "held"
            if compliance.required(cfg, c.get("consent_basis") or "applied"):
                tps = await compliance.screen(cfg, store, [phone])
                if not tps["ok"]:
                    alerts.alert("tps_unreachable", f"TPS screening failed, so campaign '{c['name']}' is not "
                                                    f"dialling: {tps['error']}")
                    return self._defer(cfg, item, now, f"TPS check: {tps['error']}")
                if reg := compliance.registered(tps["results"].get(phone)):
                    return self._skip(cfg, item, f"registered with {reg.upper()}")
        p = policy(c)
        attempt = int(item["attempts"]) + 1
        brief = {**campaign_brief(c, item["brief"]), "campaign_item_id": item["id"], "attempt": attempt,
                 "final_attempt": attempt >= p["max_attempts"]}
        if not self._start_item(cfg, item["id"], attempt, brief):
            return "removed"
        self._dials[c["id"]].append(now)
        res = await self.service.dial(phone, cfg, via=c["line"], brief=brief)
        if res.get("ok"):
            self._last_ok[c["id"]] = time.time()
            return "dialled"
        if res.get("hours") or res.get("cost_cap"):           # a rule changed in between: not an attempt
            self._hold_for_rule(cfg, item["id"], attempt, res, now)
            return "held"
        if "do-not-call" in str(res.get("error")):
            return self._skip(cfg, item, "do-not-call list")
        if line_fault(str(res.get("error"))):
            await self._line_fault(cfg, c, item["id"], attempt, phone, "", str(res.get("error")))
            return "stop"
        if invalid_number(str(res.get("error"))):
            return self._skip(cfg, item, str(res.get("error")))
        if await self._our_fault(cfg, item["id"], attempt, phone, "", str(res.get("error"))):
            return "held"
        await self.record_unanswered(cfg, item["id"], str(res.get("error") or "dial failed"))
        return "failed"

    async def record_unanswered(self, cfg: Config, item_id: int, reason: str) -> None:
        """A dial that never became a conversation: log it as a call (so the CRM hears about
        the attempt), then move the item on."""
        with Store(cfg.db_path) as store:
            item = store.get_item(item_id)
            if item is None or item["state"] not in ("dialling", "in_call"):
                return
            campaign = store.get_campaign(item["campaign_id"]) or {}
        if line_fault(reason):           # reported after the dial was placed
            await self._line_fault(cfg, campaign, item_id, int(item["attempts"]), item["phone"],
                                   str(item["brief"].get("lock_token") or ""), reason)
            return
        if await self._our_fault(cfg, item_id, int(item["attempts"]), item["phone"],
                                 str(item["brief"].get("lock_token") or ""), reason):
            return
        call_id, outcome = log_unanswered_call(cfg, item["phone"], item["brief"], reason)
        await self.advance(cfg, item_id, outcome, call_id)

    async def advance(self, cfg: Config, item_id: int, outcome: str, call_id: int | None = None,
                      callback_at: str = "") -> None:
        """Move an item on after a call or attempt, and release the CRM dial lock."""
        v = cfg.voip or {}
        with Store(cfg.db_path) as store:
            item = store.get_item(item_id)
            if item is None:
                return
            c = store.get_campaign(item["campaign_id"]) or {}
            p = policy(c)
            attempts = int(item["attempts"])
            fields: dict[str, Any] = {"last_outcome": outcome, "last_call_id": call_id}
            brief = {k: v for k, v in item["brief"].items()        # it got through: start those counts again
                     if k not in ("our_faults", "line_faults", "line_fault_at", "callback_due")}
            if len(brief) != len(item["brief"]):
                fields["brief"] = brief
            if outcome == "callback" and callback_at:
                at = datetime.fromisoformat(callback_at)
                fields.update(state="retry_wait", next_at=at.timestamp(), attempts=max(0, attempts - 1),
                              brief={**brief, "callback_due": at.timestamp()})
            elif outcome in RETRY_OUTCOMES and attempts < p["max_attempts"]:
                gap = p["gaps_hours"][min(attempts - 1, len(p["gaps_hours"]) - 1)]
                after = datetime.now().astimezone() + timedelta(hours=gap)
                nxt = hours.next_allowed(v, None, after) or after
                fields.update(state="retry_wait", next_at=nxt.timestamp())
            else:
                fields.update(state="done")
            store.update_item(item_id, fields)
        if item["brief"].get("no_crm"):
            return                                            # an uploaded contact: no CRM lock to release
        try:
            await crm.dial_unlock(cfg, item["phone"], str(item["brief"].get("lock_token") or ""))
        except Exception:  # noqa: BLE001 - the lock expires by itself
            pass

    def call_finished(self, cfg: Config, brief: dict[str, Any], outcome: str, call_id: int,
                      callback_at: str = "") -> None:
        """From finalize_call (sync): move the campaign item on in the background."""
        item_id = brief.get("campaign_item_id")
        if not item_id:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self.advance(cfg, int(item_id), outcome, call_id, callback_at))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def call_started(self, cfg: Config, brief: dict[str, Any], call_id: int) -> None:
        if brief.get("campaign_item_id"):
            with Store(cfg.db_path) as store:
                store.update_item(int(brief["campaign_item_id"]), {"state": "in_call", "last_call_id": call_id})

    def not_answered(self, meta: dict[str, Any], reason: str) -> None:
        """A line reports that a dial rang out / was busy / failed after it was placed."""
        item_id = (meta.get("brief") or {}).get("campaign_item_id")
        if not item_id:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self.record_unanswered(load_config(), int(item_id), reason))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _settle_from_call(self, cfg: Config, item: dict[str, Any]) -> bool:
        """A stuck item whose call did happen moves on with that call's own result: never a made-up
        "no answer" (and another ring) for someone we have spoken to."""
        if item["state"] != "in_call" or not item.get("last_call_id"):
            return False
        with Store(cfg.db_path) as store:
            call = store.get_call(int(item["last_call_id"]))
            if call is None:
                return False
            outcome = str(call.get("outcome") or "")
            if call.get("status") == "active" or not outcome:       # answered, then lost: not a "no answer"
                outcome = "interrupted"
                store.end_call(call["id"], outcome=outcome, summary=call.get("summary") or "The call was cut off.")
        await self.advance(cfg, item["id"], outcome, call["id"])
        return True

    async def sweep_stale(self, cfg: Config, now: float) -> None:
        """Items stuck in dialling / in call with no live call (a carrier that never said)."""
        with Store(cfg.db_path) as store:
            stale = store.stale_items(now - 600)
        live = {(getattr(x.brain, "brief", None) or {}).get("campaign_item_id")
                for x in getattr(self.service, "active", {}).values()}
        for item in stale:
            if item["id"] in live:
                continue
            try:
                if await self._settle_from_call(cfg, item):
                    continue
                await self.record_unanswered(cfg, item["id"], "no answer (the line gave no result)")
            except Exception:  # noqa: BLE001 - one bad item must not leave the rest stuck
                _log.exception("stale campaign item %s could not be closed", item["id"])
