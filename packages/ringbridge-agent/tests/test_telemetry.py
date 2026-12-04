"""Call traces and metrics (#14), checked with OpenTelemetry's in-memory exporters."""

from __future__ import annotations

from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from ringbridge_agent import telemetry


@pytest.fixture
def spans(monkeypatch: pytest.MonkeyPatch) -> InMemorySpanExporter:
    """A provider of our own: the global one can only be set once per process."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)
    return exporter


def test_call_span_carries_the_call_and_nests_what_runs_inside(
    spans: InMemorySpanExporter,
) -> None:
    tr = telemetry.CallTrace("call-room-1")
    assert tr.trace_id is not None
    assert len(tr.trace_id) == 32
    # Anything started while the call span is current joins the same trace (LiveKit's
    # agent_session and turn spans do this).
    with trace.get_tracer_provider().get_tracer("livekit").start_as_current_span("agent_session"):
        pass
    tr.annotate(call_id="c1", agent="front-desk", agent_version=3, direction="inbound", gone=None)
    tr.detach()
    tr.end("caller_hangup")
    tr.end("worker_shutdown")  # only the first end counts

    finished = {s.name: s for s in spans.get_finished_spans()}
    call, child = finished["ringbridge.call"], finished["agent_session"]
    assert child.parent is not None
    assert child.parent.span_id == call.context.span_id
    assert format(call.context.trace_id, "032x") == tr.trace_id
    assert dict(call.attributes or {}) == {
        "livekit.room": "call-room-1",
        "ringbridge.call_id": "c1",
        "ringbridge.agent": "front-desk",
        "ringbridge.agent_version": 3,
        "ringbridge.direction": "inbound",
        "ringbridge.end_reason": "caller_hangup",
    }
    assert call.status.status_code == StatusCode.UNSET


def test_failed_calls_mark_the_span_as_an_error(spans: InMemorySpanExporter) -> None:
    tr = telemetry.CallTrace("call-room-2")
    tr.detach()
    tr.end("provider_error", failed=True)
    [call] = spans.get_finished_spans()
    assert call.status.status_code == StatusCode.ERROR
    assert call.status.description == "provider_error"


@pytest.mark.parametrize(
    ("role", "report", "expected"),
    [
        ("assistant", {"llm_node_ttft": 1.2, "tts_node_ttfb": 0.3, "e2e_latency": 2.5},
         [("llm_ttft_ms", 1200.0), ("tts_ttfb_ms", 300.0), ("voice_to_voice_ms", 2500.0)]),
        ("user", {"transcription_delay": 0.4, "end_of_turn_delay": 0.9, "llm_node_ttft": 9},
         [("stt_ms", 400.0), ("eou_delay_ms", 900.0)]),
        ("assistant", {"e2e_latency": -1}, []),  # not measured
        ("assistant", {"e2e_latency": "soon"}, []),
        ("user", None, []),
        ("system", {"e2e_latency": 1}, []),
    ],
)  # fmt: skip
def test_turn_metrics(role: str, report: dict[str, Any] | None, expected: list[Any]) -> None:
    got = telemetry.turn_metrics(role, report)
    assert [n for n, _ in got] == [n for n, _ in expected]
    assert [v for _, v in got] == pytest.approx([v for _, v in expected])


def test_instruments_record_latency_tools_and_interruptions() -> None:
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter("test")
    m = telemetry.Instruments(
        latency=meter.create_histogram("ringbridge.turn.latency", unit="ms"),
        tool_calls=meter.create_counter("ringbridge.tool.calls"),
        interruptions=meter.create_counter("ringbridge.turn.interruptions"),
    )
    m.record_turn("voice_to_voice_ms", 2500, "front-desk")
    m.record_turn("voice_to_voice_ms", 1500, "front-desk")
    m.record_tool("calendar.book", True, "front-desk")
    m.record_tool("calendar.book", False, "front-desk")
    m.record_interruption("front-desk")

    data = reader.get_metrics_data()
    assert data is not None
    found = {
        metric.name: metric.data.data_points
        for rm in data.resource_metrics
        for sm in rm.scope_metrics
        for metric in sm.metrics
    }
    [latency] = found["ringbridge.turn.latency"]
    assert (latency.count, latency.sum) == (2, 4000)  # type: ignore[union-attr]
    assert dict(latency.attributes or {}) == {"stage": "voice_to_voice_ms", "agent": "front-desk"}
    by_ok = {p.attributes["ok"]: p.value for p in found["ringbridge.tool.calls"]}  # type: ignore[index,union-attr]
    assert by_ok == {True: 1, False: 1}
    assert [p.value for p in found["ringbridge.turn.interruptions"]] == [1]  # type: ignore[union-attr]


def test_setup_is_off_without_an_endpoint() -> None:
    assert telemetry.setup({}) is False
    assert telemetry.setup({"OTEL_EXPORTER_OTLP_ENDPOINT": ""}) is False
