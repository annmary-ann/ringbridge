"""The example agent's graph in text mode on LiveKit Agents, driven by a scripted LLM."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml

pytest.importorskip("av", reason="PyAV cannot load here (see CONTRIBUTING)")

from livekit.agents import (
    DEFAULT_API_CONNECT_OPTIONS,
    AgentSession,
    APIConnectOptions,
    llm,
)

from ringbridge_agent.graph.engine import GraphState, Moved
from ringbridge_agent.graph.runtime import GraphRuntime, ToolBackend
from ringbridge_agent.graph.tools import ConnectorBackend
from ringbridge_agent.providers import BuildContext, Registry
from ringbridge_core.spec import AgentSpec
from ringbridge_core.spec.models import ProviderRef

EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "dental-clinic" / "agent.yaml"
NOW = datetime(2027, 1, 4, 15, 0, tzinfo=ZoneInfo("Asia/Kolkata"))  # a Monday afternoon
PRIYA = "+919800000001"
Call = tuple[str, dict[str, Any]]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def example(**node_changes: Any) -> AgentSpec:
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    for node, fields in node_changes.items():
        data["spec"]["graph"]["nodes"][node].update(fields)
    return AgentSpec.model_validate(data)


class ScriptedLLM(llm.LLM[Any]):
    """Answers each caller line with the tool calls the script gives it, once; else 'Okay.'
    A ("say", {"text": ...}) entry replies with those words instead."""

    def __init__(self, script: dict[str, list[Call]]) -> None:
        super().__init__()
        self.script = dict(script)
        self.tools_seen: list[set[str]] = []
        self.prompts: list[str] = []  # each request's system text

    def chat(
        self,
        *,
        chat_ctx: llm.ChatContext,
        tools: list[llm.Tool] | None = None,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
        **_: Any,
    ) -> llm.LLMStream:
        return _Scripted(self, chat_ctx=chat_ctx, tools=tools or [], conn_options=conn_options)


class _Scripted(llm.LLMStream):
    _llm: ScriptedLLM

    async def _run(self) -> None:
        self._llm.tools_seen.append({t.id for t in self._tools})
        self._llm.prompts.append(
            "\n".join(
                i.text_content or ""
                for i in self._chat_ctx.items
                if i.type == "message" and i.role in ("system", "developer")
            )
        )
        rid = uuid.uuid4().hex
        last_user = next(
            (i for i in reversed(self._chat_ctx.items) if i.type == "message" and i.role == "user"),
            None,
        )
        text = last_user.text_content if last_user is not None else None
        last = self._chat_ctx.items[-1] if self._chat_ctx.items else None
        held = (
            getattr(last, "output", "")
            if getattr(last, "type", "") == "function_call_output"
            else ""
        )
        if held.startswith("Not done yet"):  # a compliant model says the read-back it was given
            readback = held.split('"')[1]
            delta = llm.ChoiceDelta(role="assistant", content=f"{readback}. Is that right?")
        elif text and (self._llm.script.get(text) or [("", {})])[0][0] == "say":
            [(_, words)] = self._llm.script.pop(text)
            delta = llm.ChoiceDelta(role="assistant", content=words["text"])
        elif text and text in self._llm.script:
            calls = [
                llm.FunctionToolCall(name=n, arguments=json.dumps(a), call_id=uuid.uuid4().hex)
                for n, a in self._llm.script.pop(text)
            ]
            delta = llm.ChoiceDelta(role="assistant", tool_calls=calls)
        else:
            delta = llm.ChoiceDelta(role="assistant", content="Okay.")
        self._event_ch.send_nowait(llm.ChatChunk(id=rid, delta=delta))


class Recorder:
    def __init__(self) -> None:
        self.moves: list[Moved] = []
        self.tools: list[str] = []
        self.ended: list[str] = []
        self.results: list[tuple[str, str, bool]] = []
        self.said: list[str] = []
        self.data: list[dict[str, Any] | None] = []
        self.held: list[tuple[str, str]] = []
        self.spoken: list[str] = []  # the agent's turns, as the caller heard them

    def transition(self, moved: Moved) -> None:
        self.moves.append(moved)

    def tool_call(self, name: str, arguments: dict[str, Any]) -> str:
        self.tools.append(name)
        return f"t{len(self.tools)}"

    def tool_result(
        self,
        call_id: str,
        name: str,
        ok: bool,
        result: str,
        duration_ms: float,
        data: dict[str, Any] | None = None,
    ) -> None:
        self.results.append((call_id, name, ok))
        self.said.append(result)
        self.data.append(data)

    async def end_call(self, reason: str) -> None:
        self.ended.append(reason)

    def guardrail(self, kind: str, tool: str, arguments: dict[str, Any], detail: str) -> None:
        self.held.append((kind, tool))


async def converse(
    spec: AgentSpec,
    lines: list[tuple[str, list[Call]]],
    tools: ToolBackend | None = None,
) -> tuple[GraphRuntime, Recorder, ScriptedLLM]:
    hooks = Recorder()
    runtime = GraphRuntime(spec, tools=tools, hooks=hooks, now=lambda: NOW)
    model = ScriptedLLM(dict(lines))
    tts = (
        Registry.discover().get("tts", "fake").create(ProviderRef(provider="fake"), BuildContext())
    )
    async with AgentSession(llm=model, tts=tts) as session:
        runtime.attach(session)
        await session.start(runtime.start_agent())
        for user_line, _ in lines:
            await session.run(user_input=user_line)
            # A steered reply, if the turn needed one. (Done tasks wait for their callback.)
            while pending := [t for t in runtime._tasks if not t.done()]:
                await asyncio.gather(*pending)
                if session.current_speech is not None:
                    await session.current_speech.wait_for_playout()
        hooks.spoken = [
            i.text_content or ""
            for i in session.history.items
            if i.type == "message" and i.role == "assistant"
        ]
    return runtime, hooks, model


BOOKING: list[tuple[str, list[Call]]] = [
    ("Am I in your system?", [("crm_lookup_contact", {})]),
    ("I need a cleaning", [("go_to", {"step": "booking", "reason": "new appointment"})]),
    ("Just book it", [("go_to", {"step": "wrap_up"})]),  # refused: nothing collected yet
    ("I'm Priya, it's for a cleaning, tomorrow morning",
     [("record_details",
       {"name": "Priya", "reason": "cleaning", "preferred_time": "tomorrow morning"}),
      ("calendar_book", {"date": "2027-01-05", "time": "09:00", "name": "Priya"})]),  # held
    ("Yes, book it", [("calendar_book", {"date": "2027-01-05", "time": "09:00", "name": "Priya"}),
                      ("go_to", {"step": "wrap_up", "reason": "booked"})]),
    ("Thanks, bye", [("call_end", {})]),
]  # fmt: skip
RESCHEDULE: list[tuple[str, list[Call]]] = [
    ("I need to move my appointment", [("go_to", {"step": "reschedule"})]),
    ("It's under Priya", [("record_details", {"name": "Priya"})]),
    ("Next Monday works", [("go_to", {"step": "wrap_up", "reason": "moved"})]),
]
HANDOFF: list[tuple[str, list[Call]]] = [
    ("My gum is bleeding and won't stop", [("go_to", {"step": "handoff", "reason": "urgent"})]),
]


@pytest.mark.anyio
async def test_the_example_agent_reaches_every_node() -> None:
    visited: set[str] = set()
    for lines in (BOOKING, RESCHEDULE, HANDOFF):
        runtime, _, _ = await converse(example(), lines)
        visited |= runtime.state.visited()
    assert visited == set(example().spec.graph.nodes)


@pytest.mark.anyio
async def test_booking_path_saves_slots_and_refuses_early_exit() -> None:
    runtime, hooks, model = await converse(example(), BOOKING)
    assert [(m.from_node, m.to_node) for m in hooks.moves] == [
        ("triage", "booking"),
        ("booking", "wrap_up"),  # only after the slots were saved
    ]
    assert runtime.state.slots == {
        "name": "Priya",
        "reason": "cleaning",
        "preferred_time": "tomorrow morning",
    }
    assert hooks.tools == ["crm.lookup_contact", "calendar.book", "call.end"]
    assert hooks.held == [("confirm_before", "calendar.book")]  # until "Yes, book it"
    assert hooks.results == [
        ("t1", "crm.lookup_contact", True),
        ("t2", "calendar.book", True),  # "not connected yet", said honestly
        ("t3", "call.end", True),
    ]
    assert hooks.ended == ["agent_ended"]
    # Each node exposed only its own tools.
    assert {"go_to", "crm_lookup_contact"} in model.tools_seen
    assert {"record_details", "go_to", "calendar_availability", "calendar_book"} in model.tools_seen
    assert {"call_end"} in model.tools_seen
    assert all(
        "calendar_book" not in seen or "crm_lookup_contact" not in seen for seen in model.tools_seen
    )


@pytest.mark.anyio
async def test_handoff_node_promises_a_call_back_and_ends() -> None:
    runtime, hooks, _ = await converse(example(), HANDOFF)
    assert runtime.state.current == "handoff"
    assert hooks.ended == ["handoff_requested"]


@pytest.mark.anyio
async def test_max_turns_hands_off_to_a_person() -> None:
    spec = example(booking={"max_turns": 1})
    lines: list[tuple[str, list[Call]]] = [
        ("I want an appointment", [("go_to", {"step": "booking"})]),
        ("Hmm, let me think", []),
        ("Still thinking", []),
    ]
    _, hooks, _ = await converse(spec, lines)
    assert [(m.to_node, m.reason) for m in hooks.moves][-1] == ("handoff", "max_turns")
    assert hooks.ended == ["handoff_requested"]


@pytest.mark.anyio
async def test_a_call_finds_a_slot_books_it_and_finds_it_again() -> None:
    """#95's done-when: the dental example on the fake connector, in text mode."""
    tools = ConnectorBackend.for_spec(example(), call_id="call-1", caller=PRIYA, now=lambda: NOW)
    tuesday = {"date": "2027-01-05", "name": "Priya Nair", "service": "cleaning"}
    booking: list[tuple[str, list[Call]]] = [
        ("Hi, am I registered?", [("crm_lookup_contact", {})]),
        ("I'd like a cleaning", [("go_to", {"step": "booking"})]),
        ("Priya Nair, cleaning, Tuesday morning",
         [("record_details",
           {"name": "Priya Nair", "reason": "cleaning", "preferred_time": "Tuesday morning"}),
          ("calendar_availability", {"date": "2027-01-05", "to_time": "12:00"})]),
        ("Ten o'clock please", [("calendar_book", tuesday | {"time": "10:00"})]),  # held
        ("Yes", [("calendar_book", tuesday | {"time": "10:00"})]),  # Ravi's
        ("Half past ten then", [("calendar_book", tuesday | {"time": "10:30"})]),  # held
        ("Yes please", [("calendar_book", tuesday | {"time": "10:30"}),
                        ("go_to", {"step": "wrap_up", "reason": "booked"})]),
    ]  # fmt: skip
    runtime, hooks, _ = await converse(example(), booking, tools)
    assert hooks.tools == [
        "crm.lookup_contact",
        "calendar.availability",
        "calendar.book",
        "calendar.book",
    ]
    assert [ok for _, _, ok in hooks.results] == [True, True, False, True]
    assert hooks.said[0] == "Found: Priya Nair. Greet them by name."
    assert "tomorrow, Tuesday 5 January at 10:30 am [date 2027-01-05, time 10:30]" in hooks.said[1]
    assert hooks.said[2].startswith("tomorrow, Tuesday 5 January at 10 am is not free.")
    assert hooks.said[3] == (
        "Booked for Priya Nair, tomorrow, Tuesday 5 January at 10:30 am. "
        "Tell the caller it is confirmed."
    )
    booked = hooks.data[3]
    assert booked is not None
    assert booked["appointment"]["start"] == "2027-01-05T10:30:00+05:30"
    assert runtime.state.current == "wrap_up"
    # The booking is in the calendar, under the caller's number.
    calendar: Any = tools.providers["calendar"]
    [appt] = await calendar.find_appointments(phone=PRIYA)
    assert appt.id == booked["appointment"]["id"]

    # A second call from the same number finds it and moves it.
    moving: list[tuple[str, list[Call]]] = [
        ("I need to move my appointment", [("go_to", {"step": "reschedule"})]),
        ("Wednesday at eleven instead",
         [("calendar_reschedule", {"new_date": "2027-01-06", "new_time": "11:00"})]),  # held
        ("Yes, that's right",
         [("calendar_reschedule", {"new_date": "2027-01-06", "new_time": "11:00"})]),
    ]  # fmt: skip
    _, hooks, _ = await converse(example(), moving, tools)
    assert hooks.said == [
        "Moved from tomorrow, Tuesday 5 January at 10:30 am "
        "to Wednesday 6 January at 11 am. Tell the caller."
    ]
    [moved] = await calendar.find_appointments(phone=PRIYA)
    assert (moved.id, moved.start.isoformat()) == (appt.id, "2027-01-06T11:00:00+05:30")
    await tools.aclose()


