"""Global intents, checked on every caller turn whatever step the call is in (#17, ADR-0005).

Some requests must always work, however the LLM is doing: asking for a person, opting out of
calls, asking whether this is a machine, and an emergency. They are spotted here in code, from
the caller's words, so the runtime can act on them before the LLM replies (see `runtime.py`).

The phrase lists are English and common Hinglish. They aim to catch the plain ways of saying
each thing and to stay quiet otherwise: "no need for a person" is not a request for one, and
"is this the clinic?" is not asking if it is a robot.
"""

from __future__ import annotations

import re
from typing import Final, Literal

Intent = Literal["emergency", "opt_out", "human", "robot"]

# A refusal just before the request: "I don't want to speak to a person".
_NEGATED = re.compile(
    r"\b(?:don'?t|do not|no need to|no need for|not|never|without)\s+(?:\w+\s+){0,3}$",
    re.IGNORECASE,
)

_EMERGENCY = re.compile(
    r"\b(?:emergency|ambulance|can'?t breathe|cannot breathe|not breathing|chest pains?|"
    r"heart attack|stroke|unconscious|passed out|fainted|overdose|suicid\w*|kill myself|"
    r"(?:bleeding|blood)\s+(?:\w+\s+){0,4}(?:won'?t|will not|doesn'?t|does not|isn'?t|is not)"
    r"\s+stop(?:ping)?|bleeding (?:heavily|badly|a lot)|"
    r"saans nahi|behosh)\b",
    re.IGNORECASE,
)
_OPT_OUT = re.compile(
    r"\b(?:stop calling|stop ringing|don'?t call (?:me|us|this number)|do not call|"
    r"never call (?:me|us|this number)|take (?:me|my number|this number) off|"
    r"remove (?:me|my number|this number)|unsubscribe|opt(?: me)? out|"
    r"no more (?:calls|phone calls)|"
    r"(?:call|phone) (?:mat|na) kar\w*|dobara (?:call|phone) mat)\b",
    re.IGNORECASE,
)
_PERSON = (
    r"(?:real |actual |live )?(?:human|person|human being|receptionist|front desk|staff|manager|"
    r"operator|member of (?:the )?staff)"
)
_HUMAN = re.compile(
    # "talk to someone" asks for a person; "I need someone to look at my tooth" doesn't.
    r"\b(?:(?:speak|talk|chat)\s+(?:to|with)|connect me (?:to|with)|put me through to|"
    r"transfer me(?: to)?)\s+(?:a |an |the |some |your )?"
    rf"(?:someone|somebody|anyone|anybody|{_PERSON}|agent)\b"
    r"|\b(?:i want|i need|i'?d like|get me|can i (?:have|get)|give me)\s+"
    rf"(?:to (?:speak|talk) to )?(?:a |an |the |some |your )?{_PERSON}\b"
    rf"|\b(?:a |real |actual |live )?{_PERSON},? please\b"
    r"|\b(?:insaan|kisi (?:insaan )?se|aadmi se) baat\b",
    re.IGNORECASE,
)
_ROBOT = re.compile(
    r"\b(?:are you|is this|am i (?:talking|speaking) (?:to|with)|is that|you'?re)\s+"
    r"(?:a |an |just a |actually a |even a )?(?:real |actual )?"
    r"(?:robot|bot|machine|computer|ai|a\.i\.|recording|recorded|automated|human|person|"
    r"real person|live person)\b"
    r"|\bkya (?:aap|ye|yeh) (?:robot|machine|computer|insaan)\b",
    re.IGNORECASE,
)

# The most urgent first: an emergency outranks everything, and "stop calling me, I want a
# person" is an opt-out.
_ORDER: Final[tuple[tuple[Intent, re.Pattern[str]], ...]] = (
    ("emergency", _EMERGENCY),
    ("opt_out", _OPT_OUT),
    ("human", _HUMAN),
    ("robot", _ROBOT),
)


def detect(text: str) -> Intent | None:
    """The global intent in a caller turn, if any."""
    for intent, pattern in _ORDER:
        for m in pattern.finditer(text):
            if intent == "robot" and not _asked(text, m.end()):
                continue  # "you're a person who…" or a statement, not the question
            if intent in ("human", "opt_out") and _NEGATED.search(text[: m.start()]):
                continue
            return intent
    return None


def _asked(text: str, end: int) -> bool:
    """A robot question is a question: a "?" before the next sentence, or the end of the turn
    (speech-to-text often drops the question mark)."""
    rest = text[end:]
    stop = re.search(r"[.!?]", rest)
    return stop is None or stop.group() == "?"


# What the agent says, in code, so it is always said.
ROBOT_SAY = "Yes, I'm an AI assistant, not a person."
ROBOT_NOTE = (
    "The caller asked whether they are talking to a machine, and has just been told: "
    f'"{ROBOT_SAY}" Don\'t repeat it or claim to be human. Offer to connect them to a person '
    "if they would prefer, otherwise carry on helping."
)
HUMAN_SAY = "Of course, let me get someone from the team for you."
HUMAN_NONE = (
    "The caller asked for a person, and there is no one to transfer to on this line. Say so "
    "honestly, and offer to take a message so someone can call them back."
)
OPT_OUT_SAY = (
    "Understood. I've made a note that you don't want any more calls from us. "
    "Sorry for the trouble, goodbye."
)

# Emergency numbers by the country in the agent's language tag (en-IN, hi-IN, en-US...).
EMERGENCY_NUMBERS: Final[dict[str, str]] = {
    "IN": "112",
    "US": "911",
    "CA": "911",
    "GB": "999",
    "AU": "000",
    "NZ": "111",
    "SG": "995",
    "AE": "999",
}


def emergency_say(language: str) -> str:
    country = language.rsplit("-", 1)[-1].upper() if "-" in language else ""
    number = EMERGENCY_NUMBERS.get(country) or "your local emergency number"
    return (
        f"That sounds urgent. If anyone is in danger right now, please hang up and call {number}."
    )
