"""Control-plane client, event reporting and per-call decisions. No LiveKit, no server."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml

from ringbridge_agent import call
from ringbridge_agent.controlplane import ControlPlane, Route, RoutedAgent
from ringbridge_agent.providers import Registry
from ringbridge_agent.reporting import EventReporter
from ringbridge_agent.worker import WorkerSettings

EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "dental-clinic" / "agent.yaml"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def example_spec(**voice: Any) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    data["spec"]["voice"].update(voice)
    return data


def route(
    action: str = "answer", spec: dict[str, Any] | None = None, reason: str | None = None
) -> Route:
    agent = RoutedAgent("a1", "smile", "v1", 1, spec if spec is not None else example_spec())
    return Route("c1", action, reason, agent if action == "answer" else None, "+919800000001")


# ------------------------------------------------------------------ numbers


@pytest.mark.parametrize(
    ("kind", "attributes", "metadata", "expected"),
    [
        ("sip", {"sip.trunkPhoneNumber": "+914842000123", "sip.phoneNumber": "+91980"}, "",
         call.Numbers("+914842000123", "+91980")),
        ("sip", {}, "", None),
        ("web", {}, json.dumps({"to_number": "+914842000123"}),
         call.Numbers("+914842000123", None)),
        ("web", {}, json.dumps({"to_number": "+1", "from_number": "+2"}), call.Numbers("+1", "+2")),
        ("web", {}, "", None),
        ("web", {}, "not json", None),
        ("web", {}, "[1, 2]", None),
    ],
)  # fmt: skip
def test_numbers_for(kind: str, attributes: dict[str, str], metadata: str, expected: Any) -> None:
    assert call.numbers_for(kind, attributes, metadata) == expected


# ------------------------------------------------------------------ prepare

REGISTRY = Registry.discover()


def test_answer_when_routed_and_runnable() -> None:
    decision = call.prepare(route(), REGISTRY)
    assert isinstance(decision, call.Answer)
    assert decision.spec.metadata.name == "smile-dental-receptionist"
    assert [r.provider for r in decision.plan.llm] == ["ollama"]


def test_control_plane_rejection_is_passed_on() -> None:
    assert call.prepare(route("reject", reason="unknown_number"), REGISTRY) == call.Reject(
        "unknown_number"
    )


def test_agent_this_worker_cannot_run_is_rejected_fast() -> None:
    spec = example_spec(tts={"provider": "cartesia", "voice": "x"})
    decision = call.prepare(route(spec=spec), REGISTRY)
    assert isinstance(decision, call.Reject)
    assert decision.reason == "provider_unavailable"
    assert "no tts provider 'cartesia' is installed" in decision.detail


def test_spec_the_worker_does_not_understand_is_rejected() -> None:
    decision = call.prepare(route(spec={"apiVersion": "ringbridge.dev/v9"}), REGISTRY)
    assert isinstance(decision, call.Reject)
    assert decision.reason == "invalid_spec"


def test_greeting() -> None:
    answer = call.prepare(route(), REGISTRY)
    assert isinstance(answer, call.Answer)
    assert "AI assistant" in call.greeting(answer.spec)


@pytest.mark.parametrize(
    ("metric", "expected"),
    [
        ({"type": "llm_metrics", "ttft": 1.25}, [("llm_ttft_ms", 1250.0)]),
        ({"type": "llm_metrics", "ttft": -1}, []),
        ({"type": "tts_metrics", "ttfb": 0.3}, [("tts_ttfb_ms", 300.0)]),
        ({"type": "stt_metrics", "duration": 2.0}, [("stt_ms", 2000.0)]),
        ({"type": "stt_metrics", "duration": 0.0}, []),  # streaming STT reports no duration
        ({"type": "eou_metrics", "end_of_utterance_delay": 0.75}, [("eou_delay_ms", 750.0)]),
        ({"type": "vad_metrics"}, []),
    ],
)
def test_metric_points(metric: dict[str, Any], expected: list[Any]) -> None:
    got = call.metric_points(SimpleNamespace(**metric))
    assert [name for name, _ in got] == [name for name, _ in expected]
    assert [v for _, v in got] == pytest.approx([v for _, v in expected])


# ------------------------------------------------------------------ control plane client


class FakeServer:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.token_ttl = 900
        self.events_fail = 0

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if req.url.path == "/internal/auth/token":
            assert req.headers["authorization"] == "Bearer secret"
            n = sum(r.url.path == "/internal/auth/token" for r in self.requests)
            return httpx.Response(
                200, json={"token": f"t{n}", "expires_at": time.time() + self.token_ttl}
            )
        assert req.headers["authorization"].startswith("Bearer t")
        if req.url.path == "/internal/calls/inbound":
            return httpx.Response(
                201,
                json={
                    "call": {"id": "c9"},
                    "action": "answer",
                    "reason": None,
                    "agent": {"id": "a", "name": "n", "version_id": "v", "version": 2, "spec": {}},
                    "caller": {"number": "+1", "contact": None},
                },
            )
        if self.events_fail:
            self.events_fail -= 1
            return httpx.Response(503)
        n = len(json.loads(req.content)["events"])
        return httpx.Response(200, json={"accepted": n, "duplicates": [], "status": "in_progress"})


@pytest.mark.anyio
async def test_client_gets_a_token_and_reuses_it() -> None:
    server = FakeServer()
    cp = ControlPlane("http://cp", "secret", transport=httpx.MockTransport(server))
    r = await cp.route_inbound("call-1", "+914842000123", "+1")
    assert (r.call_id, r.action, r.agent and r.agent.version, r.caller_number) == (
        "c9",
        "answer",
        2,
        "+1",
    )
    await cp.send_events("c9", [{"x": 1}])
    paths = [q.url.path for q in server.requests]
    assert paths == ["/internal/auth/token", "/internal/calls/inbound", "/internal/calls/c9/events"]
    await cp.aclose()


@pytest.mark.anyio
async def test_client_refreshes_a_token_close_to_expiry() -> None:
    server = FakeServer()
    server.token_ttl = 30  # inside the refresh margin: every call refreshes
    cp = ControlPlane("http://cp", "secret", transport=httpx.MockTransport(server))
    await cp.send_events("c", [])
    await cp.send_events("c", [])
    assert sum(q.url.path == "/internal/auth/token" for q in server.requests) == 2
    await cp.aclose()


# ------------------------------------------------------------------ event reporter


class Recorder:
    def __init__(self, fail_times: int = 0) -> None:
        self.batches: list[list[dict[str, Any]]] = []
        self.fail_times = fail_times

    async def __call__(self, call_id: str, events: list[dict[str, Any]]) -> None:
        if self.fail_times:
            self.fail_times -= 1
            raise httpx.ConnectError("down")
        self.batches.append(list(events))


@pytest.mark.anyio
async def test_events_are_ordered_and_sent_in_batches() -> None:
    sent = Recorder()
    r = EventReporter("c1", sent, flush_interval_s=0.01, max_batch=2)
    r.start()
    r.call_started("+1", "+2")
    r.turn("agent", "Hello")
    r.turn("caller", "   ")  # empty transcripts are dropped
    r.metric("llm_ttft_ms", 812.34)
    assert r.call_ended("caller_hangup")
    assert not r.call_ended("worker_shutdown")  # only the first end counts
    assert await r.aclose()
    events = [e for b in sent.batches for e in b]
    assert [(e["type"], e["seq"]) for e in events] == [
        ("call.started", 0), ("turn", 1), ("metric", 2), ("call.ended", 3),
    ]  # fmt: skip
    assert all(len(b) <= 2 for b in sent.batches)
    assert events[2]["value"] == 812.3
    assert events[3]["reason"] == "caller_hangup"
    assert len({e["event_id"] for e in events}) == 4


@pytest.mark.anyio
async def test_failed_sends_are_retried_with_the_same_ids() -> None:
    sent = Recorder(fail_times=2)
    r = EventReporter("c1", sent, max_attempts=5)
    r.turn("agent", "Hi")
    assert await r.flush()
    assert [e["event_id"] for e in sent.batches[0]] == ["w0"]


@pytest.mark.anyio
async def test_undeliverable_events_are_reported_not_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    r = EventReporter("c1", Recorder(fail_times=99), max_attempts=2)
    r.turn("agent", "Hi")
    assert not await r.flush()
    assert any(rec.getMessage() == "call events not delivered" for rec in caplog.records)


@pytest.mark.anyio
async def test_background_loop_flushes_without_being_asked() -> None:
    sent = Recorder()
    r = EventReporter("c1", sent, flush_interval_s=0.01)
    r.start()
    r.turn("agent", "Hi")
    for _ in range(100):
        if sent.batches:
            break
        await asyncio.sleep(0.01)
    assert sent.batches
    await r.aclose()


# ------------------------------------------------------------------ settings


def test_worker_settings_need_the_secret() -> None:
    with pytest.raises(SystemExit, match="RINGBRIDGE_WORKER_TOKEN"):
        WorkerSettings.from_env({})
    s = WorkerSettings.from_env(
        {"RINGBRIDGE_WORKER_TOKEN": "x", "RINGBRIDGE_SERVER_URL": "http://cp:8088"}
    )
    assert (s.server_url, s.agent_name) == ("http://cp:8088", "ringbridge")
    assert "x" not in repr(s)


@pytest.mark.anyio
async def test_graph_events_are_reported() -> None:
    sent = Recorder()
    r = EventReporter("c1", sent)
    r.turn("caller", "I need a cleaning", node="triage")
    r.transition("triage", "booking", "new appointment")
    call_id = r.tool_call("calendar.book", {"details": "Priya"}, node="booking")
    r.tool_result(call_id, "calendar.book", True, "booked", 123.456)
    r.tool_result("tc9", "crm.lookup_contact", False, "timeout", 5000)
    assert await r.flush()
    events = sent.batches[0]
    assert events[0]["node"] == "triage"
    assert (events[1]["from_node"], events[1]["to_node"]) == ("triage", "booking")
    assert events[2]["tool_call_id"] == call_id == "tc2"
    assert events[2]["node"] == "booking"
    assert (events[3]["tool_call_id"], events[3]["ok"], events[3]["duration_ms"]) == (
        "tc2",
        True,
        123.5,
    )
    assert (events[4]["ok"], events[4]["result"], events[4]["error"]) == (False, None, "timeout")


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        (json.dumps({"call_id": "c7", "direction": "outbound"}), "c7"),
        (json.dumps({"call_id": "c7"}), None),  # not marked outbound
        (json.dumps({"to_number": "+1"}), None),  # an inbound web call
        ("", None),
        ("not json", None),
    ],
)
def test_outbound_call_id(metadata: str, expected: str | None) -> None:
    assert call.outbound_call_id(metadata) == expected


@pytest.mark.anyio
async def test_client_fetches_the_route_of_an_existing_call() -> None:
    server = FakeServer()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/internal/calls/c7/route":
            server.requests.append(req)
            agent = {"id": "a", "name": "n", "version_id": "v", "version": 1, "spec": {}}
            body = {"call": {"id": "c7"}, "action": "answer", "reason": None, "agent": agent}
            return httpx.Response(200, json=body | {"caller": {"number": None}})
        return server(req)

    cp = ControlPlane("http://cp", "secret", transport=httpx.MockTransport(handler))
    r = await cp.route_existing("c7")
    assert (r.call_id, r.action, r.agent and r.agent.version) == ("c7", "answer", 1)
    await cp.aclose()
