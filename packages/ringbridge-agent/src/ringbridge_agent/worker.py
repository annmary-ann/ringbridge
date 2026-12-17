"""The Ringbridge agent worker: answers calls LiveKit dispatches to it.

Per call: find the dialled number, ask the control plane which agent version answers, check
this worker can run it, warm up the models, greet with the disclosure, talk, and report
everything as call events. `python -m ringbridge_agent start` runs it (docs/agent-worker.md).
"""

from __future__ import annotations

import asyncio
import functools
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx
from livekit import rtc
from livekit.agents import AgentServer, JobContext
from opentelemetry import trace

from ringbridge_agent import call, telemetry
from ringbridge_agent.controlplane import ControlPlane
from ringbridge_agent.graph.engine import Moved
from ringbridge_agent.graph.handoff import Result
from ringbridge_agent.graph.runtime import GraphRuntime
from ringbridge_agent.graph.tools import ConnectorBackend
from ringbridge_agent.pipeline import build_session, warm_up
from ringbridge_agent.providers import Registry
from ringbridge_agent.reporting import EventReporter
from ringbridge_agent.transfer import LiveKitHandoff, TransferTrunk

log = logging.getLogger("ringbridge.agent")


@dataclass(frozen=True)
class WorkerSettings:
    server_url: str = "http://localhost:8088"
    worker_secret: str = field(default="", repr=False)
    agent_name: str = "ringbridge"
    wait_for_caller_s: float = 30
    warm_up_timeout_s: float = 180
    ring_timeout_s: float = 60
    apology_timeout_s: float = 15

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> WorkerSettings:
        e = os.environ if env is None else env
        if not e.get("RINGBRIDGE_WORKER_TOKEN"):
            raise SystemExit(
                "RINGBRIDGE_WORKER_TOKEN must be set (the control plane's worker secret)"
            )
        return cls(
            server_url=e.get("RINGBRIDGE_SERVER_URL", cls.server_url),
            worker_secret=e["RINGBRIDGE_WORKER_TOKEN"],
            agent_name=e.get("RINGBRIDGE_AGENT_NAME", cls.agent_name),
        )


def create_server(settings: WorkerSettings) -> AgentServer:
    server = AgentServer()
    server.rtc_session(entrypoint, agent_name=settings.agent_name)
    return server


@functools.cache
def _registry() -> Registry:
    """Providers installed in this process; found once per worker process."""
    return Registry.discover()


async def entrypoint(ctx: JobContext) -> None:
    """Runs in a child process per call, so it must be a module-level function (picklable)."""
    await handle_call(ctx, WorkerSettings.from_env(), _registry())


async def handle_call(ctx: JobContext, settings: WorkerSettings, registry: Registry) -> None:
    """One call, traced: everything below runs inside the `ringbridge.call` span."""
    telemetry.setup(os.environ)
    tr = telemetry.CallTrace(ctx.room.name)
    try:
        await _handle(ctx, settings, registry, tr)
    finally:
        tr.detach()


