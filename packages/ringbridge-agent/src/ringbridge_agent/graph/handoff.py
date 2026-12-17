"""Handing a call to a person (#26): warm with a spoken brief, cold by SIP REFER, and the way
back when nobody takes it.

The runtime decides what happens (`GraphRuntime.transfer`): whether the team is in, which mode,
what the caller and the person hear, and what follows a transfer that didn't connect. A
`Handoff` does the telephony: `ringbridge_agent.transfer.LiveKitHandoff` in a phone call,
`ScriptedHandoff` in tests and simulations, `NoHandoff` where there's no phone line to transfer
(a browser call).

Everything said here is fixed text, not LLM output: the person taking the call hears facts the
caller gave, and the yes or no that connects them is read without an LLM, so a voicemail
greeting can't connect a caller to a voicemail box.
"""

# ruff: noqa: ARG002 - the Handoff protocol fixes the signatures
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

from ringbridge_core.connectors.hours import DAYS, OpeningHours
from ringbridge_core.events import HandoffOutcome

HOLD_SAY = "Please stay on the line while I connect you."
COLD_SAY = "I'm transferring you now. Please stay on the line."
NOT_REACHED_SAY = "I'm sorry, nobody from the team could take your call right now."
FAILED_SAY = "I'm sorry, I couldn't connect you right now."
TAKE_MESSAGE_SAY = (
    "I can take a message, and someone will call you back. What would you like me to pass on?"
)
CALL_BACK_SAY = "Someone will call you back as soon as possible. Thank you for calling."
MESSAGE_SAVED_SAY = (
    "Thank you. I've passed your message on, and someone will call you back. Goodbye."
)
ASK_AGAIN_SAY = "Shall I put the caller through? Please say yes or no."
CONNECTING_SAY = "Thank you, connecting you now."
DECLINED_SAY = "No problem, I'll take a message instead. Goodbye."


@dataclass(frozen=True)
class Result:
    outcome: HandoffOutcome
    detail: str | None = None


class Handoff(Protocol):
    async def warm(self, to: str, brief: str, ring_timeout_s: int) -> Result:
        """Put the caller on hold, call `to`, say `brief` to whoever answers, and connect the
        two if they say yes. The agent leaves a call that connected."""
        ...

    async def cold(self, to: str) -> Result:
        """Transfer the caller's line to `to` (SIP REFER). The agent leaves at once."""
        ...


class NoHandoff:
    """No phone line on this call (a browser call), so nothing to transfer."""

    async def warm(self, to: str, brief: str, ring_timeout_s: int) -> Result:
        return Result("failed", "this call has no phone line to transfer")

    async def cold(self, to: str) -> Result:
        return Result("failed", "this call has no phone line to transfer")


@dataclass
class ScriptedHandoff:
    """Answers every transfer with `outcome`, and remembers what was asked."""

    outcome: HandoffOutcome = "connected"
    calls: list[tuple[str, str, str]] = field(default_factory=list)  # (mode, to, brief)

    async def warm(self, to: str, brief: str, ring_timeout_s: int) -> Result:
        self.calls.append(("warm", to, brief))
        return Result(self.outcome)

    async def cold(self, to: str) -> Result:
        self.calls.append(("cold", to, ""))
        # Nobody is asked first in a cold transfer, so it can't be declined.
        return Result("failed" if self.outcome == "declined" else self.outcome)


# ------------------------------------------------------------------ the brief


def brief_text(
    *,
    caller: str | None,
    details: Mapping[str, Any],
    reason: str | None,
    said: list[str],
) -> str:
    """What the person hears before taking the call: who is calling, why, and what they said."""
    who = "I have a caller on the line"
    if name := details.get("name"):
        who += f", {name}"
    if caller:
        who += f", calling from {spoken_number(caller)}"
    parts = [f"Hello, this is the AI assistant. {who}."]
    if why := _why(reason):
        parts.append(why)
    rest = {k: v for k, v in details.items() if k != "name" and v not in (None, "")}
    if rest:
        told = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in rest.items())
        parts.append(f"They told me: {told}.")
    if said:
        words = " ".join(said[-2:]).strip()
        if len(words) > 300:
            words = words[:297].rsplit(" ", 1)[0] + "..."
        end = "" if words.endswith((".", "?", "!")) else "."
        parts.append(f'In their words: "{words}{end}"')
    parts.append("Say yes to take the call, or no if you can't.")
    return " ".join(parts)


def _why(reason: str | None) -> str | None:
    if not reason:
        return None
    if reason == "caller: emergency":
        return "It sounds urgent."
    if reason == "caller: human":
        return "They asked to speak to a person."
    if reason == "max_turns":
        return "I couldn't sort out what they need."
    return f"The reason: {reason}."


def spoken_number(number: str) -> str:
    """A phone number as digits a voice reads one by one: '+919855556666' -> '9 8 5 5 5, ...'."""
    digits = re.sub(r"\D", "", number)[-10:]
    if len(digits) < 6:
        return " ".join(digits)
    head, tail = digits[: len(digits) - 5], digits[-5:]
    return f"{' '.join(head)}, {' '.join(tail)}"


# ------------------------------------------------------------------ yes or no

_YES = re.compile(
    r"\b(yes|yeah|yep|yup|sure|ok|okay|alright|all right|go ahead|put (?:them|him|her|it) "
    r"through|connect|of course|fine|haan|ha|ji|theek hai|sari|shari)\b",
    re.IGNORECASE,
)
_NO = re.compile(
    r"\b(no|nope|not now|can'?t|cannot|busy|later|decline|call (?:them )?back|nahi|nahin|"
    r"illa|venda)\b",
    re.IGNORECASE,
)


def answer_of(text: str) -> bool | None:
    """True for a yes, False for a no, None when it's neither (or both: 'no, wait, yes')."""
    yes, no = bool(_YES.search(text)), bool(_NO.search(text))
    if yes == no:
        return None
    return yes


# ------------------------------------------------------------------ hours


def open_now(hours: OpeningHours, now: datetime) -> bool:
    return hours.is_open(now, now + timedelta(minutes=1))


def next_opening(hours: OpeningHours, now: datetime) -> str | None:
    """When the team is next in, said the way a receptionist would: 'tomorrow at 9:00'."""
    local = now.astimezone(hours.tz)
    for lo, _ in hours.windows(now, now + timedelta(days=8)):
        if lo <= now:
            continue
        at = lo.astimezone(hours.tz)
        clock = f"{at.hour}:{at.minute:02d}"
        days = (at.date() - local.date()).days
        if days == 0:
            return f"today at {clock}"
        if days == 1:
            return f"tomorrow at {clock}"
        return f"on {_DAY_NAMES[DAYS[at.weekday()]]} at {clock}"
    return None


_DAY_NAMES = {
    "mon": "Monday",
    "tue": "Tuesday",
    "wed": "Wednesday",
    "thu": "Thursday",
    "fri": "Friday",
    "sat": "Saturday",
    "sun": "Sunday",
}


def after_hours_say(when: str | None) -> str:
    if when:
        return f"The team isn't in right now; they're back {when}."
    return "The team isn't in right now."