def test_spec_tools_have_typed_arguments_and_today_in_the_instructions() -> None:
    runtime = GraphRuntime(example(), now=lambda: NOW)
    tools: dict[str, Any] = {t.id: t for t in runtime.tools("booking")}
    book = tools["calendar_book"].info.raw_schema["parameters"]
    assert book["required"] == ["date", "time", "name"]
    assert "details" not in book["properties"]
    text = runtime.instructions("booking")
    assert "Today is Monday 4 January 2027 (2027-01-04), 3 pm Asia/Kolkata time." in text
    assert "Today is" not in runtime.instructions("handoff")  # no calendar tools there
    assert "The caller ID is" not in text  # unknown here
    assert "There is no caller ID. Get the caller's phone number before booking" in text
    assert "Thursday 7 January is 2027-01-07" in text
    known = GraphRuntime(example(), now=lambda: NOW, caller=PRIYA).instructions("booking")
    assert f"The caller ID is {PRIYA}. Don't ask for their phone number" in known
    assert "There is no caller ID" not in known


def test_instructions_describe_the_step() -> None:
    runtime = GraphRuntime(example())
    runtime.state.move("booking")
    runtime.state.record("name", "Priya")
    text = runtime.instructions("booking")
    assert "Current step: booking." in text
    assert "- reason: enum, required" in text
    assert "- phone: phone, optional" in text
    assert "Already known: name=Priya." in text
    assert "Before using calendar.book, read the details back and get a clear yes." in text
    assert "- wrap_up: when the appointment is booked" in text


