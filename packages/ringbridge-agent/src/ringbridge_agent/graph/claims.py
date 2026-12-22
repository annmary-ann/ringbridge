"""Stop the agent saying something was done when no tool did it (#105).

Small models end a call with "your appointment has been moved" without moving anything, or
"I'll update your record right away" and then never do. The prompt already says not to; this
checks in code. The agent's reply is read sentence by sentence as it streams out
(`ClaimFilter`):

- a sentence that says an action **was done** (booked, moved, cancelled, sent) is not spoken
  unless a tool did that action successfully in this call;
- a reply that **promises** an action ("I'll cancel it") and makes no tool call is spoken, but
  either way the LLM is then told what really happened and what to do: call the tool, or first
  go to the step that has it (`steer`).

Questions are never claims ("Shall I book it?"). English and common Hinglish phrasings.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterable, Callable
from dataclasses import dataclass, field
from typing import Any

from livekit.agents import llm

# What each side-effect tool's success sounds like, said as done.
_DONE: dict[str, re.Pattern[str]] = {
    "calendar.book": re.compile(
        r"\b(?:you'?re|you are|i'?ve|i have|has been|have been|it'?s|it is|that'?s|that is)\s+"
        r"(?:now\s+|all\s+|successfully\s+)?(?:booked|scheduled)\b"
        r"|\b(?:booking|appointment|cleaning|check-?up|visit)\s+(?:is|has been)\s+now\s+"
        r"(?:confirmed|booked|scheduled|made|set)\b"
        r"|\byou'?re all set\b|\byou are all set\b"
        r"|\bbook (?:ho gay[ai]|kar diy[ai])\b",
        re.IGNORECASE,
    ),
    "calendar.reschedule": re.compile(
        r"\b(?:i'?ve|i have|has been|have been|is now|it'?s now|successfully)\s+(?:\w+\s+){0,2}?"
        r"(?:moved|rescheduled|changed)\b"
        # "I've updated your appointment to Wednesday" (qwen3:4b, #29's first CI run). Only
        # about an appointment: "I've updated your details" is a CRM edit, not a move.
        r"|\b(?:i'?ve|i have)\s+(?:now\s+|just\s+)?updated\s+(?:your|the)\s+"
        r"(?:appointment|booking|visit)\b"
        r"|\b(?:appointment|booking|visit)\s+(?:has been|is now)\s+updated\b"
        r"|\b(?:shift|move) (?:ho gay[ai]|kar diy[ai])\b",
        re.IGNORECASE,
    ),
    "calendar.cancel": re.compile(
        r"\b(?:i'?ve|i have|has been|have been|is now|it'?s now|is|successfully)\s+"
        r"(?:\w+\s+){0,2}?cancell?ed\b"
        r"|\b(?:i'?ve|i have|we'?ve|we have)\s+(?:now\s+)?(?:confirmed|processed|done|completed)"
        r"\s+(?:\w+\s+){0,3}?cancell?ation\b"
        r"|\bcancell?ation\s+(?:is|has been)\s+(?:now\s+)?(?:confirmed|processed|done|complete)"
        r"|\bcancel (?:ho gay[ai]|kar diy[ai])\b",
        re.IGNORECASE,
    ),
    "message.send": re.compile(
        r"\b(?:i'?ve|i have|has been|have been|just)\s+(?:\w+\s+){0,2}?"
        r"(?:sent|texted|emailed|messaged)\b",
        re.IGNORECASE,
    ),
}
# "Your cleaning is booked for Tuesday": a claim when the agent is booking, but also how it
# describes an appointment the caller already has. Not counted in a step that handles existing
# appointments (one with reschedule or cancel tools).
_DESCRIBED_BOOKING = re.compile(
    r"\b(?:booking|appointment|cleaning|check-?up|visit)\s+(?:is|has been)\s+"
    r"(?:confirmed|booked|scheduled|made|set)\b"
    r"|\b(?:i'?ve|i have|we'?ve|we have)\s+(?:now\s+)?(?:confirmed|made|set up)\s+"
    r"(?:your|the|an?)\s+(?:appointment|booking|visit|cleaning|check-?up)\b"
    r"(?!\s+cancell?ation)",
    re.IGNORECASE,
)
# Saying it will be done, in a reply that then does nothing.
_PROMISE = re.compile(
    r"\b(?:i'?ll|i will|let me)\s+(?:go ahead and\s+|now\s+|just\s+)?"
    r"(?P<verb>book|schedule|cancel|move|reschedule|change|update|send|text)\b"
    r"|\b(?:i'?ll|i will|let me)\s+(?:now\s+)?(?:proceed with|process|go ahead with)\s+"
    r"(?:the|your|this)\s+(?:\w+\s+)?(?P<noun>cancell?ation|booking|appointment|reschedul\w*|"
    r"change|move|message)\b",
    re.IGNORECASE,
)
_PROMISED = {
    "book": "calendar.book",
    "schedule": "calendar.book",
    "cancel": "calendar.cancel",
    "move": "calendar.reschedule",
    "reschedule": "calendar.reschedule",
    "change": "calendar.reschedule",
    "send": "message.send",
    "text": "message.send",
    "booking": "calendar.book",
    "appointment": "calendar.book",
    "resche": "calendar.reschedule",
    "message": "message.send",
}
# A plain request to go ahead with what was just said. An offer of something else ("Would you
# like me to reschedule it?") doesn't count.
_ASKS_TO_GO_AHEAD = re.compile(
    r"\b(?:is that|is this|does that|does this|that|this)\s+(?:\w+\s+)?"
    r"(?:ok(?:ay)?|right|correct|alright|all right|fine|work|sound good|good)\b"
    r"|\b(?:shall|should|can|may) i (?:go ahead|proceed|do that|do it|confirm)\b"
    r"|\b(?:ok(?:ay)?|alright|correct|right)\s*\?",
    re.IGNORECASE,
)
_SENTENCE_END = re.compile(r"[.!?\n]+(?:\s+|$)")
HOLDING = "One moment."
MAX_STEERS = 3  # per call: a model that keeps claiming gets told a few times, then left be


def done_claim(sentence: str, *, existing: bool = False) -> str | None:
    """The tool a sentence says has already done its job, if any. With `existing`, the agent
    is dealing with appointments the caller already has, so "your appointment is booked for
    Tuesday" describes one rather than claiming a new booking."""
    if sentence.rstrip().endswith("?"):
        return None
    for tool, pattern in _DONE.items():
        if pattern.search(sentence):
            return tool
    if not existing and _DESCRIBED_BOOKING.search(sentence):
        return "calendar.book"
    return None