async def _handle(
    ctx: JobContext, settings: WorkerSettings, registry: Registry, tr: telemetry.CallTrace
) -> None:
    await ctx.connect()
    try:
        caller = await asyncio.wait_for(ctx.wait_for_participant(), settings.wait_for_caller_s)
    except TimeoutError:
        log.warning("nobody joined the room", extra={"room": ctx.room.name})
        tr.end("nobody_joined")
        await _hang_up(ctx)
        return

    kind = "sip" if caller.kind == rtc.ParticipantKind.PARTICIPANT_KIND_SIP else "web"
    outbound_id = call.outbound_call_id(ctx.job.metadata)
    numbers = None if outbound_id else call.numbers_for(kind, caller.attributes, ctx.job.metadata)
    if outbound_id is None and numbers is None:
        log.warning("no dialled number for this call", extra={"room": ctx.room.name})
        tr.end("no_number", failed=True)
        await _hang_up(ctx)
        return

    cp = ControlPlane(settings.server_url, settings.worker_secret)
    try:
        if numbers is not None:
            route = await cp.route_inbound(
                ctx.room.name, numbers.dialled, numbers.caller, tr.trace_id
            )
        else:  # outbound: checked above that one of the two is set
            route = await cp.route_existing(str(outbound_id))
    except httpx.HTTPError as e:
        log.error("control plane unreachable; hanging up", extra={"error": repr(e)})
        tr.end("control_plane_unreachable", failed=True)
        await cp.aclose()
        await _hang_up(ctx)
        return

    tr.annotate(
        call_id=route.call_id,
        direction="outbound" if outbound_id else "inbound",
        agent=route.agent.name if route.agent else None,
        agent_version=route.agent.version if route.agent else None,
    )
    agent_name = route.agent.name if route.agent else ""
    meters = telemetry.instruments()

    events = EventReporter(route.call_id, cp.send_events)
    events.start()
    decision = call.prepare(route, registry)
    if isinstance(decision, call.Reject):
        log.info("not answering", extra={"reason": decision.reason, "detail": decision.detail})
        if route.action == "answer":  # the control plane chose an agent this worker can't run
            events.call_ended(decision.reason, "failed")
        tr.end(decision.reason, failed=route.action == "answer")
        await _finish(ctx, events, cp)
        return

    env = dict(os.environ)
    warming = asyncio.create_task(_warm(decision, registry, env, settings))
    # Outbound: warm up while the phone rings, and greet only once they pick up.
    if outbound_id is not None and not await _answered(ctx, caller, settings.ring_timeout_s):
        warming.cancel()
        events.call_ended("no_answer", "no_answer")
        tr.end("no_answer")
        await _finish(ctx, events, cp)
        return
    await warming

    session = build_session(decision.plan, registry, env)
    ending: list[asyncio.Task[None]] = []
    # The caller's number is the CRM lookup key and the default attendee phone.
    caller_number = (
        numbers.caller if numbers is not None else caller.attributes.get("sip.phoneNumber")
    )
    tools = ConnectorBackend.for_spec(
        decision.spec, call_id=route.call_id, caller=caller_number, env=env
    )

    trunk = route.transfer
    transfers = LiveKitHandoff(
        ctx,
        session,
        caller,
        TransferTrunk(trunk["outbound_trunk_id"], trunk.get("from_number")) if trunk else None,
    )

    def end(reason: str, status: Any = "completed") -> None:
        if events.call_ended(reason, status):
            runtime.silence.stop()
            tr.end(reason, failed=status == "failed")
            # After a warm transfer the caller and the person go on talking: leave, don't hang up.
            hang_up = not transfers.bridged
            ending.append(
                asyncio.create_task(_finish(ctx, events, cp, session, tools, hang_up=hang_up))
            )

    hooks = WorkerHooks(events, end, lambda: runtime, meters, agent_name)
    runtime = GraphRuntime(
        decision.spec, tools=tools, hooks=hooks, caller=tools.caller, transfers=transfers
    )
    runtime.attach(session)

    async def apologise_and_end() -> None:
        try:
            handle = session.say(call.APOLOGY, allow_interruptions=False, add_to_chat_ctx=False)
            await asyncio.wait_for(handle.wait_for_playout(), settings.apology_timeout_s)
        except Exception:  # the broken provider may be TTS itself: then hang up silently
            log.warning("could not say the apology")
        end("provider_error", "failed")

    def _on_item(ev: Any) -> None:
        item = ev.item
        role = getattr(item, "role", None)
        if role not in ("user", "assistant"):
            return
        interrupted = bool(getattr(item, "interrupted", False))
        events.turn(
            "caller" if role == "user" else "agent",
            getattr(item, "text_content", None) or "",
            interrupted=interrupted,
            node=runtime.state.current,
        )
        # Per-turn latency, including true voice-to-voice (e2e_latency), from LiveKit.
        for name, ms in telemetry.turn_metrics(role, getattr(item, "metrics", None)):
            events.metric(name, ms)
            meters.record_turn(name, ms, agent_name)
        if interrupted:
            meters.record_interruption(agent_name)

    def _on_error(ev: Any) -> None:
        err = getattr(ev, "error", None)
        log.warning("pipeline error", extra={"error": repr(err)})
        if not getattr(err, "recoverable", True):
            ending.append(asyncio.create_task(apologise_and_end()))

    # session.on's decorator form is untyped, so the handlers are registered with plain calls.
    session.on("conversation_item_added", _on_item)
    session.on("error", _on_error)

    @ctx.room.on("participant_disconnected")
    def _on_left(p: rtc.RemoteParticipant) -> None:
        # Report the end the moment the caller leaves: the job's shutdown hook is not
        # guaranteed to run to completion when the room is torn down (telephony spike, #5).
        if p.identity == caller.identity:
            runtime.keep_unsaved_message()
            end("caller_hangup")

    async def _on_shutdown() -> None:
        end("worker_shutdown")
        await asyncio.gather(*ending, return_exceptions=True)

    ctx.add_shutdown_callback(_on_shutdown)

    if numbers is not None:
        events.call_started(numbers.caller, numbers.dialled, trace_id=tr.trace_id)
    else:
        events.call_started(None, caller.attributes.get("sip.phoneNumber"), trace_id=tr.trace_id)
    await session.start(runtime.start_agent(), room=ctx.room)
    if text := call.greeting(decision.spec):
        session.say(text, allow_interruptions=False)