def test_record_details_schema_is_typed_from_the_slots() -> None:
    runtime = GraphRuntime(example())
    tools: dict[str, Any] = {t.id: t for t in runtime.tools("booking")}
    schema = tools["record_details"].info.raw_schema["parameters"]
    assert schema["properties"]["reason"]["enum"] == [
        "cleaning",
        "pain",
        "checkup",
        "braces",
        "other",
    ]
    assert "country code" in schema["properties"]["phone"]["description"]
    go_to = tools["go_to"].info.raw_schema["parameters"]
    assert go_to["properties"]["step"]["enum"] == ["wrap_up", "handoff"]


def test_state_is_shared_by_every_node_agent() -> None:
    runtime = GraphRuntime(example())
    assert isinstance(runtime.state, GraphState)
    assert runtime.agent_for("booking").runtime is runtime


@pytest.mark.anyio
async def test_a_hedged_yes_never_books() -> None:
    """#17's done-when: "sure... actually wait" doesn't produce a booking, whatever the LLM does."""
    tools = ConnectorBackend.for_spec(example(), call_id="call-1", caller=PRIYA, now=lambda: NOW)
    tuesday = {"date": "2027-01-05", "time": "10:30", "name": "Priya Nair"}
    lines: list[tuple[str, list[Call]]] = [
        ("I'd like a cleaning", [("go_to", {"step": "booking"})]),
        ("Tomorrow at half ten", [("calendar_book", tuesday)]),  # no read-back yet
        ("Sure... actually, wait", [("calendar_book", tuesday)]),
        ("Hmm, let me think", [("calendar_book", tuesday)]),
        ("Yes. No, hold on", [("calendar_book", tuesday)]),
    ]
    _, hooks, _ = await converse(example(), lines, tools)
    assert "calendar.book" not in hooks.tools  # never reached the calendar
    assert hooks.held == [("confirm_before", "calendar.book")] * 4
    calendar: Any = tools.providers["calendar"]
    assert await calendar.find_appointments(phone=PRIYA) == []
    await tools.aclose()