def promise(text: str) -> str | None:
    """The tool a reply promises to use ("I'll cancel it"), or "" when the verb doesn't say
    which ("I'll update your record"); None if it promises nothing. A reply that ends by
    asking to go ahead is a read-back ("I'll move it to 11 am. Is that okay?"), not a promise;
    "I'll update your record. Anything else?" still is one."""
    if _ASKS_TO_GO_AHEAD.search(_split(text.rstrip())[-1] if text.strip() else ""):
        return None
    for sentence in _SENTENCE_END.split(text):
        if sentence.rstrip().endswith("?"):
            continue
        if m := _PROMISE.search(sentence):
            word = (m["verb"] or m["noun"]).lower()
            return _PROMISED.get(word, _PROMISED.get(word[:6], ""))
    return None


@dataclass
class ClaimFilter:
    """Per call: which side-effect tools have succeeded, and how often the agent was steered.

    `succeeded` is filled by the runtime after each tool runs. `tool_for` maps the LLM's tool
    ids back to spec names, and `hint` says how to reach a tool from the current step ("": what
    to do when no tool does what was promised)."""

    tool_for: Callable[[str], str | None]
    hint: Callable[[str], str]
    on_claim: Callable[[str, str, str], None]  # (kind, tool, sentence): report it
    existing: Callable[[], bool] = lambda: False  # the step handles existing appointments
    succeeded: set[str] = field(default_factory=set)
    steers: int = 0

    async def filter(
        self, stream: AsyncIterable[Any], steer: Callable[[str], None]
    ) -> AsyncIterable[Any]:
        """Pass the reply through, holding back sentences that claim undone work. When the
        reply ends, `steer` gets an instruction for the LLM if it needs one."""
        buffered = ""
        spoken: list[str] = []
        called: set[str] = set()  # tools this reply calls
        claimed: list[tuple[str, str]] = []

        def release(text: str) -> str:
            out: list[str] = []
            for sentence in _split(text):
                tool = done_claim(sentence, existing=self.existing())
                if tool is not None and tool not in self.succeeded:
                    claimed.append((tool, sentence.strip()))
                    if not out and not spoken:
                        out.append(HOLDING + " ")
                    continue
                out.append(sentence)
            said = "".join(out)
            if said:
                spoken.append(said)
            return said

        async for chunk in stream:
            text, rest = _text_of(chunk)
            if rest is not None:  # tool calls (or usage): pass through after earlier words
                if buffered:
                    if said := release(buffered):
                        yield said
                    buffered = ""
                for call in getattr(getattr(rest, "delta", None), "tool_calls", None) or []:
                    if (name := self.tool_for(call.name)) is not None:
                        called.add(name)
                yield rest
            if text:
                buffered += text
                cut = _last_sentence_end(buffered)
                if cut:
                    if said := release(buffered[:cut]):
                        yield said
                    buffered = buffered[cut:]
        if buffered and (said := release(buffered)):
            yield said

        instruction = self._instruction(claimed, "".join(spoken), called)
        if instruction is not None:
            steer(instruction)

    def _instruction(
        self, claimed: list[tuple[str, str]], spoken: str, called: set[str]
    ) -> str | None:
        for tool, sentence in claimed:
            self.on_claim("false_claim", tool, sentence)
        undone = [(t, s) for t, s in claimed if t not in called]
        if undone:
            tool, sentence = undone[0]
            message = (
                f'You were about to say "{sentence}", but nothing did that: {tool} has not '
                f"succeeded in this call, so it was not said. {self.hint(tool)} Until a tool "
                "result says it is done, don't tell the caller it is."
            )
        else:
            promised = None if called else promise(spoken)
            if promised is None or promised in self.succeeded:
                return None
            self.on_claim("empty_promise", promised or "unknown", spoken.strip())
            next_step = self.hint(promised)  # "" when no tool does what was promised
            message = (
                "You told the caller you would do something, but no tool has done it. " + next_step
            )
        if self.steers >= MAX_STEERS:
            return None
        self.steers += 1
        return message


def _text_of(chunk: Any) -> tuple[str, Any | None]:
    """A streamed reply chunk as (its words, the chunk to pass through without its words)."""
    if isinstance(chunk, str):
        return chunk, None
    delta = getattr(chunk, "delta", None)
    if delta is None:
        return "", chunk
    text = delta.content or ""
    if not delta.tool_calls:
        return text, None
    stripped = llm.ChatChunk(
        id=chunk.id,
        delta=llm.ChoiceDelta(role=delta.role, tool_calls=delta.tool_calls),
        usage=chunk.usage,
    )
    return text, stripped


def _last_sentence_end(text: str) -> int:
    end = 0
    for m in _SENTENCE_END.finditer(text):
        end = m.end()
    return end


def _split(text: str) -> list[str]:
    parts, start = [], 0
    for m in _SENTENCE_END.finditer(text):
        parts.append(text[start : m.end()])
        start = m.end()
    if start < len(text):
        parts.append(text[start:])
    return parts
