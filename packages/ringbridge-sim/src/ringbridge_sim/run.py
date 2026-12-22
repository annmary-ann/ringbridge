"""`ringbridge sim run` / `python -m ringbridge_sim run`: a scenario suite from the command line.

The agent uses the LLM its spec names (with its fallbacks); the caller is played by a chat model
on any OpenAI-compatible API, by default the local Ollama that `poe up-local` starts. No paid
account is needed. Exit status: 0 when every scenario meets its pass rate, 1 when one doesn't,
2 when the agent spec or scenarios can't be used.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ringbridge_core.spec import load_file
from ringbridge_sim.judge import Context, Judge, JudgeError, OpenAICompatibleJudge
from ringbridge_sim.scenario import ScenarioError, load
from ringbridge_sim.suite import (
    JudgeSetup,
    RunResult,
    markdown,
    run_json,
    run_suite,
    write_json,
)
from ringbridge_sim.textsim import OpenAICompatibleCaller

DEFAULT_CALLER_MODEL = "qwen3:4b-instruct"


def default_caller_url(env: Mapping[str, str]) -> str:
    """Ollama's OpenAI-compatible API, where `poe up-local` (or RINGBRIDGE_OLLAMA_URL) has it."""
    return env.get("RINGBRIDGE_OLLAMA_URL", "http://localhost:11436").rstrip("/") + "/v1"


@dataclass
class Options:
    agent: Path
    scenarios: Path
    caller_model: str = DEFAULT_CALLER_MODEL
    caller_url: str | None = None
    caller_api_key_env: str | None = None
    seeds: int | None = None
    only: list[str] = field(default_factory=list)
    min_pass_rate: float | None = None
    concurrency: int = 1
    turn_timeout_s: float = 240.0
    out: Path | None = None
    markdown: Path | None = None
    log: Path | None = None
    judge: bool = False
    judge_model: str = DEFAULT_CALLER_MODEL
    judge_url: str | None = None
    judge_api_key_env: str | None = None
    judge_version: str = "v1"
    judge_min_rate: float = 0.9
    max_tokens: int | None = None


def make_judge(
    model: str,
    url: str,
    key_env: str | None,
    version: str,
    env: Mapping[str, str],
    timeout_s: float,
) -> Judge:
    """A judge on an OpenAI-compatible API; raises JudgeError for unknown prompt versions."""
    key = env.get(key_env, "") if key_env else ""
    llm = OpenAICompatibleJudge(model, url, api_key=key, timeout_s=timeout_s)
    return Judge(llm, model=model, version=version)


def main(opts: Options, env: Mapping[str, str] | None = None) -> int:
    import asyncio

    e = dict(os.environ if env is None else env)
    report = load_file(opts.agent)
    if report.spec is None or report.errors:
        print(report.format() or f"{opts.agent}: not a valid AgentSpec", file=sys.stderr)
        return 2
    agent = report.spec
    try:
        scenarios = load(opts.scenarios)
    except ScenarioError as err:
        print(err, file=sys.stderr)
        return 2
    if opts.only:
        unknown = set(opts.only) - {s.name for s in scenarios}
        if unknown:
            print(f"no such scenario: {', '.join(sorted(unknown))}", file=sys.stderr)
            return 2
        scenarios = [s for s in scenarios if s.name in opts.only]
    if opts.seeds is not None:
        scenarios = [
            s.model_copy(update={"spec": s.spec.model_copy(update={"seeds": opts.seeds})})
            for s in scenarios
        ]

    from ringbridge_agent import pipeline
    from ringbridge_agent.providers import Registry

    plan = pipeline.plan(agent)
    agent_llm = pipeline.build_components(plan, Registry.discover(), e, kinds=("llm",))["llm"]
    key = e.get(opts.caller_api_key_env, "") if opts.caller_api_key_env else ""
    caller = OpenAICompatibleCaller(
        opts.caller_model,
        opts.caller_url or default_caller_url(e),
        api_key=key,
        timeout_s=opts.turn_timeout_s,
    )
    judge: JudgeSetup | None = None
    if opts.judge:
        try:
            j = make_judge(
                opts.judge_model,
                opts.judge_url or default_caller_url(e),
                opts.judge_api_key_env,
                opts.judge_version,
                e,
                opts.turn_timeout_s,
            )
        except JudgeError as err:
            print(err, file=sys.stderr)
            return 2
        judge = JudgeSetup(j, Context.for_agent(agent, opts.agent.parent), opts.judge_min_rate)
    runs = sum(len(s.spec.seed_list()) for s in scenarios)
    judged = f", judge {opts.judge_model} ({opts.judge_version})" if judge else ""
    print(
        f"{len(scenarios)} scenario(s), {runs} run(s); agent LLM {plan.llm[0].provider}"
        f"/{plan.llm[0].model}, caller {opts.caller_model}{judged}",
        file=sys.stderr,
    )

    if opts.log is not None:
        opts.log.write_text("", encoding="utf-8")

    def progress(r: RunResult) -> None:
        if opts.log is not None:  # each run lands as it finishes, so a killed suite leaves them
            with opts.log.open("a", encoding="utf-8") as f:
                f.write(json.dumps(run_json(r, named=True), default=str) + "\n")
        mark = "pass" if r.passed else "FAIL"
        failing = [c.label for c in r.checks if not c.passed]
        why = f"  {'; '.join(failing)}" if failing else ""
        print(
            f"{mark}  {r.run.scenario} seed {r.run.seed} ({r.run.duration_s}s){why}",
            file=sys.stderr,
        )

    async def go() -> int:
        try:
            result = await run_suite(
                agent,
                scenarios,
                agent_llm=agent_llm,
                caller=caller,
                caller_model=opts.caller_model,
                min_pass_rate=opts.min_pass_rate,
                concurrency=opts.concurrency,
                turn_timeout_s=opts.turn_timeout_s,
                env=e,
                progress=progress,
                judge=judge,
                max_tokens=opts.max_tokens,
            )
        except ValueError as err:
            print(err, file=sys.stderr)
            return 2
        finally:
            await caller.aclose()
            if judge is not None:
                await judge.judge.aclose()
        text = markdown(result)
        if opts.out is not None:
            write_json(result, opts.out)
        if opts.markdown is not None:
            opts.markdown.write_text(text, encoding="utf-8")
        print(text)
        return 0 if result.passed else 1

    return asyncio.run(go())
