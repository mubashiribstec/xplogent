"""What must not depend on the model: plain requests in the caller's own words.

The model normally records these with its tools. A slow, failing or forgetful model must not
lose them: "take me off your list" is a legal request, and "put me through" is a lead.
"""

from __future__ import annotations

import re

# "Stop calling me." but not "stop calling me love".
_END = r"(?=\s*(?:$|[.,!?;]|please\b|again\b|any\s?more\b|at\s+all\b|on\s+this\b|every\b|all\s+the\s+time\b|and\b|thank|ok))"
_LIMITED = r"(?!\W*(?:until|till|before|after|while|when|if|unless|at|on|in|from|for|today|tonight|now|" \
           r"this|right|so|too|during|here|back|tomorrow|yet|just)\b)"
_OPT_OUT = re.compile(
    r"\b(?:"
    r"(?:take|get)\s+(?:me|us|my\s+(?:number|name|details))\s+off\s+(?:of\s+)?(?:your|the|this|that|any)\b"
    r"|(?:remove|delete)\s+(?:me|us|my\s+(?:number|name|details|data))\b(?=\s*(?:from|off|$|[.,!?]|please|now))"
    r"|(?:do\s+not|don'?t|never|please\s+don'?t)\s+(?:ever\s+)?(?:call|ring|phone|contact|bother)\s+"
    r"(?:me|us|this\s+number|here)\s+(?:ever\s+)?(?:again|any\s?more)" + _LIMITED +
    r"|never\s+(?:call|ring|phone|contact)\s+(?:me|us|this\s+number)" + _END +
    r"|stop\s+(?:calling|ringing|phoning|contacting|bothering)\s+(?:me|us|this\s+number)" + _END +
    r"|(?:put\s+me\s+on|add\s+me\s+to)\s+(?:your|the)\s+do[\s-]not[\s-]call"
    r"|(?:unsubscribe|opt)\s+(?:me|us)\s*(?:out)?"
    r")\b", re.I)

_PERSON = re.compile(
    r"\b(?:put|patch)\s+me\s+(?:straight\s+)?through\b"
    r"|\b(?:transfer|connect)\s+me\b"
    r"|\b(?:speak|talk)\s+(?:to|with)\s+(?:a|an|some|the|another|your|any)\s*(?:one|body)?\s*"
    r"(?:real\s+|actual\s+|live\s+)?(?:person|human|human\s+being|recruiter|consultant|colleague|manager|"
    r"someone|somebody|else)\b"
    r"|\b(?:speak|talk)\s+(?:to|with)\s+(?:someone|somebody)\b", re.I)
_NOT_PERSON = re.compile(r"\b(?:don'?t|do\s+not|no\s+need\s+to|rather\s+not|am\s+i|are\s+you|is\s+this)\b", re.I)

_CALL_BACK = re.compile(
    r"\b(?:call|ring|phone|give)\s+me\s+(?:a\s+(?:call|ring|bell)\s*)?(?:back|later|tomorrow|another|next|some\s*time|"
    r"in\s+(?:a|an|the|\w+)\s+\w+|on\s+\w+day|this\s+(?:afternoon|evening))\b"
    r"|\b(?:call|ring|phone)\s+(?:back|again)\s+(?:later|tomorrow|another|next|some\s*time|in|on|at)\b"
    r"|\bcan\s+you\s+(?:call|ring|phone)\s+(?:me\s+)?back\b", re.I)

# "I'll transfer you now": said by the agent. A question or a condition is an offer, not a promise.
_PROMISE = re.compile(
    r"\b(?:i'?ll|i\s+will|i'?m(?:\s+going\s+to)?|i\s+am(?:\s+going\s+to)?|let\s+me|we'?ll)\s+"
    r"(?:(?:just|now|quickly|then|go\s+ahead\s+and)\s+)*"
    r"(?:transfer(?:ring)?\s+you|connect(?:ing)?\s+you|put(?:ting)?\s+you\s+(?:straight\s+)?through)\b", re.I)
_OFFER = re.compile(r"\?|\b(?:if|once|when|unless|before|after|until|shall|would|could|can'?t|cannot|not|"
                    r"tomorrow|later|first)\b", re.I)


