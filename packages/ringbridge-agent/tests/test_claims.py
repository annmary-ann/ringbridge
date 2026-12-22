"""The agent never says an action was done unless a tool did it (#105)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from livekit.agents import llm

from ringbridge_agent.graph.claims import HOLDING, MAX_STEERS, ClaimFilter, done_claim, promise

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.parametrize(
    ("sentence", "tool"),
    [
        ("Your appointment has been moved to Wednesday at 11 am.", "calendar.reschedule"),
        ("I've rescheduled it for you.", "calendar.reschedule"),
        ("It's now moved to Thursday.", "calendar.reschedule"),
        ("I've updated your appointment to Wednesday morning.", "calendar.reschedule"),  # qwen3:4b
        ("Your booking has been updated.", "calendar.reschedule"),
        ("I've updated your details.", None),  # a CRM edit, not a move
        ("Your teeth cleaning is booked for Tuesday morning.", "calendar.book"),  # qwen3:4b
        ("You're booked for tomorrow at 9 am!", "calendar.book"),
        ("You're all set, Priya.", "calendar.book"),
        ("Your appointment is confirmed for Tuesday.", "calendar.book"),
        ("I have booked you in.", "calendar.book"),
        ("Your appointment is cancelled.", "calendar.cancel"),
        ("I've cancelled tomorrow's appointment.", "calendar.cancel"),
        ("Cancel ho gaya.", "calendar.cancel"),
        ("I've sent you a text with the details.", "message.send"),
        # Seen with qwen3:4b, after nothing was cancelled:
        ("I've confirmed your appointment cancellation for Tuesday.", "calendar.cancel"),
        ("Your appointment is canceled.", "calendar.cancel"),
        ("The cancellation has been processed.", "calendar.cancel"),
        ("I've confirmed your appointment for Tuesday at 9 am.", "calendar.book"),
        ("Shall I book it for 9 am?", None),  # a question is not a claim
        ("Has it been cancelled?", None),
        ("Let me check what's free.", None),
        ("Thank you for calling Smile Dental!", None),
    ],
)
def test_done_claims(sentence: str, tool: str | None) -> None:
    assert done_claim(sentence) == tool


def test_describing_an_existing_appointment_is_not_a_claim_where_they_are_handled() -> None:
    described = "I see your appointment is booked for Tuesday at 10 am."
    assert done_claim(described) == "calendar.book"
    assert done_claim(described, existing=True) is None
    looked_up = "I've confirmed your appointment is on Tuesday at 10 am."
    assert done_claim(looked_up) == "calendar.book"
    assert done_claim(looked_up, existing=True) is None
    # Strong claims count everywhere.
    assert done_claim("Your cleaning has been booked.", existing=True) == "calendar.book"
    assert done_claim("You're all set.", existing=True) == "calendar.book"
    assert done_claim("It has been moved.", existing=True) == "calendar.reschedule"


@pytest.mark.parametrize(
    ("reply", "tool"),
    [
        ("I'll update your record right away. Anything else?", ""),
        ("I'll cancel it for you.", "calendar.cancel"),
        ("Let me move that to Wednesday.", "calendar.reschedule"),
        ("I'll go ahead and book that.", "calendar.book"),
        ("I'll send you the address.", "message.send"),
        ("Shall I book it?", None),
        ("Let me check the calendar.", None),
        # Seen with qwen3:4b: a read-back phrased as a plan, then asked. Not a promise.
        ("I'll move your appointment from Tuesday at 10 am to Wednesday. Is that okay?", None),
        ("I'll cancel it. Shall I go ahead?", None),
        ("I'll book 9 am for you, okay?", None),
        ("I'll cancel it right away. Is there anything else?", "calendar.cancel"),
        # Seen with qwen3:4b, which then never cancelled:
        ("Yes, that's right. I'll proceed with the cancellation.", "calendar.cancel"),
        ("I'll go ahead with the booking now.", "calendar.book"),
        ("I'll process your rescheduling request.", "calendar.reschedule"),
        # Seen with qwen3:4b: the question offers something else; the update never happened.
        (
            "I'll update your record right away. Would you like me to reschedule it?",
            "",
        ),
    ],
)
def test_promises(reply: str, tool: str | None) -> None:
    assert promise(reply) == tool


class Steered:
    def __init__(self) -> None:
        self.instructions: list[str] = []
        self.reported: list[tuple[str, str, str]] = []

    def filter(self, **kw: Any) -> ClaimFilter:
        return ClaimFilter(
            tool_for=lambda name: name.replace("_", ".", 1),
            hint=lambda tool: f"Use {tool} now.",
            on_claim=lambda *a: self.reported.append(a),
            **kw,
        )


async def stream(*parts: Any) -> AsyncIterator[Any]:
    for p in parts:
        yield p


def call(name: str) -> llm.ChatChunk:
    tc = llm.FunctionToolCall(name=name, arguments="{}", call_id="c1")
    return llm.ChatChunk(id="x", delta=llm.ChoiceDelta(role="assistant", tool_calls=[tc]))


async def run(f: ClaimFilter, s: Steered, *parts: Any) -> list[Any]:
    return [c async for c in f.filter(stream(*parts), s.instructions.append)]


async def test_a_false_claim_is_not_spoken_and_the_llm_is_steered() -> None:
    s = Steered()
    out = await run(
        s.filter(),
        s,
        "Your appointment has been ",
        "moved to Wednesday at 11 am. ",
        "Have a great day!",
    )
    assert "".join(out) == f"{HOLDING} Have a great day!"
    assert s.reported == [
        (
            "false_claim",
            "calendar.reschedule",
            "Your appointment has been moved to Wednesday at 11 am.",
        )
    ]
    [steer] = s.instructions
    assert steer.startswith('You were about to say "Your appointment has been moved')
    assert "calendar.reschedule has not succeeded in this call" in steer
    assert "Use calendar.reschedule now." in steer


async def test_a_true_claim_is_spoken() -> None:
    s = Steered()
    f = s.filter()
    f.succeeded.add("calendar.book")
    out = await run(f, s, "You're booked for tomorrow at 9 am! See you then.")
    assert "".join(out) == "You're booked for tomorrow at 9 am! See you then."
    assert s.instructions == []
    assert s.reported == []


async def test_a_claim_with_the_tool_call_in_the_same_reply_waits_for_the_result() -> None:
    """The model says "booked" and calls book in one go: the words wait for the tool's result,
    which will say it; no steer is needed."""
    s = Steered()
    out = await run(s.filter(), s, "Done, you're booked! ", call("calendar_book"))
    assert out[0] == f"{HOLDING} "
    assert isinstance(out[1], llm.ChatChunk)
    assert out[1].delta is not None
    assert out[1].delta.tool_calls[0].name == "calendar_book"
    assert s.instructions == []


async def test_an_empty_promise_is_spoken_then_steered() -> None:
    s = Steered()
    out = await run(s.filter(), s, "I've noted it. I'll update your record right away.")
    assert "".join(out) == "I've noted it. I'll update your record right away."
    [steer] = s.instructions
    assert steer.startswith("You told the caller you would do something, but no tool has done it.")
    assert s.reported[0][:2] == ("empty_promise", "unknown")
    # A promise kept in the same reply is fine.
    s2 = Steered()
    await run(s2.filter(), s2, "I'll cancel it now. ", call("calendar_cancel"))
    assert s2.instructions == []


async def test_steering_stops_after_a_few_times() -> None:
    s = Steered()
    f = s.filter()
    for _ in range(MAX_STEERS + 2):
        await run(f, s, "I've cancelled it.")
    assert len(s.instructions) == MAX_STEERS
    assert len(s.reported) == MAX_STEERS + 2  # still reported every time


async def test_text_in_chat_chunks_and_tool_calls_keep_their_order() -> None:
    s = Steered()
    words = llm.ChatChunk(id="x", delta=llm.ChoiceDelta(role="assistant", content="Let me check. "))
    out = await run(s.filter(), s, words, call("calendar_availability"))
    assert out[0] == "Let me check. "
    assert isinstance(out[1], llm.ChatChunk)
