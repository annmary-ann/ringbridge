"""The example agent's graph in text mode on LiveKit Agents, driven by a scripted LLM."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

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
from ringbridge_agent.graph.runtime import GraphRuntime
from ringbridge_agent.providers import BuildContext, Registry
from ringbridge_core.spec import AgentSpec
from ringbridge_core.spec.models import ProviderRef

EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "dental-clinic" / "agent.yaml"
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
    """Answers each caller line with the tool calls the script gives it, once; else 'Okay.'"""

    def __init__(self, script: dict[str, list[Call]]) -> None:
        super().__init__()
        self.script = dict(script)
        self.tools_seen: list[set[str]] = []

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
        self._llm.tools_seen.append({t.id for t in self._tools})  # type: ignore[union-attr]
        rid = uuid.uuid4().hex
        last_user = next(
            (i for i in reversed(self._chat_ctx.items) if i.type == "message" and i.role == "user"),
            None,
        )
        text = last_user.text_content if last_user is not None else None
        if text and text in self._llm.script:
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

    def transition(self, moved: Moved) -> None:
        self.moves.append(moved)

    def tool_call(self, name: str, arguments: dict[str, Any]) -> str:
        self.tools.append(name)
        return f"t{len(self.tools)}"

    def tool_result(
        self, call_id: str, name: str, ok: bool, result: str, duration_ms: float
    ) -> None:
        self.results.append((call_id, name, ok))

    async def end_call(self, reason: str) -> None:
        self.ended.append(reason)


async def converse(
    spec: AgentSpec, lines: list[tuple[str, list[Call]]]
) -> tuple[GraphRuntime, Recorder, ScriptedLLM]:
    hooks = Recorder()
    runtime = GraphRuntime(spec, hooks=hooks)
    model = ScriptedLLM(dict(lines))
    tts = (
        Registry.discover().get("tts", "fake").create(ProviderRef(provider="fake"), BuildContext())
    )
    async with AgentSession(llm=model, tts=tts) as session:
        runtime.attach(session)
        await session.start(runtime.start_agent())
        for user_line, _ in lines:
            await session.run(user_input=user_line)
    return runtime, hooks, model


BOOKING: list[tuple[str, list[Call]]] = [
    ("Am I in your system?", [("crm_lookup_contact", {"details": "caller ID"})]),
    ("I need a cleaning", [("go_to", {"step": "booking", "reason": "new appointment"})]),
    ("Just book it", [("go_to", {"step": "wrap_up"})]),  # refused: nothing collected yet
    ("I'm Priya, it's for a cleaning, tomorrow morning",
     [("record_details",
       {"name": "Priya", "reason": "cleaning", "preferred_time": "tomorrow morning"})]),
    ("Yes, book it", [("calendar_book", {"details": "Priya, cleaning, tomorrow morning"}),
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
    tools = {t.id: t for t in runtime.tools("booking")}  # type: ignore[union-attr]
    schema = tools["record_details"].info.raw_schema["parameters"]  # type: ignore[union-attr]
    assert schema["properties"]["reason"]["enum"] == [
        "cleaning",
        "pain",
        "checkup",
        "braces",
        "other",
    ]
    assert "country code" in schema["properties"]["phone"]["description"]
    go_to = tools["go_to"].info.raw_schema["parameters"]  # type: ignore[union-attr]
    assert go_to["properties"]["step"]["enum"] == ["wrap_up", "handoff"]


def test_state_is_shared_by_every_node_agent() -> None:
    runtime = GraphRuntime(example())
    assert isinstance(runtime.state, GraphState)
    assert runtime.agent_for("booking").runtime is runtime
