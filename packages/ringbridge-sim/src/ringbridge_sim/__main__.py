"""`python -m ringbridge_sim run|bench|report`: scenario suites and the latency benchmark.

  python -m ringbridge_sim run examples/dental-clinic/agent.yaml examples/dental-clinic/scenarios

  python -m ringbridge_sim bench examples/bench/fake-agent.yaml --runs 5 --out bench.json \\
      --budget overhead_ms:250:400
  python -m ringbridge_sim report bench.json

`bench` needs the control plane, LiveKit and an agent worker running. A missed `--budget`
(stage:p50_ms:p95_ms) makes it exit with status 1, which is how CI catches regressions.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from ringbridge_sim import bench, run, stats
from ringbridge_sim.caller import LiveKit
from ringbridge_sim.voice import CallerVoice, Espeak, SpeechApi


def _budget(text: str) -> stats.Budget:
    try:
        stage, p50, p95 = text.split(":")
        budget = stats.Budget(stage, float(p50), float(p95))
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{text}': use stage:p50_ms:p95_ms") from None
    if stage not in stats.STAGES:
        raise argparse.ArgumentTypeError(f"unknown stage '{stage}': {', '.join(stats.STAGES)}")
    return budget


def _turn(text: str) -> tuple[str, float | bool]:
    key, sep, value = text.partition("=")
    if not sep or not key:
        raise argparse.ArgumentTypeError(f"'{text}': use key=value, e.g. min_silence_s=0.3")
    if value.lower() in ("true", "false"):
        return key, value.lower() == "true"
    try:
        return key, float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{text}': the value must be a number") from None


def parser() -> argparse.ArgumentParser:
    env = os.environ.get
    p = argparse.ArgumentParser(prog="python -m ringbridge_sim", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser(
        "run", help="Run scenarios against an agent in text mode (docs/simulation.md)"
    )
    s.add_argument("agent", type=Path, help="The AgentSpec to test")
    s.add_argument("scenarios", type=Path, help="A scenario file, or a directory of them")
    s.add_argument("--caller-model", default=run.DEFAULT_CALLER_MODEL)
    s.add_argument(
        "--caller-url", help="OpenAI-compatible API for the caller (default: local Ollama)"
    )
    s.add_argument("--caller-api-key-env", help="Environment variable holding its API key")
    s.add_argument("--seeds", type=int, help="Runs per scenario, overriding each scenario's own")
    s.add_argument("--only", action="append", default=[], help="Run only this scenario")
    s.add_argument("--min-pass-rate", type=float, help="Overrides each scenario's pass_rate")
    s.add_argument("--concurrency", type=int, default=1, help="Calls at once (default 1)")
    s.add_argument("--turn-timeout", type=float, default=240, help="Seconds per model reply")
    s.add_argument("--out", type=Path, help="Write the full results, transcripts too, as JSON")
    s.add_argument("--markdown", type=Path, help="Write the Markdown report here too")
    s.add_argument("--log", type=Path, help="Append each run as a JSON line the moment it finishes")

    b = sub.add_parser("bench", help="Call an agent N times and measure latency")
    b.add_argument(
        "spec", type=Path, help="The AgentSpec to benchmark (its providers are measured)"
    )
    b.add_argument("--runs", type=int, default=5, help="Calls to place (default 5)")
    b.add_argument("--turns", type=int, default=len(bench.LINES), help="Caller lines per call")
    b.add_argument("--mode", choices=["web", "sip"], default="web")
    b.add_argument("--out", type=Path, help="Write the results here as JSON")
    b.add_argument("--label", default="", help="A name for this configuration in the report")
    b.add_argument("--hardware", default="", help="Describe the machine (default: detected)")
    b.add_argument("--budget", type=_budget, action="append", default=[], metavar="STAGE:P50:P95")
    b.add_argument(
        "--turn", type=_turn, action="append", default=[], metavar="KEY=VALUE",
        help="Override spec.voice.turn, e.g. --turn min_silence_s=0.3 (repeatable)",
    )  # fmt: skip
    b.add_argument("--server", default=env("RINGBRIDGE_SERVER_URL", "http://localhost:8088"))
    b.add_argument("--livekit-url", default=env("LIVEKIT_URL", "ws://127.0.0.1:7880"))
    b.add_argument("--reply-timeout", type=float, default=60, help="Seconds to wait for a reply")
    b.add_argument("--end-silence", type=float, default=1.2, help="Quiet that ends a reply (s)")
    b.add_argument("--sip-trunk-address", default="127.0.0.1:5060", help="SIP mode: dial via")
    b.add_argument("--caller-voice", choices=["espeak", "speech-api"], default="espeak")
    b.add_argument(
        "--speech-url", default=env("RINGBRIDGE_SPEECH_URL", "http://localhost:8089"),
        help="speech-api: an OpenAI-compatible server",
    )  # fmt: skip
    b.add_argument("--speech-model", default="speaches-ai/piper-en_US-amy-low")
    b.add_argument("--speech-voice", default="amy")

    r = sub.add_parser("report", help="Print results files as Markdown")
    r.add_argument("results", type=Path, nargs="+")
    return p


def _voice(a: argparse.Namespace) -> CallerVoice:
    if a.caller_voice == "espeak":
        return Espeak()
    key = os.environ.get("RINGBRIDGE_BENCH_SPEECH_API_KEY")
    return SpeechApi(a.speech_url, a.speech_model, a.speech_voice, key)


def main(argv: list[str] | None = None) -> int:
    a = parser().parse_args(argv)
    if a.command == "run":
        return run.main(
            run.Options(
                agent=a.agent,
                scenarios=a.scenarios,
                caller_model=a.caller_model,
                caller_url=a.caller_url,
                caller_api_key_env=a.caller_api_key_env,
                seeds=a.seeds,
                only=a.only,
                min_pass_rate=a.min_pass_rate,
                concurrency=a.concurrency,
                turn_timeout_s=a.turn_timeout,
                out=a.out,
                markdown=a.markdown,
                log=a.log,
            )
        )
    if a.command == "report":
        for path in a.results:
            print(bench.report(json.loads(path.read_text(encoding="utf-8"))), end="\n\n")
        return 0

    cfg = bench.Config(
        spec=a.spec,
        server=a.server,
        livekit=LiveKit(
            url=a.livekit_url,
            key=os.environ.get("LIVEKIT_API_KEY", LiveKit.key),
            secret=os.environ.get("LIVEKIT_API_SECRET", LiveKit.secret),
        ),
        runs=a.runs,
        lines=bench.LINES[: a.turns],
        mode=a.mode,
        label=a.label,
        hardware=a.hardware,
        reply_timeout_s=a.reply_timeout,
        end_silence_s=a.end_silence,
        sip_trunk_address=a.sip_trunk_address,
        turn=dict(a.turn),
    )
    result = asyncio.run(bench.run(cfg, _voice(a)))
    if a.out:
        a.out.parent.mkdir(parents=True, exist_ok=True)
        a.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(bench.report(result))
    problems = stats.check_budget(bench.summary_from(result), a.budget)
    for problem in problems:
        print(f"budget missed: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
