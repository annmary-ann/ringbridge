"""Guardrails the runtime enforces in code, whatever the LLM does (ADR-0005, #17).

`confirm_before: TOOL` on a node: the tool does not run until the details were read back to the
caller and the caller's answer was a clear yes. A prompt line alone isn't enough: small models
book the moment the caller picks a time. A guarded call runs when either

- the agent's last turn was a question that read the action back (for a booking: it names the
  time being booked) and the caller's answer was a yes; or
- it was held: the tool returned a read-back for the agent to say, the agent said it, and the
  caller said yes to it.

Only a plain yes counts (`classify`): "sure... actually, wait" is not one. Each yes allows one
call. A held call that the caller says yes to is run by the runtime itself, before the LLM's
next reply (`GraphRuntime.run_confirmed`): small models often say "you're booked" instead of
calling the tool again.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any, Literal
from zoneinfo import ZoneInfo

from ringbridge_agent.graph import speech

Answer = Literal["yes", "no", "unclear"]

# Anything that hedges, refuses or asks for something else: the caller has not said yes. Not
# "cancel" or "change": "yes, cancel it" agrees to a cancellation.
_NOT_YES = re.compile(
    r"\b(no|nope|nah|not|don'?t|do not|never ?mind|wait|hold on|hang on|"
    r"one (sec|second|minute)|actually|instead|rather|different|wrong|but|hmm+|umm*|"
    r"let me (think|check)|nahi|nahin|mat|ruko|ek minute)\b",
    re.IGNORECASE,
)
# Said in passing, not as an answer: removed before looking for a "no".
_HARMLESS = re.compile(
    r"\b(no problem|no worries|no changes?|nothing (else|to change)|not a problem)\b",
    re.IGNORECASE,
)
_YES = re.compile(
    r"\b(yes|yeah|yea|yep|yup|ya|sure|ok|okay|okey|alright|all right|correct|right|exactly|"
    r"perfect|fine|great|good|go ahead|please do|do it|book it|confirm(ed)?|absolutely|"
    r"definitely|of course|that'?s it|haan?|haa|ji|theek hai|thik hai|sahi|bilkul|kar do|"
    r"ho jaye)\b",
    re.IGNORECASE,
)


def classify(text: str) -> Answer:
    """Does this caller turn agree to what was read back? Only a plain yes counts."""
    cleaned = _HARMLESS.sub(" ", text)
    if _NOT_YES.search(cleaned):
        return "no"
    if _YES.search(cleaned):
        return "yes"
    return "unclear"


# The arguments that decide what happens: booking 9 am read back, then called for 10 am, needs a
# new read-back. Other arguments (a service, notes) may be filled in on the second call.
KEY_ARGS: dict[str, tuple[str, ...]] = {
    "calendar.book": ("date", "time"),
    "calendar.reschedule": ("new_date", "new_time"),
    "calendar.cancel": ("current_date",),
    "message.send": ("channel", "to", "body"),
}


def _norm(value: Any) -> str:
    text = re.sub(r"\s+", " ", str(value).strip().lower())
    if re.fullmatch(r"\d{1,2}:\d{2}", text):  # 9:00 and 09:00 are the same time
        text = text.zfill(5)
    return text


def key_of(tool: str, args: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    names = KEY_ARGS.get(tool) or tuple(sorted(args))
    return tuple((n, _norm(args[n])) for n in names if args.get(n) not in (None, ""))


@dataclass
class _Pending:
    tool: str
    args: dict[str, Any]
    key: tuple[tuple[str, str], ...]
    answer: Answer | None = None
    heard: str = ""


@dataclass
class _Done:
    tool: str
    key: tuple[tuple[str, str], ...]
    say: str


class ConfirmGate:
    """Holds guarded tool calls until the caller has said yes to the read-back."""

    def __init__(self, readback: Callable[[str, Mapping[str, Any]], str]) -> None:
        self.readback = readback
        self.pending: _Pending | None = None  # a held call, waiting for the caller's yes
        self.done: _Done | None = None  # a held call the runtime ran this turn
        self.agent_last = ""  # the agent's last turn
        self.answer: Answer | None = None  # the caller's answer to it, so far

    def agent_said(self, text: str) -> None:
        if text.strip():
            self.agent_last = text.strip()
            self.answer = None

    def caller_said(self, text: str) -> None:
        """Every caller turn. The latest answer counts: "yes" then "wait, no" is a no. A yes to
        a held call counts only if the agent's turn before it read that call back."""
        if not text.strip():
            return
        self.done = None
        heard = classify(text)
        if self.agent_last:
            self.answer = heard
        if (p := self.pending) is not None:
            p.answer = heard if read_back_in(self.agent_last, p.tool, p.args) else "unclear"
            p.heard = text.strip()

    def take_confirmed(self) -> tuple[str, dict[str, Any]] | None:
        """The held call the caller has just said yes to, for the runtime to run, once."""
        p = self.pending
        if p is None or p.answer != "yes":
            return None
        self.pending = None
        self.answer = None
        return p.tool, p.args

    def ran(self, tool: str, args: Mapping[str, Any], say: str) -> None:
        self.done = _Done(tool, key_of(tool, args), say)

    def already(self, tool: str, args: Mapping[str, Any]) -> str | None:
        """The LLM calls a held tool again after the runtime ran it on the caller's yes."""
        d = self.done
        if d is None or d.tool != tool or d.key != key_of(tool, args):
            return None
        return f"Already done when the caller said yes: {d.say} Don't call {tool} again for this."

    def check(self, tool: str, args: Mapping[str, Any], guarded: set[str]) -> str | None:
        """None: run the tool. Otherwise the tool doesn't run; this is what to tell the LLM."""
        if tool not in guarded:
            return None
        if self.answer == "yes" and read_back_in(self.agent_last, tool, args):
            self.answer = None  # one yes, one call
            self.pending = None
            return None
        key = key_of(tool, args)
        p = self.pending
        if p is not None and p.tool == tool and p.key == key:
            if p.answer is None:
                return (
                    f"Not done: {tool} is waiting for the caller's answer to the read-back. Ask "
                    "them; it will be done as soon as they clearly say yes."
                )
            self.pending = _Pending(tool, dict(args), key)  # ask again
            return (
                f'Not done: the caller did not clearly say yes (they said: "{p.heard}"). Read it '
                f'back again: "{self.readback(tool, args)}" and ask if that is right. If they '
                "want something different, change the details first."
            )
        self.pending = _Pending(tool, dict(args), key)
        return (
            f"Not done yet: {tool} needs the caller's yes first. Read this back and ask if it is "
            f'right: "{self.readback(tool, args)}". When they clearly say yes, it will be done '
            "and you will get the result; don't say it is done before then."
        )


