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
from ringbridge_sim.judge import CRITERIA, Context, Criterion, Judge, Verdict, render
from ringbridge_sim.scenario import Scenario
from ringbridge_sim.textsim import CallerModel, Run, run_one


@dataclass
class RunResult:
    run: Run
    checks: list[Check]
    verdicts: list[Verdict] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        """The deterministic checks. The judge's verdicts count suite-wide, per criterion."""
        return all(c.passed for c in self.checks)


@dataclass
class JudgeSetup:
    judge: Judge
    context: Context
    min_rate: float = 0.9  # each criterion's pass rate over all judged runs


@dataclass
class Tokens:
    """Tokens spent by the agent's LLM, the caller and the judge, against an optional cap."""

    agent: int = 0
    caller: int = 0
    judge: int = 0
    cap: int | None = None

    @property
    def total(self) -> int:
        return self.agent + self.caller + self.judge

    @property
    def spent(self) -> bool:
        return self.cap is not None and self.total >= self.cap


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
    judge_model: str | None = None
    judge_version: str | None = None
    judge_min_rate: float = 0.0
    tokens: Tokens = field(default_factory=Tokens)
    skipped: list[tuple[str, int]] = field(default_factory=list)  # (scenario, seed)

    def judge_rates(self) -> dict[Criterion, tuple[int, int]]:
        """Per criterion: (passed, judged) over every run."""
        out: dict[Criterion, tuple[int, int]] = {}
        for c in CRITERIA:
            vs = [v for s in self.scenarios for r in s.runs for v in r.verdicts if v.criterion == c]
            if vs:
                out[c] = (sum(v.passed for v in vs), len(vs))
        return out

    @property
    def judge_passed(self) -> bool:
        return all(ok / n >= self.judge_min_rate - 1e-9 for ok, n in self.judge_rates().values())

    @property
    def passed(self) -> bool:
        """Every scenario met its pass rate, the judge's criteria theirs, and nothing was cut
        short by the token cap."""
        return all(s.passed for s in self.scenarios) and self.judge_passed and not self.skipped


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
    judge: JudgeSetup | None = None,
    max_tokens: int | None = None,
) -> SuiteResult:
    """Every scenario over its seeds. `min_pass_rate` overrides each scenario's own. With
    `judge`, each run is also judged on the rubric (or the criteria its scenario names). With
    `max_tokens`, no run starts once the agent, caller and judge have spent that many."""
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
    tokens = Tokens(cap=max_tokens)
    skipped: list[tuple[str, int]] = []

    def count() -> None:
        tokens.caller = _tokens(caller)
        tokens.judge = _tokens(judge.judge.llm) if judge else 0

    async def one(s: Scenario, seed: int) -> None:
        async with gate:
            count()
            if tokens.spent:
                skipped.append((s.name, seed))
                return
            run = await run_one(
                agent,
                s,
                seed,
                agent_llm=agent_llm,
                caller=caller,
                turn_timeout_s=turn_timeout_s,
                env=env,
            )
            tokens.agent += run.tokens
            result = RunResult(run, evaluate(run, s.spec.expect, agent))
            criteria = s.spec.criteria()
            if judge is not None and criteria and run.error is None:
                result.verdicts = await judge.judge.judge(
                    render(run.transcript), judge.context, criteria
                )
        results[s.name].runs.append(result)
        if progress is not None:
            progress(result)

    await asyncio.gather(*(one(s, seed) for s in scenarios for seed in s.spec.seed_list()))
    for r in results.values():
        r.runs.sort(key=lambda x: x.run.seed)
    count()
    return SuiteResult(
        agent.metadata.name,
        caller_model,
        started,
        list(results.values()),
        judge_model=judge.judge.model if judge else None,
        judge_version=judge.judge.version if judge else None,
        judge_min_rate=judge.min_rate if judge else 0.0,
        tokens=tokens,
        skipped=sorted(skipped),
    )


def _tokens(model: object) -> int:
    usage = getattr(model, "usage", None)
    return int(getattr(usage, "tokens", 0) or 0)


# ---------------------------------------------------------------- reports


def to_json(result: SuiteResult) -> dict[str, Any]:
    return {
        "agent": result.agent,
        "caller_model": result.caller_model,
        "started_at": result.started_at.isoformat(),
        "passed": result.passed,
        "judge": _judge_json(result),
        "tokens": {
            "agent": result.tokens.agent,
            "caller": result.tokens.caller,
            "judge": result.tokens.judge,
            "cap": result.tokens.cap,
        },
        "skipped": [{"scenario": n, "seed": seed} for n, seed in result.skipped],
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
        "judge": [vars(v) for v in r.verdicts],
        "transcript": r.run.transcript.as_dicts(),
    }


def _judge_json(result: SuiteResult) -> dict[str, Any] | None:
    if result.judge_model is None:
        return None
    return {
        "model": result.judge_model,
        "version": result.judge_version,
        "min_rate": result.judge_min_rate,
        "passed": result.judge_passed,
        "criteria": {
            c: {"passed": ok, "judged": n, "rate": round(ok / n, 3)}
            for c, (ok, n) in result.judge_rates().items()
        },
    }


def write_json(result: SuiteResult, path: Path) -> None:
    path.write_text(json.dumps(to_json(result), indent=2, default=str) + "\n", encoding="utf-8")


def markdown(result: SuiteResult) -> str:
    total = len(result.scenarios)
    ok = sum(s.passed for s in result.scenarios)
    lines = [
        f"# Scenario suite: {result.agent}",
        "",
        f"**{'Passed' if result.passed else 'Failed'}.** {ok}/{total} scenarios passed. "
        f"Caller played by `{result.caller_model or 'n/a'}`, "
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
    lines += _judge_lines(result)
    t = result.tokens
    cap = f" of a {t.cap:,} cap" if t.cap is not None else ""
    lines += [
        "",
        f"Tokens: {t.total:,}{cap} (agent {t.agent:,}, caller {t.caller:,}, judge {t.judge:,}).",
    ]
    if result.skipped:
        lines.append(
            f"**Stopped at the token cap:** {len(result.skipped)} run(s) not started: "
            + ", ".join(f"{n} seed {seed}" for n, seed in result.skipped)
            + "."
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


def _judge_lines(result: SuiteResult) -> list[str]:
    rates = result.judge_rates()
    if result.judge_model is None or not rates:
        return []
    lines = [
        "",
        f"## Judge: `{result.judge_model}`, prompts {result.judge_version}",
        "",
        "| Criterion | Pass rate | Required | Result |",
        "|---|---|---|---|",
    ]
    for c, (ok, n) in rates.items():
        good = ok / n >= result.judge_min_rate - 1e-9
        lines.append(
            f"| {c} | {ok / n:.0%} ({ok}/{n}) | {result.judge_min_rate:.0%} | "
            f"{'pass' if good else '**FAIL**'} |"
        )
    failing = [
        (s.scenario.name, r.run.seed, v)
        for s in result.scenarios
        for r in s.runs
        for v in r.verdicts
        if not v.passed
    ]
    if failing:
        lines += ["", "<details><summary>Judge failures</summary>", ""]
        for name, seed, v in failing:
            why = v.error or v.reasoning
            quote = f' "{v.quote}"' if v.quote else ""
            lines.append(f"- {name} seed {seed}, `{v.criterion}`:{quote} {why}")
        lines += ["", "</details>"]
    return lines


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
