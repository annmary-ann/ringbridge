"""Run a scenario suite against an agent and report pass rates (#28)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ringbridge_core.spec import AgentSpec
from ringbridge_sim.checks import Check, evaluate
from ringbridge_sim.scenario import Scenario
from ringbridge_sim.textsim import CallerModel, Run, run_one


@dataclass
class RunResult:
    run: Run
    checks: list[Check]

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks)


@dataclass
class ScenarioResult:
    scenario: Scenario
    runs: list[RunResult] = field(default_factory=list)
    required: float = 1.0

    @property
    def pass_rate(self) -> float:
        return sum(r.passed for r in self.runs) / len(self.runs) if self.runs else 0.0

    @property
    def passed(self) -> bool:
        return bool(self.runs) and self.pass_rate >= self.required - 1e-9


@dataclass
class SuiteResult:
    agent: str
    caller_model: str
    started_at: datetime
    scenarios: list[ScenarioResult]

    @property
    def passed(self) -> bool:
        return all(s.passed for s in self.scenarios)


async def run_suite(
    agent: AgentSpec,
    scenarios: list[Scenario],
    *,
    agent_llm: Any,
    caller: CallerModel,
    caller_model: str = "",
    min_pass_rate: float | None = None,
    concurrency: int = 1,
    turn_timeout_s: float = 240.0,
    env: Mapping[str, str] | None = None,
    progress: Callable[[RunResult], None] | None = None,
) -> SuiteResult:
    """Every scenario over its seeds. `min_pass_rate` overrides each scenario's own."""
    for s in scenarios:
        if problems := s.problems(agent):
            raise ValueError(f"scenario {s.name}: " + "; ".join(problems))
    started = datetime.now(UTC)
    results = {
        s.name: ScenarioResult(
            s, required=s.spec.pass_rate if min_pass_rate is None else min_pass_rate
        )
        for s in scenarios
    }
    gate = asyncio.Semaphore(max(1, concurrency))

    async def one(s: Scenario, seed: int) -> None:
        async with gate:
            run = await run_one(
                agent,
                s,
                seed,
                agent_llm=agent_llm,
                caller=caller,
                turn_timeout_s=turn_timeout_s,
                env=env,
            )
        result = RunResult(run, evaluate(run, s.spec.expect, agent))
        results[s.name].runs.append(result)
        if progress is not None:
            progress(result)

    await asyncio.gather(*(one(s, seed) for s in scenarios for seed in s.spec.seed_list()))
    for r in results.values():
        r.runs.sort(key=lambda x: x.run.seed)
    return SuiteResult(agent.metadata.name, caller_model, started, list(results.values()))


# ---------------------------------------------------------------- reports


def to_json(result: SuiteResult) -> dict[str, Any]:
    return {
        "agent": result.agent,
        "caller_model": result.caller_model,
        "started_at": result.started_at.isoformat(),
        "passed": result.passed,
        "scenarios": [
            {
                "name": s.scenario.name,
                "description": s.scenario.metadata.description,
                "pass_rate": round(s.pass_rate, 3),
                "required": s.required,
                "passed": s.passed,
                "runs": [run_json(r) for r in s.runs],
            }
            for s in result.scenarios
        ],
    }


def run_json(r: RunResult, *, named: bool = False) -> dict[str, Any]:
    """One run as the JSON report has it; `named` adds the scenario (a line of `--log`)."""
    head: dict[str, Any] = {"scenario": r.run.scenario} if named else {}
    return head | {
        "seed": r.run.seed,
        "passed": r.passed,
        "duration_s": r.run.duration_s,
        "visited": sorted(r.run.visited),
        "checks": [vars(c) for c in r.checks],
        "transcript": r.run.transcript.as_dicts(),
    }


def write_json(result: SuiteResult, path: Path) -> None:
    path.write_text(json.dumps(to_json(result), indent=2, default=str) + "\n", encoding="utf-8")


def markdown(result: SuiteResult) -> str:
    total = len(result.scenarios)
    ok = sum(s.passed for s in result.scenarios)
    lines = [
        f"# Scenario suite: {result.agent}",
        "",
        f"{ok}/{total} scenarios passed. Caller played by `{result.caller_model or 'n/a'}`, "
        f"started {result.started_at:%Y-%m-%d %H:%M} UTC.",
        "",
        "| Scenario | Pass rate | Required | Result | Failing checks |",
        "|---|---|---|---|---|",
    ]
    for s in result.scenarios:
        failing = sorted({c.label for r in s.runs for c in r.checks if not c.passed})
        lines.append(
            f"| {s.scenario.name} | {s.pass_rate:.0%} ({sum(r.passed for r in s.runs)}/"
            f"{len(s.runs)}) | {s.required:.0%} | {'pass' if s.passed else '**FAIL**'} | "
            f"{', '.join(f'`{f}`' for f in failing) or ''} |"
        )
    failed = [(s, r) for s in result.scenarios for r in s.runs if not r.passed]
    if failed:
        lines += ["", "## Failed runs", ""]
        for s, r in failed:
            lines.append(f"### {s.scenario.name}, seed {r.run.seed}")
            lines.append("")
            for c in r.checks:
                if not c.passed:
                    lines.append(f"- `{c.label}`: {c.detail or 'failed'}")
            lines += ["", "```", *_transcript_lines(r.run), "```", ""]
    return "\n".join(lines).rstrip() + "\n"


def _transcript_lines(run: Run) -> list[str]:
    out = []
    for e in run.transcript.as_dicts():
        kind = e["type"]
        if kind == "turn":
            out.append(f"{e['who']:>6}: {e['text']}")
        elif kind == "tool_call":
            args = ", ".join(f"{k}={v}" for k, v in e["args"].items())
            out.append(f"  tool > {e['name']}({args})")
        elif kind == "tool_result":
            out.append(f"  tool < {'ok' if e['ok'] else 'ERR'}: {e['text']}")
        elif kind == "held":
            args = ", ".join(f"{k}={v}" for k, v in e["args"].items())
            out.append(f"  held > {e['name']}({args}) by {e['guardrail']}: {e['text']}")
        elif kind == "intent":
            out.append(f"  intent > {e['intent']}: {e['action']}")
        elif kind == "transition":
            out.append(f"  step > {e['from_node']} -> {e['to_node']}")
        elif kind == "handoff":
            out.append(f"  handoff > {e['mode']} to {e['to']}: {e['outcome']}")
        elif kind == "message":
            out.append(f"  message > {e['name']} ({e['number']}): {e['message']}")
        elif kind == "end":
            out.append(f"   end : {e['by']} ({e['reason']})")
    return out