@pytest.mark.anyio
async def test_a_yes_to_a_held_booking_books_it_even_if_the_llm_does_not_call_again() -> None:
    """Seen with qwen3:4b: after the read-back and the caller's yes, the model said "you're
    booked" without calling the tool. The runtime runs the held call itself."""
    tools = ConnectorBackend.for_spec(example(), call_id="call-1", caller=PRIYA, now=lambda: NOW)
    tuesday = {"date": "2027-01-05", "time": "10:30", "name": "Priya Nair"}
    lines: list[tuple[str, list[Call]]] = [
        ("I'd like a cleaning", [("go_to", {"step": "booking"})]),
        ("Tomorrow at half ten", [("calendar_book", tuesday)]),  # held, then read back
        ("Yes, that's right", []),  # the model calls nothing
    ]
    _, hooks, _ = await converse(example(), lines, tools)
    assert hooks.held == [("confirm_before", "calendar.book")]
    assert hooks.tools == ["calendar.book"]
    assert hooks.said[0].startswith("Booked for Priya Nair, tomorrow, Tuesday 5 January at 10:30")
    calendar: Any = tools.providers["calendar"]
    [appt] = await calendar.find_appointments(phone=PRIYA)
    assert appt.start.isoformat() == "2027-01-05T10:30:00+05:30"
    await tools.aclose()