# ---------------------------------------------------------------- read-backs

_HOURS = [
    "twelve",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
]

_MINUTE_WORDS = {15: "fifteen", 30: "thirty", 45: "forty[- ]five"}


def mentions_time(text: str, t: time) -> bool:
    """Does the agent's turn name this time: `10:30`, `10.30 am`, `half past ten`, `9 am`, ..."""
    h12 = t.hour % 12 or 12
    word = _HOURS[h12 % 12]
    if t.minute:
        said = [
            rf"\b0?{h12}[:.]{t.minute:02d}\b",
            rf"\b{word}[- ]{_MINUTE_WORDS.get(t.minute, '#')}\b",
        ]
        if t.minute == 30:
            said.append(rf"\bhalf past {word}\b")
        if t.minute == 15:
            said.append(rf"\bquarter past {word}\b")
        if t.minute == 45:
            said.append(rf"\bquarter to {_HOURS[(h12 + 1) % 12]}\b")
    else:
        said = [
            rf"\b0?{h12}(?:[:.]00)?\s*(?:am|pm|a\.m\.|p\.m\.|o'?clock)",
            rf"\b0?{h12}[:.]00\b",
            rf"\b{word}\s*(?:am|pm|o'?clock|in the (?:morning|afternoon|evening))",
            rf"\b{h12}\s+(?:in the (?:morning|afternoon|evening))",
        ]
    said.append(rf"\b{t:%H}:{t:%M}\b")
    return any(re.search(p, text, re.IGNORECASE) for p in said)


