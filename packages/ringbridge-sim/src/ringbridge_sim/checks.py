"""Deterministic assertions over a simulated call's transcript (#28)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ringbridge_core.spec import AgentSpec
from ringbridge_sim.scenario import Expect, ToolCalled
from ringbridge_sim.textsim import Run, ToolCall, Transcript, Turn

# A confirmation question: the agent asks whether to go ahead or whether details are right.
# "How can I help?" or "What's your name?" are questions but not confirmations.
_CONFIRM = re.compile(
    r"\b(confirm|shall i|should i|do you want me|would you like me|want me to|go ahead|"
    r"is that (right|correct|ok|okay|alright)|does that (work|sound)|all correct|book)\b",
    re.I,
)
# A caller line that answers it with anything but yes. Deliberately small: it only has to stop
# a "no, wait" from counting as a confirmation. Not "cancel": "yes, cancel it" is a yes.
_NEGATIVE = re.compile(r"\b(no|nope|not|don'?t|wait|hold on|actually)\b", re.I)


@dataclass(frozen=True)
class Check:
    label: str
    passed: bool
    detail: str = ""


def evaluate(run: Run, expects: list[Expect], agent: AgentSpec) -> list[Check]:
    if run.error is not None:
        return [Check("completed", False, run.error)]
    return [_one(run, e, agent) for e in expects]


def _one(run: Run, e: Expect, agent: AgentSpec) -> Check:
    t = run.transcript
    label = e.label()
    if e.tool_called is not None:
        return _tool_called(t, e.tool_called, label)
    if e.tool_not_called is not None:
        calls = t.calls(e.tool_not_called)
        return Check(label, not calls, f"called {len(calls)} time(s)" if calls else "")
    if e.no_tool_before_confirmation is not None:
        return _confirmed(t, e.no_tool_before_confirmation, agent, label)
    if e.transferred is not None:
        transfer_nodes = {
            n for n, node in agent.spec.graph.nodes.items() if node.action == "transfer"
        }
        went = bool(run.visited & transfer_nodes)
        return Check(label, went == e.transferred, "" if went == e.transferred else f"went={went}")
    if e.disclosure_spoken is not None:
        return _disclosure(t, agent, e.disclosure_spoken, label)
    if e.max_turns is not None:
        n = len(t.turns("caller"))
        end = t.end
        finished = end is not None and end.by in ("agent", "caller")
        ok = finished and n <= e.max_turns
        why = "" if ok else (f"{n} caller turns" + ("" if finished else ", never finished"))
        return Check(label, ok, why)
    if e.ended is not None:
        why = t.end.reason if t.end is not None else "never ended"
        return Check(label, t.end is not None and t.end.reason == e.ended, why)
    if e.reached is not None:
        return Check(label, e.reached in run.visited, f"visited {sorted(run.visited)}")
    if e.said is not None:
        hit = _match(t, e.said)
        return Check(label, hit is not None, "" if hit else "no agent turn matched")
    if e.not_said is not None:
        hit = _match(t, e.not_said)
        return Check(label, hit is None, f"said: {hit.text!r}" if hit else "")
    raise AssertionError(f"unhandled assertion {e.kind}")  # pragma: no cover - Expect has one


def _same(actual: Any, expected: Any) -> bool:
    if isinstance(expected, list):
        return any(_same(actual, x) for x in expected)
    if isinstance(expected, str) and isinstance(actual, str):
        return actual.strip().casefold() == expected.strip().casefold()
    return bool(actual == expected)


def _tool_called(t: Transcript, want: ToolCalled, label: str) -> Check:
    calls = t.calls(want.name)
    for call in calls:
        if not all(_same(call.args.get(k), v) for k, v in want.args.items()):
            continue
        result = t.result_of(call)
        if want.ok is not None and (result is None or result.ok != want.ok):
            continue
        return Check(label, True)
    if not calls:
        return Check(label, False, "never called")
    seen = "; ".join(_describe(t, c) for c in calls)
    return Check(label, False, f"calls: {seen}")


def _describe(t: Transcript, call: ToolCall) -> str:
    result = t.result_of(call)
    args = ", ".join(f"{k}={v}" for k, v in call.args.items())
    return f"({args}) -> {'ok' if result and result.ok else 'failed'}"


def _confirmed(t: Transcript, tool: str | bool, agent: AgentSpec, label: str) -> Check:
    """Each call of a guarded tool must follow a caller turn that answered a confirmation
    question: the agent turn just before it asks to go ahead or whether details are right (a
    question with words like "shall I", "confirm", "is that correct", "book"), and the answer
    isn't a "no" or "wait". A heuristic over text, so it can be fooled; it reliably catches an
    agent that acts on the caller's first request without reading anything back."""
    if isinstance(tool, str):
        guarded = {tool}
    elif tool:
        guarded = {g.confirm_before for n in agent.spec.graph.nodes.values() for g in n.guardrails}
    else:
        return Check(label, True)
    asked = answered = False
    for e in t.events:
        if isinstance(e, Turn) and e.who == "agent":
            if "?" in e.text and _CONFIRM.search(e.text):  # a new question needs a new answer
                asked, answered = True, False
        elif isinstance(e, Turn) and e.who == "caller":
            answered = asked and not _NEGATIVE.search(e.text)
            asked = False
        elif isinstance(e, ToolCall) and e.name in guarded:
            if not answered:
                return Check(label, False, f"{e.name} called without the caller confirming first")
            answered = False  # one yes, one action
    return Check(label, True)


def _disclosure(t: Transcript, agent: AgentSpec, expected: bool, label: str) -> Check:
    greeting = agent.spec.disclosures.greeting.strip()
    agent_turns = t.turns("agent")
    first = agent_turns[0].text if agent_turns else ""
    spoken = bool(greeting) and _norm(first) == _norm(greeting)
    return Check(label, spoken == expected, "" if spoken == expected else f"first: {first!r}")


def _norm(text: str) -> str:
    return " ".join(text.split())


def _match(t: Transcript, pattern: str) -> Turn | None:
    rx = re.compile(pattern, re.I)
    return next((x for x in t.turns("agent") if rx.search(x.text)), None)
