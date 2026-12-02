# /// script
# requires-python = ">=3.12"
# dependencies = ["livekit-agents[openai,silero]==1.9.0", "httpx>=0.28"]
# ///
"""Spike #5: a minimal Ringbridge agent worker on free local models.

Per call it asks the control plane which agent version answers (/internal/calls/inbound), runs a
LiveKit Agents voice pipeline (Silero VAD, faster-whisper, Ollama, Piper via the OpenAI API),
reports call events (/internal/calls/{id}/events) and writes per-turn metrics to /out.

Throwaway: the real worker is #10. See README.md for how to run it.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from livekit import rtc
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    ConversationItemAddedEvent,
    JobContext,
    MetricsCollectedEvent,
    cli,
)
from livekit.plugins import openai, silero
from openai import AsyncOpenAI

SERVER = os.environ.get("RINGBRIDGE_SERVER_URL", "http://host.docker.internal:8088")
WORKER_SECRET = os.environ.get("RINGBRIDGE_WORKER_TOKEN", "dev-worker-token-change-me")
SPEECH = os.environ.get("RINGBRIDGE_SPEECH_URL", "http://speech:8000") + "/v1"
OLLAMA = os.environ.get("RINGBRIDGE_OLLAMA_URL", "http://host.docker.internal:11434") + "/v1"
LLM_MODEL = os.environ.get("RINGBRIDGE_LOCAL_LLM", "qwen2.5:3b")
STT_MODEL = os.environ.get("RINGBRIDGE_LOCAL_STT", "Systran/faster-whisper-base")
TTS_MODEL = os.environ.get("RINGBRIDGE_LOCAL_TTS", "speaches-ai/piper-en_US-amy-low")
TTS_VOICE = os.environ.get("RINGBRIDGE_LOCAL_VOICE", "amy")
OUT = Path(os.environ.get("SPIKE_OUT", "/out"))

log = logging.getLogger("spike.worker")
server = AgentServer(num_idle_processes=1)


def now() -> str:
    return datetime.now(UTC).isoformat()


class ControlPlane:
    """Just enough of the internal API for the spike."""

    def __init__(self) -> None:
        self.http = httpx.AsyncClient(base_url=SERVER, timeout=10)
        self.token = ""
        self.call_id = ""
        self.seq = itertools.count()

    async def auth(self) -> None:
        r = await self.http.post(
            "/internal/auth/token", headers={"authorization": f"Bearer {WORKER_SECRET}"}
        )
        r.raise_for_status()
        self.token = r.json()["token"]

    async def route(self, room: str, to: str, caller: str | None) -> dict[str, Any]:
        r = await self.http.post(
            "/internal/calls/inbound",
            json={"livekit_room": room, "to_number": to, "from_number": caller},
            headers={"authorization": f"Bearer {self.token}"},
        )
        r.raise_for_status()
        route: dict[str, Any] = r.json()
        self.call_id = route["call"]["id"]
        return route

    async def event(self, type_: str, **fields: Any) -> None:
        seq = next(self.seq)
        body = {"events": [{"type": type_, "event_id": f"e{seq}", "seq": seq,
                            "occurred_at": now(), **fields}]}  # fmt: skip
        try:
            await self.http.post(
                f"/internal/calls/{self.call_id}/events",
                json=body,
                headers={"authorization": f"Bearer {self.token}"},
            )
        except httpx.HTTPError as e:  # the spike keeps talking even if reporting fails
            log.warning("event %s not stored: %s", type_, e)


async def warm_llm() -> float:
    """Load the LLM before the caller speaks; returns seconds taken.

    A cold 3B model takes longer to load on a CPU than an agent's request timeout. Without this,
    the first reply times out, the client disconnects, Ollama aborts the load, and every retry
    starts the load again: the agent never answers.
    """
    t = time.monotonic()
    async with httpx.AsyncClient(timeout=300) as http:
        r = await http.post(
            OLLAMA.removesuffix("/v1") + "/api/generate",
            json={"model": LLM_MODEL, "prompt": "", "keep_alive": "30m"},
        )
        r.raise_for_status()
    return time.monotonic() - t


def dialled_number(ctx: JobContext, participant: rtc.RemoteParticipant) -> tuple[str, str | None]:
    """SIP calls carry the numbers as attributes; web calls pass them in dispatch metadata."""
    if participant.kind == rtc.ParticipantKind.PARTICIPANT_KIND_SIP:
        attrs = participant.attributes
        return attrs.get("sip.trunkPhoneNumber", ""), attrs.get("sip.phoneNumber")
    meta = json.loads(ctx.job.metadata or "{}")
    return meta.get("to_number", ""), meta.get("from_number")


@server.rtc_session(agent_name=os.environ.get("RINGBRIDGE_AGENT_NAME", "ringbridge"))
async def entrypoint(ctx: JobContext) -> None:
    t_job = time.monotonic()
    await ctx.connect()
    participant = await ctx.wait_for_participant()
    to, caller = dialled_number(ctx, participant)

    cp = ControlPlane()
    await cp.auth()
    route = await cp.route(ctx.room.name, to, caller)
    t_routed = time.monotonic()
    log.info("routed %s -> %s (%s)", to, route["action"], route.get("reason"))
    if route["action"] != "answer":
        await ctx.delete_room()  # hang up without speaking
        return

    spec = route["agent"]["spec"]["spec"]
    warm_s = await warm_llm()
    log.info("LLM ready after %.1fs", warm_s)
    session = AgentSession(
        vad=silero.VAD.load(),
        stt=openai.STT(base_url=SPEECH, api_key="local", model=STT_MODEL, language="en"),
        llm=openai.LLM(
            model=LLM_MODEL,
            temperature=0.3,
            # A CPU needs far longer than a hosted API, and a retry would only restart the
            # same slow request, so: long timeout, no retries.
            client=AsyncOpenAI(base_url=OLLAMA, api_key="local", timeout=90, max_retries=0),
        ),
        tts=openai.TTS(base_url=SPEECH, api_key="local", model=TTS_MODEL, voice=TTS_VOICE),
    )

    metrics_file = (OUT / f"metrics-{ctx.room.name}.jsonl").open("a", encoding="utf-8")
    setup = {"type": "setup", "kind": participant.kind, "route_s": t_routed - t_job,
             "warm_llm_s": warm_s}  # fmt: skip
    metrics_file.write(json.dumps(setup) + "\n")

    @session.on("metrics_collected")
    def _metrics(ev: MetricsCollectedEvent) -> None:
        m = ev.metrics
        metrics_file.write(m.model_dump_json() + "\n")
        metrics_file.flush()

    pending: set[asyncio.Task[None]] = set()

    @session.on("conversation_item_added")
    def _item(ev: ConversationItemAddedEvent) -> None:
        item = ev.item
        text = getattr(item, "text_content", None)
        role = getattr(item, "role", None)
        if text and role in ("user", "assistant"):
            speaker = "caller" if role == "user" else "agent"
            task = asyncio.create_task(cp.event("turn", speaker=speaker, text=text))
            pending.add(task)
            task.add_done_callback(pending.discard)

    async def _ended() -> None:
        await asyncio.gather(*pending)
        await cp.event("call.ended", reason="hangup")
        metrics_file.close()
        await cp.http.aclose()

    ctx.add_shutdown_callback(_ended)
    await cp.event("call.started", from_number=caller, to_number=to)
    await session.start(Agent(instructions=spec["persona"]), room=ctx.room)
    await session.say(spec.get("disclosures", {}).get("greeting") or "Hello.")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    cli.run_app(server)