def _plain(text: str) -> str:
    return " ".join((text or "").replace("\u2019", "'").split())


def opted_out(text: str) -> bool:
    """"Take me off your list", "don't call me again": never for "don't call me before five"."""
    return bool(_OPT_OUT.search(_plain(text)))


def asks_for_person(text: str) -> bool:
    text = _plain(text)
    return any(_PERSON.search(part) and not _NOT_PERSON.search(part) for part in re.split(r"(?<=[.!?])\s+", text))


_THROUGH = re.compile(
    r"\b(?:put|patch)\s+me\s+(?:straight\s+)?through\b|\b(?:transfer|connect)\s+me\b"
    r"|\b(?:speak|talk)\s+(?:to|with)\s+(?:a|an)\s+(?:(?:real|actual|live)\s+(?:person|human)|human)\b", re.I)


def wants_through(text: str) -> bool:
    """"Put me through", "a real person, please": nothing to discuss. "Can I speak to someone about
    a job?" is not: the agent may well be able to help."""
    text = _plain(text)
    return any(_THROUGH.search(part) and not _NOT_PERSON.search(part)
               and not re.search(r"\b(?:if|before|later|tomorrow|another\s+time)\b", part, re.I)
               for part in re.split(r"(?<=[.!?])\s+", text))


def asks_for_callback(text: str) -> bool:
    text = _plain(text)
    return bool(_CALL_BACK.search(text)) and not re.search(r"\b(?:don'?t|do\s+not|never|stop)\b", text, re.I)


def promises_transfer(said: str, caller_text: str = "") -> bool:
    """The agent has said it is putting the caller through. Ending on a question ("…shall I?") is
    still an offer, unless the caller has just asked for exactly that."""
    said = _plain(said)
    sentences = re.split(r"(?<=[.!?])\s+", said)
    if not any(_PROMISE.search(s) and not _OFFER.search(s) for s in sentences):
        return False
    return not said.endswith("?") or asks_for_person(caller_text)


_INTERESTED = re.compile(
    r"\b(?:i'?d\s+(?:be|like\s+to)|i'?m|i\s+am|i\s+would\s+be|we'?re|very|definitely|quite|yes,?|yeah,?)\s+"
    r"(?:\w+\s+)?interested\b|\b(?:sounds?|that'?s)\s+(?:really\s+|very\s+)?(?:good|great|perfect|interesting)\b", re.I)


def sounds_interested(turns: list[str]) -> bool:
    """They said so themselves, and nothing after it took it back."""
    for text in reversed([_plain(t) for t in turns]):
        if re.search(r"\b(?:not|never|isn'?t|aren'?t|if)\b[^.!?]*\binterested\b|\bno\s+thanks?\b", text, re.I):
            return False
        if _INTERESTED.search(text):
            return True
    return False


_NOT_INTERESTED = re.compile(
    r"\b(?:i'?m|i\s+am|we'?re|really|no,?|thanks,?|just|sorry,?|definitely)?\s*not\s+(?:really\s+|at\s+all\s+)?"
    r"interested(?!\s+in\b)(?:\s*,?\s*(?:thanks?|thank\s+you|sorry|mate|at\s+all))*\s*(?=$|[.!,;])", re.I)
_WRONG_PERSON = re.compile(
    r"\b(?:wrong\s+(?:number|person)|(?:no\s*one|nobody|no\s+one)\s+(?:here\s+)?(?:called|named|by|of|with)\s+that"
    r"|(?:doesn'?t|don'?t|does\s+not)\s+live\s+here)\b", re.I)


def closing_words(turns: list[str]) -> str:
    """For a caller who hung up before the model recorded anything: "wrong_person" or
    "not_interested" when they plainly said so, else ""."""
    for text in reversed([_plain(t) for t in turns]):
        if _WRONG_PERSON.search(text):
            return "wrong_person"
        m = _NOT_INTERESTED.search(text)
        if m and not re.search(r"\b(?:but|unless|if|maybe)\b", text[m.end():], re.I):
            return "not_interested"
    return ""