_CLOCK = re.compile(
    r"\b(\d{1,2})(?:[:.](\d{2}))?\s*(?:am|pm|a\.m\.|p\.m\.)|\b(\d{1,2})[:.](\d{2})\b", re.I
)
_CHOICE = re.compile(r"\b(which|what time|choose|pick|prefer)\b", re.I)


def _times_named(text: str) -> set[tuple[int, int]]:
    named = set()
    for m in _CLOCK.finditer(text):
        hour, minute = (m[1], m[2]) if m[1] else (m[3], m[4])
        named.add((int(hour) % 12, int(minute or 0)))
    return named


def read_back_in(agent_turn: str, tool: str, args: Mapping[str, Any]) -> bool:
    """Was the agent's turn a question that read this action back? It needn't be word for word,
    but a booking or move must name its time, and only that time: "5 pm or 5:30 pm, which would
    you like?" offers a choice, and "5 pm, fine" picks one; neither confirms a booking. A move
    may also name the time it moves from ("from 10 am to 12 pm")."""
    if "?" not in agent_turn:
        return False
    if tool in ("calendar.book", "calendar.reschedule"):
        t = _time(args.get("time" if tool == "calendar.book" else "new_time"))
        if t is None or not mentions_time(agent_turn, t) or _CHOICE.search(agent_turn):
            return False
        others = _times_named(agent_turn) - {(t.hour % 12, t.minute)}
        if tool == "calendar.reschedule" and len(others) == 1:
            return re.search(r"\bfrom\b", agent_turn, re.IGNORECASE) is not None
        return not others
    if tool == "calendar.cancel":
        return re.search(r"\bcancel", agent_turn, re.IGNORECASE) is not None
    if tool == "message.send":
        return re.search(r"\b(send|text|messag|whatsapp|e-?mail)", agent_turn, re.I) is not None
    return True  # no read-back known for this tool: a question is the best we can check


def _date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def _time(value: Any) -> time | None:
    try:
        return time.fromisoformat(_norm(value))
    except ValueError:
        return None


def readback(tz: ZoneInfo, now: Callable[[], datetime]) -> Callable[[str, Mapping[str, Any]], str]:
    """What the agent reads back before each guarded tool, in words."""

    def when(day_value: Any, time_value: Any) -> str:
        d, t = _date(day_value), _time(time_value)
        if d is None:
            return f"{day_value} at {time_value}"
        if t is None:
            return speech.day(d, now().astimezone(tz).date())
        return speech.when(datetime.combine(d, t, tzinfo=tz), tz, now())

    def on_day(value: Any) -> str:
        d = _date(value)
        return speech.day(d, now().astimezone(tz).date()) if d else str(value)

    def say(tool: str, a: Mapping[str, Any]) -> str:
        if tool == "calendar.book":
            what = a.get("service") or "an appointment"
            who = f"{a['name']}, " if a.get("name") else ""
            return f"{who}{what}, {when(a.get('date'), a.get('time'))}"
        if tool == "calendar.reschedule":
            old = f" from {on_day(a['current_date'])}" if a.get("current_date") else ""
            return f"move the appointment{old} to {when(a.get('new_date'), a.get('new_time'))}"
        if tool == "calendar.cancel":
            old = f" on {on_day(a['current_date'])}" if a.get("current_date") else ""
            return f"cancel the appointment{old}"
        if tool == "message.send":
            to = f" to {a['to']}" if a.get("to") else " to this number"
            by = f" by {a['channel']}" if a.get("channel") else ""
            return f"send a message{by}{to}: {a.get('body', '')}"
        details = ", ".join(f"{k} {v}" for k, v in a.items() if v not in (None, ""))
        return f"{tool}: {details}" if details else tool

    return say