@pytest.mark.anyio
async def test_the_agent_cannot_say_it_moved_an_appointment_it_did_not_move() -> None:
    """#105, seen with qwen3:4b: "your appointment has been moved" with no tool call. The
    caller doesn't hear it, and the LLM is told to do it properly."""
    lines: list[tuple[str, list[Call]]] = [
        ("Can you move my appointment to Wednesday?", []),
        (
            "Wednesday at 11 please",
            [
                (
                    "say",
                    {
                        "text": "Your appointment has been moved to Wednesday at 11 am. "
                        "Anything else?"
                    },
                )
            ],
        ),
    ]
    _, hooks, model = await converse(example(), lines)
    assert hooks.held == [("false_claim", "calendar.reschedule")]
    assert not any("has been moved" in s for s in hooks.spoken)
    assert any("Anything else?" in s for s in hooks.spoken)
    assert any("calendar.reschedule has not succeeded" in p for p in model.prompts)


@pytest.mark.anyio
async def test_a_real_booking_can_be_announced() -> None:
    tools = ConnectorBackend.for_spec(example(), call_id="call-1", caller=PRIYA, now=lambda: NOW)
    tuesday = {"date": "2027-01-05", "time": "10:30", "name": "Priya Nair"}
    lines: list[tuple[str, list[Call]]] = [
        ("I'd like a cleaning", [("go_to", {"step": "booking"})]),
        ("Tomorrow at half ten", [("calendar_book", tuesday)]),
        ("Yes, that's right", []),
        ("Am I booked then?", [("say", {"text": "Yes, you're booked for Tuesday at 10:30."})]),
    ]
    _, hooks, _ = await converse(example(), lines, tools)
    assert hooks.tools == ["calendar.book"]
    assert [h for h in hooks.held if h[0] != "confirm_before"] == []
    assert "Yes, you're booked for Tuesday at 10:30." in hooks.spoken
    await tools.aclose()
