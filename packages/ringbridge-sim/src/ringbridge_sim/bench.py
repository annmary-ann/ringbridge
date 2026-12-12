"""Latency benchmark: publish an agent, call it N times with a scripted caller, report p50/p95.

Each run publishes the given AgentSpec to the control plane and points a benchmark number at
it, so any provider combination can be measured: the spec decides the providers, and the
agent worker's environment holds whatever keys they need. See docs/benchmarks/latency.md.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import yaml

from ringbridge_sim import stats
from ringbridge_sim.caller import CallPlan, CallResult, LiveKit, call
from ringbridge_sim.voice import CallerVoice

LINES = (
    "Hi, I would like to book an appointment.",
    "Tomorrow morning, if possible.",
    "My name is Priya Nair.",
    "Yes, ten o'clock is fine.",
    "Do you take walk-ins on Saturday?",
    "Thank you, goodbye.",
)
BENCH_TRUNK = "ringbridge-bench"
BENCH_NUMBER = "+15550100555"  # reserved fictional range
# Where the dev stack's SIP bridge and containers send from. Benchmarks run on the dev stack.
BENCH_TRUNK_ALLOW = ("127.0.0.0/8", "172.16.0.0/12")


@dataclass(frozen=True)
class Config:
    spec: Path
    server: str = "http://localhost:8088"
    livekit: LiveKit = field(default_factory=LiveKit)
    runs: int = 5
    lines: Sequence[str] = LINES
    mode: str = "web"
    number: str = BENCH_NUMBER
    label: str = ""
    hardware: str = ""
    reply_timeout_s: float = 60
    end_silence_s: float = 1.2
    pause_s: float = 1.0  # between calls, so the previous one is fully torn down
    sip_trunk_address: str = "127.0.0.1:5060"
    # Replace spec.voice.turn settings, e.g. {"min_silence_s": 0.3}, to compare turn-taking.
    turn: Mapping[str, float | bool] = field(default_factory=dict)


def load_spec(path: Path, turn: Mapping[str, float | bool] | None = None) -> dict[str, Any]:
    """The spec as a dict, with any turn-taking overrides applied."""
    doc: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    if turn:
        voice = doc.setdefault("spec", {}).setdefault("voice", {})
        voice["turn"] = {**(voice.get("turn") or {}), **turn}
    return doc


class ControlPlane:
    """The few control-plane calls the benchmark needs."""

    def __init__(self, server: str, http: httpx.AsyncClient | None = None) -> None:
        self.http = http or httpx.AsyncClient(base_url=server, timeout=30)

    async def _req(self, method: str, path: str, **kw: Any) -> Any:
        r = await self.http.request(method, path, **kw)
        if r.is_error:
            raise RuntimeError(f"{method} {path}: {r.status_code} {r.text[:500]}")
        return r.json() if r.content else None

    async def publish(self, doc: Mapping[str, Any]) -> dict[str, Any]:
        """Publish the spec as its agent's next version (unchanged specs keep their version)."""
        name = doc["metadata"]["name"]
        agents = await self._req("GET", "/v1/agents", params={"limit": 200})
        agent = next((a for a in agents if a["name"] == name), None)
        if agent is None:
            agent = await self._req("POST", "/v1/agents", json={"name": name})
        version: dict[str, Any] = await self._req(
            "POST",
            f"/v1/agents/{agent['id']}/versions",
            content=yaml.safe_dump(dict(doc), sort_keys=False).encode(),
            headers={"content-type": "application/yaml"},
        )
        return {"id": agent["id"], "name": name, "version": version["version"]}

    async def point_number(self, number: str, agent_id: str) -> None:
        """Make `number` (on the benchmark trunk) answer with the agent's latest version."""
        trunks = await self._req("GET", "/v1/sip-trunks")
        trunk = next((t for t in trunks if t["name"] == BENCH_TRUNK), None)
        if trunk is None:
            trunk = await self._req(
                "POST",
                "/v1/sip-trunks",
                json={
                    "name": BENCH_TRUNK,
                    "direction": "inbound",
                    "allowed_addresses": list(BENCH_TRUNK_ALLOW),
                },
            )
        numbers = await self._req("GET", "/v1/phone-numbers")
        existing = next((n for n in numbers if n["e164"] == number), None)
        binding = {"agent_id": agent_id, "pinned_version": None}
        if existing is None:
            body = {"e164": number, "sip_trunk_id": trunk["id"]} | binding
            await self._req("POST", "/v1/phone-numbers", json=body)
        else:
            await self._req("PATCH", f"/v1/phone-numbers/{existing['id']}", json=binding)

    async def finished_call(
        self, number: str, since: datetime, timeout_s: float = 30
    ) -> dict[str, Any]:
        """The call to `number` placed after `since`, once it has ended and its events are in."""
        deadline = time.monotonic() + timeout_s
        while True:
            calls = await self._req("GET", "/v1/calls", params={"limit": 20})
            mine = [
                c
                for c in calls
                if c["to_number"] == number and datetime.fromisoformat(c["created_at"]) >= since
            ]
            if mine and mine[0]["ended_at"]:
                return dict(mine[0])
            if time.monotonic() > deadline:
                state = mine[0]["status"] if mine else "no call recorded"
                raise TimeoutError(f"the benchmark call did not finish in {timeout_s} s ({state})")
            await asyncio.sleep(0.5)

    async def events(self, call_id: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = await self._req("GET", f"/v1/calls/{call_id}/events")
        return out

    async def aclose(self) -> None:
        await self.http.aclose()


async def run(cfg: Config, voice: CallerVoice, log: Any = print) -> dict[str, Any]:
    """Every run's exchanges and the summary, as a JSON-ready dict."""
    doc = load_spec(cfg.spec, cfg.turn)
    cp = ControlPlane(cfg.server)
    try:
        agent = await cp.publish(doc)
        await cp.point_number(cfg.number, agent["id"])
        log(f"agent {agent['name']} v{agent['version']} answers {cfg.number}")
        plan = CallPlan(
            lines=cfg.lines,
            to_number=cfg.number,
            mode=cfg.mode,
            reply_timeout_s=cfg.reply_timeout_s,
            end_silence_s=cfg.end_silence_s,
            sip_trunk_address=cfg.sip_trunk_address,
        )
        runs: list[dict[str, Any]] = []
        for i in range(cfg.runs):
            since = datetime.now(UTC) - timedelta(seconds=2)  # clock skew with the DB
            heard = await call(cfg.livekit, plan, voice)
            record = await cp.finished_call(cfg.number, since)
            rows = stats.combine(
                stats.exchanges(await cp.events(record["id"])), [t.heard_ms for t in heard.turns]
            )
            runs.append(_run_record(record, heard, rows))
            answered = sum(1 for t in heard.turns if t.heard_ms is not None)
            log(f"run {i + 1}/{cfg.runs}: {answered}/{len(heard.turns)} replies heard")
            await asyncio.sleep(cfg.pause_s)
    finally:
        await cp.aclose()

    summary = stats.summarize([row for r in runs for row in r["exchanges"]])
    return {
        "meta": {
            "label": cfg.label or agent["name"],
            "date": datetime.now(UTC).isoformat(timespec="seconds"),
            "mode": cfg.mode,
            "agent": agent,
            # Providers and turn-taking measured. No secrets: keys live in env vars.
            "voice": doc.get("spec", {}).get("voice", {}),
            "hardware": cfg.hardware or hardware(),
            "runs": cfg.runs,
            "lines": list(cfg.lines),
        },
        "summary": {
            "exchanges": summary.exchanges,
            "unheard": summary.unheard,
            "stages": {k: asdict(v) for k, v in summary.stages.items()},
        },
        "runs": runs,
    }


def _run_record(
    record: dict[str, Any], heard: CallResult, rows: list[dict[str, float]]
) -> dict[str, Any]:
    return {
        "call_id": record["id"],
        "status": record["status"],
        "end_reason": record["end_reason"],
        "greeting_ms": heard.greeting_ms,
        "heard": [asdict(t) for t in heard.turns],
        "exchanges": rows,
    }


def summary_from(result: dict[str, Any]) -> stats.Summary:
    s = result["summary"]
    return stats.Summary(
        stages={k: stats.StageStats(**v) for k, v in s["stages"].items()},
        exchanges=s["exchanges"],
        unheard=s["unheard"],
    )


def report(result: dict[str, Any]) -> str:
    """One results file as Markdown: what was measured, on what, and the table."""
    m = result["meta"]
    voice = m["voice"]

    def provider(kind: str) -> str:
        ref = voice.get(kind, {})
        model = ref.get("model")
        return f"{ref.get('provider', '?')}" + (f" ({model})" if model else "")

    turn = voice.get("turn", {})
    s = summary_from(result)
    lines = [
        f"### {m['label']}",
        "",
        f"- Date: {m['date'][:10]}; {m['runs']} calls over {m['mode']}, "
        f"{s.exchanges} exchanges ({s.unheard} without a usable caller measurement)",
        f"- STT {provider('stt')}, LLM {provider('llm')}, TTS {provider('tts')}",
        f"- Turn-taking: {json.dumps(turn) if turn else 'defaults'}",
        f"- Hardware: {m['hardware']}",
        "",
        stats.markdown_table(s),
    ]
    return "\n".join(lines)


def hardware() -> str:
    """CPU, cores and memory of the machine (or VM, or container host) running the benchmark."""
    cpu = platform.processor() or platform.machine()
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    mem = ""
    try:
        kb = int(Path("/proc/meminfo").read_text().split()[1])
        mem = f", {kb / 1024 / 1024:.0f} GB RAM"
    except (OSError, ValueError, IndexError):
        pass
    return f"{cpu}, {os.cpu_count()} logical CPUs{mem}, {platform.system()} {platform.release()}"
