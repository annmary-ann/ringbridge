# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Summarise a spike run: per-stage latency from the worker, voice-to-voice from the caller.

  uv run --script analyze.py out/result-<room>.json out/metrics-<agent room>.jsonl

Voice-to-voice is measured by the caller from audio it really heard: from the end of its own
speech to the first agent audio. The worker reports what each model took. The remainder is
everything else: audio transport both ways, VAD, endpointing silence, and orchestration.
"""

from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path


def pct(values: list[float], q: float) -> float:
    s = sorted(values)
    return s[min(len(s) - 1, round(q * (len(s) - 1)))]


def row(name: str, values: list[float]) -> str:
    if not values:
        return f"| {name} | - | - | - | 0 |"
    return (
        f"| {name} | {statistics.median(values):.2f} | {pct(values, 0.95):.2f} "
        f"| {max(values):.2f} | {len(values)} |"
    )


def main(result_path: str, metrics_path: str) -> None:
    result = json.loads(Path(result_path).read_text())
    lines = [json.loads(x) for x in Path(metrics_path).read_text().splitlines() if x.strip()]
    by = {t: [m for m in lines if m.get("type") == t] for t in
          ("eou_metrics", "stt_metrics", "llm_metrics", "tts_metrics")}  # fmt: skip

    v2v = [t["voice_to_voice_s"] for t in result["turns"] if t["voice_to_voice_s"] is not None]
    eou = [m["end_of_utterance_delay"] for m in by["eou_metrics"]]
    stt = [m["duration"] for m in by["stt_metrics"]]
    llm = [m["ttft"] for m in by["llm_metrics"] if m["ttft"] >= 0]
    # The first TTS request is the greeting, which has no caller turn before it.
    tts = [m["ttfb"] for m in by["tts_metrics"]]
    replies_tts = tts[1:] if len(tts) > len(llm) else tts

    overhead = []
    for i, total in enumerate(v2v):
        if i < len(eou) and i < len(llm) and i < len(replies_tts):
            overhead.append(total - eou[i] - llm[i] - replies_tts[i])

    print(f"mode: {result['mode']}, turns answered: {len(v2v)}/{len(result['turns'])}")
    print(f"greeting heard after: {result.get('greeting_after_s')} s from dialling\n")
    print("| Stage (seconds) | p50 | p95 | max | n |")
    print("|---|---|---|---|---|")
    print(row("Voice-to-voice (heard by the caller)", v2v))
    print(row("End of utterance: silence wait + STT", eou))
    print(row("  of which STT request", stt))
    print(row("LLM time to first token", llm))
    print(row("TTS time to first audio (replies)", replies_tts))
    print(row("Everything else (transport, VAD, orchestration)", overhead))
    print(f"\nwhat the caller heard: {result.get('heard', '')[:300]}")


if __name__ == "__main__":
    main(*sys.argv[1:3])
