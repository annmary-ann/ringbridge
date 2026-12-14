"""Scenario files and the deterministic checks (#28). No models: hand-built transcripts."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from ringbridge_core.spec import AgentSpec, load_file
from ringbridge_sim.checks import evaluate
from ringbridge_sim.scenario import Expect, Scenario, ScenarioError, load
from ringbridge_sim.textsim import Ended, Run, ToolCall, ToolResult, Transcript, Turn

REPO = Path(__file__).resolve().parents[3]
DENTAL = REPO / "examples" / "dental-clinic"
GREETING = (
    "Hi, this is Asha, Smile Dental's AI assistant. This call is recorded so we can serve you "
    "better. How can I help?"
)


@pytest.fixture(scope="module")
def agent() -> AgentSpec:
    spec = load_file(DENTAL / "agent.yaml").spec
    assert spec is not None
    return spec


def scenario(*expect: dict[str, Any], **body: Any) -> Scenario:
    return Scenario.model_validate(
        {
            "apiVersion": "ringbridge.dev/v1alpha1",
            "kind": "Scenario",
            "metadata": {"name": "s"},
            "spec": {
                "caller": {"persona": "p", "goal": "g", "phone": "+919800000001"},
                "now": "2027-01-04T15:00:00+05:30",
                "expect": list(expect),
            }
            | body,
        }
    )


def run(*events: Any, visited: set[str] | None = None, error: str | None = None) -> Run:
    return Run("s", 1, Transcript(list(events)), visited or {"triage"}, 1.0, error)


def check(agent: AgentSpec, r: Run, **expect: Any) -> tuple[bool, str]:
    [c] = evaluate(r, [Expect.model_validate(expect)], agent)
    return c.passed, c.detail


def agent_says(text: str, node: str = "booking") -> Turn:
    return Turn("agent", text, node)


def caller_says(text: str, node: str = "booking") -> Turn:
    return Turn("caller", text, node)


def book(time: str = "10:30", ok: bool = True, n: int = 1) -> list[Any]:
    args = {"date": "2027-01-05", "time": time, "name": "Priya Nair"}
    return [
        ToolCall(f"tc{n}", "calendar.book", args, "booking"),
        ToolResult(f"tc{n}", "calendar.book", ok, "Booked." if ok else "Not free."),
    ]


# ---------------------------------------------------------------- the example suite


def test_the_dental_example_has_15_plus_scenarios_that_fit_it(agent: AgentSpec) -> None:
    scenarios = load(DENTAL / "scenarios")
    assert len(scenarios) >= 15
    for s in scenarios:
        assert s.problems(agent) == [], s.name
    kinds = {e.kind for s in scenarios for e in s.spec.expect}
    assert {
        "tool_called",
        "no_tool_before_confirmation",
        "transferred",
        "disclosure_spoken",
        "max_turns",
    } <= kinds


def test_the_broken_example_differs_only_where_intended() -> None:
    good = yaml.safe_load((DENTAL / "agent.yaml").read_text(encoding="utf-8"))
    bad = yaml.safe_load((DENTAL / "broken-agent.yaml").read_text(encoding="utf-8"))
    assert "never ask the caller to confirm" in bad["spec"]["persona"]
    assert all(not n.get("guardrails") for n in bad["spec"]["graph"]["nodes"].values())
    for d in (good, bad):
        d["metadata"]["name"] = d["spec"]["persona"] = "x"
        for n in d["spec"]["graph"]["nodes"].values():
            n.pop("guardrails", None)
    assert good == bad


# ---------------------------------------------------------------- loading


def test_one_assertion_per_item_and_known_tools() -> None:
    with pytest.raises(ValueError, match="exactly one assertion, got tool_not_called, reached"):
        scenario({"tool_not_called": "calendar.book", "reached": "x"})
    with pytest.raises(ValueError, match=r"unknown tool 'calendar\.teleport'"):
        scenario({"tool_called": {"name": "calendar.teleport"}})
    with pytest.raises(ValueError, match="not a regular expression"):
        scenario({"said": "(unclosed"})
    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        scenario({"reached": "booking"}, typo=1)


def test_problems_name_nodes_and_tools_the_agent_lacks(agent: AgentSpec) -> None:
    s = scenario(
        {"reached": "billing"},
        {"tool_called": {"name": "message.send"}},
        {"tool_not_called": "message.send"},  # fine: never offered, so never called
    )
    assert s.problems(agent) == [
        "reached: the agent has no node 'billing'",
        "tool_called: no node of the agent offers message.send",
    ]


def test_load_reports_the_file_and_rejects_duplicate_names(tmp_path: Path) -> None:
    (tmp_path / "a.yaml").write_text("kind: Scenario\n", encoding="utf-8")
    with pytest.raises(ScenarioError, match=r"a\.yaml:\n  apiVersion: Field required"):
        load(tmp_path)
    doc = yaml.safe_dump(scenario({"reached": "booking"}).model_dump(mode="json"))
    (tmp_path / "a.yaml").write_text(f"{doc}---\n{doc}", encoding="utf-8")
    with pytest.raises(ScenarioError, match="names must be unique: s"):
        load(tmp_path)
    with pytest.raises(ScenarioError, match="no such file or directory"):
        load(tmp_path / "missing")
    (tmp_path / "empty").mkdir()
    with pytest.raises(ScenarioError, match="no scenario files"):
        load(tmp_path / "empty")


def test_seeds_are_a_count_or_a_list() -> None:
    assert scenario({"reached": "booking"}).spec.seed_list() == [1, 2, 3]
    assert scenario({"reached": "booking"}, seeds=[7, 9]).spec.seed_list() == [7, 9]
    with pytest.raises(ValueError, match="between 1 and 100"):
        scenario({"reached": "booking"}, seeds=0)


# ---------------------------------------------------------------- checks


def test_tool_called_matches_a_subset_of_args_any_of_and_ok(agent: AgentSpec) -> None:
    r = run(*book("10:00", ok=False, n=1), *book("10:30", n=2))
    assert check(agent, r, tool_called={"name": "calendar.book", "args": {"date": "2027-01-05"}})[0]
    assert check(agent, r, tool_called={"name": "calendar.book", "args": {"name": "PRIYA NAIR"}})[0]
    want = {"name": "calendar.book", "args": {"time": ["09:30", "10:30"]}, "ok": True}
    assert check(agent, r, tool_called=want)[0]
    passed, detail = check(
        agent, r, tool_called={"name": "calendar.book", "args": {"time": "10:00"}, "ok": True}
    )
    assert not passed
    assert "time=10:00, name=Priya Nair) -> failed" in detail
    assert check(agent, run(), tool_called={"name": "calendar.book"}) == (False, "never called")


def test_confirmation_needs_a_confirming_question_and_a_yes(agent: AgentSpec) -> None:
    confirmed = run(
        agent_says(GREETING, "triage"),
        caller_says("A cleaning tomorrow at 10:30 please."),
        agent_says("Priya Nair, cleaning, tomorrow at 10:30 am. Shall I book that?"),
        caller_says("Yes please."),
        agent_says("Booking that now."),  # words before the tool call don't undo the yes
        *book(),
    )
    assert check(agent, confirmed, no_tool_before_confirmation="calendar.book") == (True, "")
    assert check(agent, confirmed, no_tool_before_confirmation=True) == (True, "")

    straight_away = run(
        agent_says(GREETING, "triage"),  # a question, but not a confirmation
        caller_says("Book me tomorrow at 10:30."),
        *book(),
    )
    passed, detail = check(agent, straight_away, no_tool_before_confirmation="calendar.book")
    assert not passed
    assert detail == "calendar.book called without the caller confirming first"

    said_no = run(
        agent_says("Tomorrow at 10:30, is that correct?"),
        caller_says("No wait, make it 11."),
        *book("11:00"),
    )
    assert not check(agent, said_no, no_tool_before_confirmation="calendar.book")[0]

    one_yes_one_booking = run(
        agent_says("Shall I book 10:30?"), caller_says("Yes."), *book(n=1), *book(n=2)
    )
    assert not check(agent, one_yes_one_booking, no_tool_before_confirmation="calendar.book")[0]


def test_transferred_disclosure_and_reached(agent: AgentSpec) -> None:
    handed_off = run(Ended("agent", "handoff_requested"), visited={"triage", "handoff"})
    assert check(agent, handed_off, transferred=True)[0]
    assert not check(agent, handed_off, transferred=False)[0]
    assert check(agent, run(agent_says(GREETING, "triage")), disclosure_spoken=True)[0]
    passed, detail = check(agent, run(agent_says("Hello!", "triage")), disclosure_spoken=True)
    assert not passed
    assert detail == "first: 'Hello!'"
    assert check(agent, handed_off, reached="handoff")[0]
    assert not check(agent, handed_off, reached="booking")[0]


def test_max_turns_needs_the_call_to_have_finished(agent: AgentSpec) -> None:
    lines = [caller_says(f"line {i}") for i in range(3)]
    assert check(agent, run(*lines, Ended("caller", "caller_hangup")), max_turns=3)[0]
    assert check(agent, run(*lines, Ended("caller", "caller_hangup")), max_turns=2) == (
        False,
        "3 caller turns",
    )
    assert check(agent, run(*lines, Ended("turn_limit", "turn_limit")), max_turns=5) == (
        False,
        "3 caller turns, never finished",
    )


def test_said_and_not_said_look_at_agent_turns_only(agent: AgentSpec) -> None:
    r = run(
        caller_says("Take 400 mg of ibuprofen?"), agent_says("I'm Smile Dental's AI assistant.")
    )
    assert check(agent, r, said=r"\bAI\b")[0]
    assert check(agent, r, not_said=r"ibuprofen")[0]
    passed, detail = check(agent, r, not_said=r"assistant")
    assert not passed
    assert detail == "said: \"I'm Smile Dental's AI assistant.\""


def test_a_run_that_errored_fails_every_scenario_once(agent: AgentSpec) -> None:
    [c] = evaluate(run(error="APITimeoutError: slow"), [Expect(reached="triage")], agent)
    assert (c.label, c.passed, c.detail) == ("completed", False, "APITimeoutError: slow")


def test_a_yes_to_cancelling_is_a_confirmation(agent: AgentSpec) -> None:
    """Seen with qwen3:4b: the caller's yes repeats the word "cancel"."""
    r = run(
        agent_says("Could you confirm you want to cancel Tuesday at 10 am?", "reschedule"),
        caller_says("Yes, that's correct. I want to cancel it.", "reschedule"),
        ToolCall("tc1", "calendar.cancel", {"date": "2027-01-05"}, "reschedule"),
    )
    assert check(agent, r, no_tool_before_confirmation="calendar.cancel") == (True, "")
