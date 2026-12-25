"""The announced transfer: whoever picks up hears who is calling, and why, before they are connected.

The phone line rings the employee, ring group or queue on a second call. When somebody picks up
they hear one line ("Call from Sarah Khan, interested in the Nurse job at Leeds.") and the caller
is connected: no key to press. This module holds what is said; the SIP side is in
``telephony/sip.py``.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import Any

from xplogent.voip.audio import Resampler, pcm16_to_mulaw
from xplogent.voip.caller_says import sounds_interested

PICKUP_PAUSE_S = 0.6                     # the handset is on its way to their ear
QUEUE_ANSWER_S = 2.5                     # answered sooner than this without ringing: a queue, not a person
QUEUE_REPEAT_S = 3.0
COMPANY_FIRST_S, COMPANY_EVERY_S = 10.0, 14.0
COMPANY_LINES = ("Thanks for holding. I'm just telling my colleague what it's about.",
                 "Thank you for waiting. It'll only be a moment longer.")
# Reasons written by Xplogent itself, not worth reading out.
_OWN_REASONS = ("they asked:", "transferred from the dashboard", "the agent said")


def settings(v: dict[str, Any]) -> dict[str, Any]:
    t = v.get("transfer") or {}

    def num(key: str, default: float, low: float, high: float) -> float:
        try:
            return min(high, max(low, float(t.get(key, default))))
        except (TypeError, ValueError):
            return default
    return {"announce": bool(t.get("announce", True)), "ring_s": num("ring_s", 30, 5, 120)}


def _clean(text: Any, limit: int = 140) -> str:
    """One spoken phrase: no markup, quotes or line breaks from the model or the CRM."""
    text = " ".join(re.sub(r"[<>\[\]{}«»“”\"*_#|]", " ", str(text or "")).split())
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0]


def who(brain: Any) -> str:
    """The caller's name as far as we know it, or ""."""
    brief = getattr(brain, "brief", None) or {}
    cand = brief.get("candidate") or {}
    given = getattr(getattr(brain, "fields", None), "values", None) or {}
    for name in (cand.get("name"), (getattr(brain, "contact", None) or {}).get("name"), given.get("caller_name"),
                 given.get("candidate_name"), cand.get("first_name"), getattr(brain, "known_name", "")):
        if name := _clean(name, 60):
            return name
    return ""


def briefing(brain: Any, said: list[str]) -> str:
    """The one line the employee hears. ``said``: the caller's own words so far."""
    st, brief = brain.state, getattr(brain, "brief", None) or {}
    sale = brief.get("sale") or {}
    job = _clean(sale.get("job_title") or sale.get("title"), 60)
    if job:
        job = f"the {job}" if re.search(r"\b(?:job|role|position)$", job, re.I) else f"the {job} job"
        if place := _clean(sale.get("site_name"), 40):
            job += f" at {place}"
        elif place := _clean(sale.get("postcode_district"), 10):
            job += f" in {place}"
    elif brief.get("campaign_name"):
        job = _clean(brief["campaign_name"], 60)
    caller = who(brain) or "someone"
    if st.outcome == "interested" or sounds_interested(said):
        return f"Call from {caller}, interested{f' in {job}' if job else ''}."
    reason = _clean(getattr(st, "transfer_reason", ""), 100).rstrip(".")
    if reason and not reason.lower().startswith(_OWN_REASONS):
        return f"Call from {caller}. {reason[0].upper()}{reason[1:]}."
    return f"Call from {caller}, about {job}." if job else f"Call from {caller}, who asked for a person."


async def speech(tts: Any, text: str) -> bytes:
    """``text`` as phone audio (8 kHz μ-law), ready before the employee picks up."""
    rs, out = Resampler(tts.sample_rate, 8000), bytearray()
    async for pcm in tts.synthesize(text):
        out += pcm16_to_mulaw(rs.feed(pcm))
    if not out:
        raise RuntimeError("the voice returned no audio")
    return bytes(out)


async def keep_company(session: Any, picked_up: Callable[[], bool]) -> None:
    """The caller waits meanwhile: a word now and then, so the line never seems dead."""
    await asyncio.sleep(COMPANY_FIRST_S)
    n = 0
    while session.transfer_pending and not session.finished.is_set():
        if not session.vad.in_speech and not picked_up():      # else it would be cut off
            line = COMPANY_LINES[min(n, len(COMPANY_LINES) - 1)]
            n += 1
            session._record("agent", line)
            await session._say(line)
        await asyncio.sleep(COMPANY_EVERY_S)
