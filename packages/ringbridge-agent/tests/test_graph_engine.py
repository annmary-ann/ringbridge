"""The graph engine: slot types, transitions, limits. No LiveKit."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st

from ringbridge_agent.graph.engine import GraphState, Moved, Refused, SlotError, coerce
from ringbridge_core.spec import AgentSpec
from ringbridge_core.spec.models import Graph, SlotSpec

EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "dental-clinic" / "agent.yaml"


def example_graph(**changes: Any) -> Graph:
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    for node, fields in changes.items():
        data["spec"]["graph"]["nodes"][node].update(fields)
    return AgentSpec.model_validate(data).spec.graph


# ------------------------------------------------------------------ slot types


@pytest.mark.parametrize(
    ("spec", "raw", "expected"),
    [
        (SlotSpec(type="string"), "  Priya Nair ", "Priya Nair"),
        (SlotSpec(type="enum", values=["cleaning", "pain"]), "Cleaning", "cleaning"),
        (SlotSpec(type="number"), "3", 3),
        (SlotSpec(type="number"), 2.5, 2.5),
        (SlotSpec(type="boolean"), "Yes", True),
        (SlotSpec(type="boolean"), False, False),
        (SlotSpec(type="date"), "2026-12-24", "2026-12-24"),
        (SlotSpec(type="time"), "9:05", "09:05"),
        (SlotSpec(type="datetime_window"), "tomorrow morning", "tomorrow morning"),
        (SlotSpec(type="phone"), "+91 98765-43210", "+919876543210"),
        (SlotSpec(type="email"), "Priya@Example.com", "priya@example.com"),
    ],
)
def test_coerce_accepts_and_normalises(spec: SlotSpec, raw: Any, expected: Any) -> None:
    assert coerce(spec, raw) == expected


@pytest.mark.parametrize(
    ("spec", "raw", "message"),
    [
        (SlotSpec(type="string"), "   ", "empty"),
        (SlotSpec(type="string"), None, "empty"),
        (SlotSpec(type="enum", values=["cleaning", "pain"]), "braces", "one of: cleaning, pain"),
        (SlotSpec(type="number"), "lots", "number"),
        (SlotSpec(type="boolean"), "maybe", "yes or no"),
        (SlotSpec(type="date"), "next friday", "YYYY-MM-DD"),
        (SlotSpec(type="time"), "noonish", "HH:MM"),
        (SlotSpec(type="time"), "25:00", "HH:MM"),
        (SlotSpec(type="phone"), "98765", "country code"),
        (SlotSpec(type="email"), "priya at example", "email"),
    ],
)
def test_coerce_rejects_with_a_reason(spec: SlotSpec, raw: Any, message: str) -> None:
    with pytest.raises(SlotError, match=message):
        coerce(spec, raw)


# ------------------------------------------------------------------ moves


def test_moves_follow_transitions_and_need_required_slots() -> None:
    s = GraphState(example_graph())
    assert s.current == "triage"
    refused = s.move("nowhere")
    assert isinstance(refused, Refused)
    assert "options: booking, reschedule, handoff, wrap_up" in refused.message

    assert s.move("booking", "wants a cleaning") == Moved("triage", "booking", "wants a cleaning")
    assert s.missing() == ["name", "reason", "preferred_time"]  # phone is optional
    blocked = s.move("wrap_up")
    assert isinstance(blocked, Refused)
    assert blocked.message == "collect these first: name, reason, preferred_time"
    assert s.current == "booking"

    assert s.record("name", "Priya") == "Priya"
    refused_value = s.record("reason", "whitening")
    assert isinstance(refused_value, Refused)
    assert "reason must be one of" in refused_value.message
    s.record("reason", "cleaning")
    s.record("preferred_time", "tomorrow morning")
    assert s.missing() == []
    assert isinstance(s.move("wrap_up"), Moved)
    assert s.visited() == {"triage", "booking", "wrap_up"}


def test_slots_of_other_nodes_cannot_be_set() -> None:
    s = GraphState(example_graph())
    refused = s.record("name", "Priya")  # triage collects nothing
    assert isinstance(refused, Refused)
    assert "not collected here" in refused.message


def test_max_turns_and_escape_to_a_person() -> None:
    s = GraphState(example_graph(booking={"max_turns": 2}))
    s.move("booking")
    assert s.user_turn()
    assert s.user_turn()
    assert not s.user_turn()  # third turn is over the limit
    assert s.escape_route() == "handoff"
    moved = s.escape("max_turns")
    assert moved == Moved("booking", "handoff", "max_turns")  # even with slots missing
    assert s.is_action()
    assert s.turns_in_node == 0


def test_no_escape_without_a_route_to_a_person() -> None:
    s = GraphState(example_graph())
    s.move("wrap_up")
    assert s.escape_route() is None
    assert s.escape("max_turns") is None
    assert s.current == "wrap_up"


# ------------------------------------------------------------------ property


GRAPH = example_graph()
NODES = list(GRAPH.nodes)
SLOT_NAMES = sorted({n for node in GRAPH.nodes.values() for n in node.collect})
VALUES = ["Priya", "cleaning", "tomorrow", "+919876543210", "", "x", "pain"]

action = st.one_of(
    st.tuples(st.just("move"), st.sampled_from(NODES)),
    st.tuples(st.just("record"), st.tuples(st.sampled_from(SLOT_NAMES), st.sampled_from(VALUES))),
    st.tuples(st.just("turn"), st.none()),
)


@settings(max_examples=400, deadline=None)
@given(st.lists(action, max_size=40))
def test_no_transition_without_required_slots(actions: list[tuple[str, Any]]) -> None:
    s = GraphState(GRAPH)
    for kind, arg in actions:
        if kind == "move":
            before_node, missing_before = s.current, s.missing()
            result = s.move(arg)
            if isinstance(result, Moved):
                assert missing_before == [], f"left {before_node} with {missing_before} missing"
                assert arg in {t.to for t in GRAPH.nodes[before_node].transitions}
            else:
                assert s.current == before_node
        elif kind == "record":
            s.record(*arg)
        else:
            s.user_turn()
        # Every stored slot passed its node's type check.
        for name, value in s.slots.items():
            spec = next(n.collect[name] for n in GRAPH.nodes.values() if name in n.collect)
            assert coerce(spec, value) == value
