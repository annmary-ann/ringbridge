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

from ringbridge_agent import call
from ringbridge_agent.controlplane import ControlPlane
from ringbridge_agent.graph.engine import Moved
from ringbridge_agent.graph.runtime import GraphRuntime
from ringbridge_agent.pipeline import build_session, warm_up
from ringbridge_agent.providers import Registry
from ringbridge_agent.reporting import EventReporter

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
    await ctx.connect()
    try:
        caller = await asyncio.wait_for(ctx.wait_for_participant(), settings.wait_for_caller_s)
    except TimeoutError:
        log.warning("nobody joined the room", extra={"room": ctx.room.name})
        await _hang_up(ctx)
        return

    kind = "sip" if caller.kind == rtc.ParticipantKind.PARTICIPANT_KIND_SIP else "web"
    outbound_id = call.outbound_call_id(ctx.job.metadata)
    numbers = None if outbound_id else call.numbers_for(kind, caller.attributes, ctx.job.metadata)
    if outbound_id is None and numbers is None:
        log.warning("no dialled number for this call", extra={"room": ctx.room.name})
        await _hang_up(ctx)
        return

    cp = ControlPlane(settings.server_url, settings.worker_secret)
    try:
        if numbers is not None:
            route = await cp.route_inbound(ctx.room.name, numbers.dialled, numbers.caller)
        else:  # outbound: checked above that one of the two is set
            route = await cp.route_existing(str(outbound_id))
    except httpx.HTTPError as e:
        log.error("control plane unreachable; hanging up", extra={"error": repr(e)})
        await cp.aclose()
        await _hang_up(ctx)
        return

    events = EventReporter(route.call_id, cp.send_events)
    events.start()
    decision = call.prepare(route, registry)
    if isinstance(decision, call.Reject):
        log.info("not answering", extra={"reason": decision.reason, "detail": decision.detail})
        if route.action == "answer":  # the control plane chose an agent this worker can't run
            events.call_ended(decision.reason, "failed")
        await _finish(ctx, events, cp)
        return

    env = dict(os.environ)
    warming = asyncio.create_task(_warm(decision, registry, env, settings))
    # Outbound: warm up while the phone rings, and greet only once they pick up.
    if outbound_id is not None and not await _answered(ctx, caller, settings.ring_timeout_s):
        warming.cancel()
        events.call_ended("no_answer", "no_answer")
        await _finish(ctx, events, cp)
        return
    await warming

    session = build_session(decision.plan, registry, env)
    ending: list[asyncio.Task[None]] = []

    def end(reason: str, status: Any = "completed") -> None:
        if events.call_ended(reason, status):
            runtime.silence.stop()
            ending.append(asyncio.create_task(_finish(ctx, events, cp, session)))

    runtime = GraphRuntime(decision.spec, hooks=WorkerHooks(events, end, lambda: runtime))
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
        if role in ("user", "assistant"):
            events.turn(
                "caller" if role == "user" else "agent",
                getattr(item, "text_content", None) or "",
                interrupted=bool(getattr(item, "interrupted", False)),
                node=runtime.state.current,
            )

    def _on_metrics(ev: Any) -> None:
        for name, value in call.metric_points(ev.metrics):
            events.metric(name, value)

    def _on_error(ev: Any) -> None:
        err = getattr(ev, "error", None)
        log.warning("pipeline error", extra={"error": repr(err)})
        if not getattr(err, "recoverable", True):
            ending.append(asyncio.create_task(apologise_and_end()))

    # session.on's decorator form is untyped, so the handlers are registered with plain calls.
    session.on("conversation_item_added", _on_item)
    session.on("metrics_collected", _on_metrics)
    session.on("error", _on_error)

    @ctx.room.on("participant_disconnected")
    def _on_left(p: rtc.RemoteParticipant) -> None:
        # Report the end the moment the caller leaves: the job's shutdown hook is not
        # guaranteed to run to completion when the room is torn down (telephony spike, #5).
        if p.identity == caller.identity:
            end("caller_hangup")

    async def _on_shutdown() -> None:
        end("worker_shutdown")
        await asyncio.gather(*ending, return_exceptions=True)

    ctx.add_shutdown_callback(_on_shutdown)

    if numbers is not None:
        events.call_started(numbers.caller, numbers.dialled)
    else:
        events.call_started(None, caller.attributes.get("sip.phoneNumber"))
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
    ) -> None:
        self._events, self._end, self._runtime = events, end, runtime

    def transition(self, moved: Moved) -> None:
        self._events.transition(moved.from_node, moved.to_node, moved.reason)

    def tool_call(self, name: str, arguments: dict[str, Any]) -> str:
        return self._events.tool_call(name, arguments, node=self._runtime().state.current)

    def tool_result(
        self, call_id: str, name: str, ok: bool, result: str, duration_ms: float
    ) -> None:
        self._events.tool_result(call_id, name, ok, result, duration_ms)

    async def end_call(self, reason: str) -> None:
        self._end(reason)


async def _finish(
    ctx: JobContext, events: EventReporter, cp: ControlPlane, session: Any = None
) -> None:
    """Send what is left, then hang up."""
    if session is not None:
        await asyncio.gather(session.aclose(), return_exceptions=True)
    await events.aclose()
    await cp.aclose()
    await _hang_up(ctx)


async def _hang_up(ctx: JobContext) -> None:
    """Deleting the room ends the call for everyone in it; SIP callers get a BYE."""
    try:
        await ctx.delete_room()
    except Exception as e:  # already gone is fine
        log.debug("room delete failed", extra={"error": repr(e)})
