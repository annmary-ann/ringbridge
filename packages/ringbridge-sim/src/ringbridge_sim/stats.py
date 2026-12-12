"""Latency numbers from benchmark calls: per-exchange stages, percentiles, report and budget.

Pure functions over plain data, so they are tested without LiveKit or a control plane.

An *exchange* is one caller turn and the agent reply that follows it. For each one we have:

- what the worker measured (LiveKit's per-turn metrics, stored as call events):
  `stt_ms`, `eou_delay_ms` (end of speech to the turn being committed: silence wait,
  endpointing and the final transcript), `llm_ttft_ms`, `tts_ttfb_ms`, and LiveKit's own
  `voice_to_voice_ms` (end of speech to the first agent audio, as the worker sees it);
- what the scripted caller heard: `heard_ms`, from the last sample of its own speech to the first
  agent audio it received. This is the number a person on the line experiences.

Derived per exchange:

- `overhead_ms` = heard - end of turn - LLM first token - TTS first audio: everything that is
  neither a model nor a deliberate wait. It splits into
- `orchestration_ms` = the worker's voice-to-voice - end of turn - LLM - TTS: time spent inside
  the agent worker between the stages (Ringbridge and LiveKit Agents code), and
- `transport_ms` = heard - the worker's voice-to-voice: the audio's trip from the caller to the
  worker and back (WebRTC or SIP, jitter buffers, and the VAD's view of when speech ended).

With fake providers the models take ~0 ms, so these are the platform's own cost; CI checks
`orchestration_ms`, the part Ringbridge's code controls, against a budget.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

# Stages in report order, with a label for each.
STAGES: dict[str, str] = {
    "heard_ms": "Voice-to-voice, heard by the caller",
    "voice_to_voice_ms": "Voice-to-voice, measured by the worker",
    "eou_delay_ms": "End of turn (silence wait, endpointing, final transcript)",
    "stt_ms": "STT final transcript",
    "llm_ttft_ms": "LLM time to first token",
    "tts_ttfb_ms": "TTS time to first audio",
    "overhead_ms": "Overhead: everything but models and the turn wait",
    "orchestration_ms": "  of which orchestration inside the worker",
    "transport_ms": "  of which audio transport, caller to worker and back",
}
_MODELS = ("eou_delay_ms", "llm_ttft_ms", "tts_ttfb_ms")
_CALLER = ("stt_ms", "eou_delay_ms")
_AGENT = ("llm_ttft_ms", "tts_ttfb_ms", "voice_to_voice_ms")


def exchanges(events: Iterable[Mapping[str, Any]]) -> list[dict[str, float]]:
    """Worker metrics per exchange, from a call's stored events (`GET /v1/calls/{id}/events`).

    The worker sends each turn's metrics right after the turn itself, so a metric belongs to the
    turn before it. The greeting (an agent turn with no caller turn before it) is not an exchange.
    """
    out: list[dict[str, float]] = []
    current: dict[str, float] | None = None
    speaker: str | None = None
    for ev in sorted(events, key=lambda e: int(e["seq"])):
        payload = ev.get("payload") or {}
        if ev["type"] == "turn":
            speaker = payload.get("speaker")
            if speaker == "caller":
                if current is not None and not _has_reply(current):
                    out.pop()  # the caller spoke twice in a row: only the later turn got a reply
                current = {}
                out.append(current)
            continue
        if ev["type"] != "metric" or current is None:
            continue
        name, value = str(payload.get("name")), payload.get("value")
        if not isinstance(value, (int, float)):
            continue
        wanted = _CALLER if speaker == "caller" else _AGENT
        if name in wanted and name not in current:
            current[name] = float(value)
    return [x for x in out if _has_reply(x)]


def _has_reply(x: Mapping[str, float]) -> bool:
    return any(k in x for k in _AGENT)


def combine(
    worker: Sequence[Mapping[str, float]], heard_ms: Sequence[float | None]
) -> list[dict[str, float]]:
    """Pair worker metrics with what the caller heard, exchange by exchange, and add overhead.

    Exchanges the caller never heard a reply to, or heard one that started before it finished
    speaking (the agent talked over it), keep their worker metrics but get no `heard_ms`.
    """
    rows: list[dict[str, float]] = []
    for i, w in enumerate(worker):
        row = dict(w)
        stages = sum(row[k] for k in _MODELS) if all(k in row for k in _MODELS) else None
        worker_v2v = row.get("voice_to_voice_ms")
        if stages is not None and worker_v2v is not None:
            row["orchestration_ms"] = worker_v2v - stages
        heard = heard_ms[i] if i < len(heard_ms) else None
        if heard is not None and heard >= 0:
            row["heard_ms"] = heard
            if stages is not None:
                row["overhead_ms"] = heard - stages
            if worker_v2v is not None:
                row["transport_ms"] = heard - worker_v2v
        rows.append(row)
    return rows


def percentile(values: Sequence[float], q: float) -> float:
    """Linear-interpolated percentile, q in [0, 1]."""
    if not values:
        raise ValueError("no values")
    s = sorted(values)
    pos = q * (len(s) - 1)
    lo, hi = math.floor(pos), math.ceil(pos)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


@dataclass(frozen=True)
class StageStats:
    n: int
    p50: float
    p95: float
    max: float


@dataclass
class Summary:
    stages: dict[str, StageStats] = field(default_factory=dict)
    exchanges: int = 0
    unheard: int = 0  # exchanges with no usable caller measurement


def summarize(rows: Sequence[Mapping[str, float]]) -> Summary:
    summary = Summary(exchanges=len(rows), unheard=sum(1 for r in rows if "heard_ms" not in r))
    for stage in STAGES:
        values = [r[stage] for r in rows if stage in r]
        if values:
            summary.stages[stage] = StageStats(
                n=len(values),
                p50=percentile(values, 0.5),
                p95=percentile(values, 0.95),
                max=max(values),
            )
    return summary


@dataclass(frozen=True)
class Budget:
    """Upper limits in milliseconds for one stage."""

    stage: str
    p50: float
    p95: float


def check_budget(summary: Summary, budgets: Iterable[Budget]) -> list[str]:
    """Each budget that is missed or can't be checked, as a sentence. Empty means all met."""
    problems = []
    for b in budgets:
        s = summary.stages.get(b.stage)
        if s is None:
            problems.append(f"{b.stage}: no measurements")
            continue
        for name, limit, got in (("p50", b.p50, s.p50), ("p95", b.p95, s.p95)):
            if got > limit:
                problems.append(f"{b.stage} {name} {got:.0f} ms is over the {limit:.0f} ms budget")
    return problems


def markdown_table(summary: Summary) -> str:
    lines = ["| Stage | p50 (ms) | p95 (ms) | max (ms) | n |", "|---|--:|--:|--:|--:|"]
    for stage, label in STAGES.items():
        s = summary.stages.get(stage)
        if s is not None:
            lines.append(f"| {label} | {s.p50:.0f} | {s.p95:.0f} | {s.max:.0f} | {s.n} |")
    return "\n".join(lines)