async def _warm(
    decision: call.Answer, registry: Registry, env: dict[str, str], settings: WorkerSettings
) -> None:
    try:
        await asyncio.wait_for(warm_up(decision.plan, registry, env), settings.warm_up_timeout_s)
    except TimeoutError:
        log.warning("warm-up took too long; answering anyway")


async def _answered(ctx: JobContext, callee: rtc.RemoteParticipant, timeout_s: float) -> bool:
    """For an outbound call: wait until the callee picks up (LiveKit sets sip.callStatus)."""
    if callee.attributes.get("sip.callStatus", "active") == "active":
        return True
    done: asyncio.Future[bool] = asyncio.get_running_loop().create_future()

    def changed(_: object, p: rtc.Participant) -> None:
        active = p.attributes.get("sip.callStatus") == "active"
        if p.identity == callee.identity and active and not done.done():
            done.set_result(True)

    def left(p: rtc.RemoteParticipant) -> None:
        if p.identity == callee.identity and not done.done():
            done.set_result(False)  # rejected, busy or hung up before answering

    ctx.room.on("participant_attributes_changed", changed)
    ctx.room.on("participant_disconnected", left)
    try:
        return await asyncio.wait_for(done, timeout_s)
    except TimeoutError:
        return False
    finally:
        ctx.room.off("participant_attributes_changed", changed)
        ctx.room.off("participant_disconnected", left)


class WorkerHooks:
    """Connects the graph runtime to call events and to hanging up."""

    def __init__(
        self,
        events: EventReporter,
        end: Callable[[str], None],
        runtime: Callable[[], GraphRuntime],
        meters: telemetry.Instruments | None = None,
        agent: str = "",
    ) -> None:
        self._events, self._end, self._runtime = events, end, runtime
        self._meters, self._agent = meters, agent

    def transition(self, moved: Moved) -> None:
        self._events.transition(moved.from_node, moved.to_node, moved.reason)

    def tool_call(self, name: str, arguments: dict[str, Any]) -> str:
        return self._events.tool_call(name, arguments, node=self._runtime().state.current)

    def tool_result(
        self,
        call_id: str,
        name: str,
        ok: bool,
        result: str,
        duration_ms: float,
        data: dict[str, Any] | None = None,
    ) -> None:
        self._events.tool_result(call_id, name, ok, result, duration_ms, data)
        if self._meters is not None:
            self._meters.record_tool(name, ok, self._agent)

    async def end_call(self, reason: str) -> None:
        self._end(reason)

    def guardrail(self, kind: str, tool: str, arguments: dict[str, Any], detail: str) -> None:
        log.info(
            "guardrail held a tool call or claim",
            extra={"guardrail": kind, "tool": tool, "arguments": arguments, "detail": detail},
        )
        trace.get_current_span().add_event(
            "ringbridge.guardrail", {"guardrail": kind, "tool": tool}
        )

    def handoff(self, mode: str, to: str, result: Result, brief: str | None) -> None:
        log.info(
            "handoff", extra={"mode": mode, "outcome": result.outcome, "detail": result.detail}
        )
        trace.get_current_span().add_event(
            "ringbridge.handoff", {"mode": mode, "outcome": result.outcome}
        )
        self._events.handoff(mode, to, result.outcome, result.detail, brief)

    def message_taken(self, name: str | None, callback_number: str | None, message: str) -> None:
        self._events.message_taken(name, callback_number, message)

    def intent(self, intent: str, said: str, action: str) -> None:
        # The words stay out of the trace, like other call content; the log has them.
        log.info("caller intent", extra={"intent": intent, "said": said, "action": action})
        trace.get_current_span().add_event(
            "ringbridge.intent", {"intent": intent, "action": action}
        )


async def _finish(
    ctx: JobContext,
    events: EventReporter,
    cp: ControlPlane,
    session: Any = None,
    tools: ConnectorBackend | None = None,
    *,
    hang_up: bool = True,
) -> None:
    """Send what is left, then hang up (or only leave, after a warm transfer)."""
    if session is not None:
        await asyncio.gather(session.aclose(), return_exceptions=True)
    if tools is not None:
        await tools.aclose()
    await events.aclose()
    await cp.aclose()
    if hang_up:
        await _hang_up(ctx)
    else:
        ctx.shutdown("transferred")
    # LiveKit's session spans end only when the session closes, after the call span; send them
    # before the job process exits, or the trace loses its session and activity spans.
    await asyncio.to_thread(telemetry.flush)


async def _hang_up(ctx: JobContext) -> None:
    """Deleting the room ends the call for everyone in it; SIP callers get a BYE."""
    try:
        await ctx.delete_room()
    except Exception as e:  # already gone is fine
        log.debug("room delete failed", extra={"error": repr(e)})
