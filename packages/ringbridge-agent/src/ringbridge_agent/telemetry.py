"""OpenTelemetry for calls: one trace per call, plus latency and error metrics (ADR-0012, #14).

LiveKit Agents already traces each job (agent session, user and agent turns, STT, `llm_node`
with GenAI attributes, `tts_node`, function tools). Ringbridge adds a `ringbridge.call` span
with the call's ids, stores the trace id on the call record, and exports latency histograms and
tool and interruption counters.

Nothing is exported unless OTEL_EXPORTER_OTLP_ENDPOINT is set. Call content (what the caller and
agent said, tool payloads) stays out of traces unless RINGBRIDGE_TRACE_CONTENT=true: phone calls
carry personal data (ADR-0013), and a trace backend is rarely where it should live.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from opentelemetry import context, metrics, trace
from opentelemetry.metrics import Counter, Histogram
from opentelemetry.trace import StatusCode

log = logging.getLogger("ringbridge.agent.telemetry")

TRACER = "ringbridge.agent"

# Per-turn numbers from LiveKit's ChatMessage.metrics (seconds) -> metric name (milliseconds).
_TURN_METRICS = {
    "user": {"transcription_delay": "stt_ms", "end_of_turn_delay": "eou_delay_ms"},
    "assistant": {
        "llm_node_ttft": "llm_ttft_ms",
        "tts_node_ttfb": "tts_ttfb_ms",
        "e2e_latency": "voice_to_voice_ms",
    },
}


def turn_metrics(role: str, report: Mapping[str, Any] | None) -> list[tuple[str, float]]:
    """(name, milliseconds) pairs from one chat message's metrics report."""
    if not report:
        return []
    names = _TURN_METRICS.get(role, {})
    return [
        (name, float(report[key]) * 1000)
        for key, name in names.items()
        if isinstance(report.get(key), (int, float)) and report[key] >= 0
    ]


@dataclass(frozen=True)
class Instruments:
    latency: Histogram
    tool_calls: Counter
    interruptions: Counter

    def record_turn(self, name: str, ms: float, agent: str) -> None:
        self.latency.record(ms, {"stage": name, "agent": agent})

    def record_tool(self, tool: str, ok: bool, agent: str) -> None:
        self.tool_calls.add(1, {"tool": tool, "ok": ok, "agent": agent})

    def record_interruption(self, agent: str) -> None:
        self.interruptions.add(1, {"agent": agent})


@functools.cache
def instruments() -> Instruments:
    meter = metrics.get_meter(TRACER)
    return Instruments(
        latency=meter.create_histogram(
            "ringbridge.turn.latency",
            unit="ms",
            description="Per-turn latency by stage: stt_ms, eou_delay_ms, llm_ttft_ms, "
            "tts_ttfb_ms, voice_to_voice_ms",
        ),
        tool_calls=meter.create_counter(
            "ringbridge.tool.calls", description="Tool calls, labelled ok=true/false"
        ),
        interruptions=meter.create_counter(
            "ringbridge.turn.interruptions", description="Agent turns cut off by the caller"
        ),
    )


def setup(env: Mapping[str, str]) -> bool:
    """Export traces over OTLP/HTTP if OTEL_EXPORTER_OTLP_ENDPOINT is set, and metrics if
    OTEL_EXPORTER_OTLP_METRICS_ENDPOINT is (Jaeger takes traces only). Idempotent per process
    (each call runs in its own LiveKit job process). Returns whether tracing is on."""
    endpoint = env.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").rstrip("/")
    if not endpoint:
        return False
    return _setup(
        endpoint,
        env.get("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", ""),
        env.get("OTEL_SERVICE_NAME", "ringbridge-agent"),
        env.get("RINGBRIDGE_TRACE_CONTENT", "").lower() == "true",
    )


@functools.cache
def _setup(endpoint: str, metrics_endpoint: str, service: str, content: bool) -> bool:
    from livekit.agents import telemetry
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create({"service.name": service})
    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(f"{endpoint}/v1/traces"))
    )
    trace.set_tracer_provider(tracer_provider)
    # LiveKit's spans go to the same provider; call content only if explicitly allowed.
    telemetry.set_tracer_provider(tracer_provider, allow_pii=content)
    if metrics_endpoint:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

        reader = PeriodicExportingMetricReader(
            OTLPMetricExporter(metrics_endpoint), export_interval_millis=15_000
        )
        metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=[reader]))
    log.info("tracing on", extra={"endpoint": endpoint, "content": content})
    return True


def flush(timeout_ms: int = 5000) -> None:
    """Send what is buffered; a job process may exit right after the call."""
    for provider in (trace.get_tracer_provider(), metrics.get_meter_provider()):
        force_flush = getattr(provider, "force_flush", None)
        if force_flush is not None:
            try:
                force_flush(timeout_ms)
            except Exception as e:  # telemetry must never break a call
                log.debug("flush failed", extra={"error": repr(e)})


def trace_id_hex(span: trace.Span) -> str | None:
    ctx = span.get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else None


class CallTrace:
    """The `ringbridge.call` span: started when the call arrives and made current, so LiveKit's
    session and turn spans nest under it; ended with the call's outcome when it finishes."""

    def __init__(self, room: str) -> None:
        self.span = trace.get_tracer(TRACER).start_span(
            "ringbridge.call", attributes={"livekit.room": room}
        )
        self._token: object | None = context.attach(trace.set_span_in_context(self.span))
        self._ended = False

    @property
    def trace_id(self) -> str | None:
        return trace_id_hex(self.span)

    def annotate(self, **attributes: str | int | bool | None) -> None:
        self.span.set_attributes(
            {f"ringbridge.{k}": v for k, v in attributes.items() if v is not None}
        )

    def detach(self) -> None:
        """Leave the span's context; only in the task that attached it."""
        if self._token is not None:
            context.detach(self._token)  # type: ignore[arg-type]
            self._token = None

    def end(self, reason: str, *, failed: bool = False) -> None:
        if self._ended:
            return
        self._ended = True
        self.annotate(end_reason=reason)
        if failed:
            self.span.set_status(StatusCode.ERROR, reason)
        self.span.end()
        flush()
