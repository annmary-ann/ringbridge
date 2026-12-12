"""A scripted caller: rings an agent, speaks lines, and times the replies it actually hears.

  web  joins a LiveKit room like a browser and dispatches the agent into it. Needs only LiveKit.
  sip  dials a number through an outbound SIP trunk, so the call arrives through the real
       inbound path (trunk, dispatch rule, routing). On the dev stack the trunk points back at
       LiveKit's own SIP bridge (a loopback), so no phone or carrier is needed.

Voice-to-voice is measured from audio: from the last sample of the caller's line to the first
agent audio above a loudness threshold. That includes the audio's trip through LiveKit both ways.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field

import numpy as np
from livekit import api, rtc

from ringbridge_sim.voice import RATE, CallerVoice

FRAME = RATE // 100  # 10 ms
LOUD_RMS = 300.0  # int16 RMS above this is the agent speaking


@dataclass(frozen=True)
class LiveKit:
    url: str = "ws://127.0.0.1:7880"
    key: str = "devkey"
    secret: str = "devsecret-devsecret-devsecret-devsecret"  # noqa: S105 - the dev stack's

    def api(self) -> api.LiveKitAPI:
        return api.LiveKitAPI(self.url.replace("ws", "http", 1), self.key, self.secret)


@dataclass(frozen=True)
class CallPlan:
    lines: Sequence[str]
    to_number: str
    from_number: str = "+15550100999"
    mode: str = "web"
    agent_name: str = "ringbridge"  # the worker's dispatch name
    reply_timeout_s: float = 60
    end_silence_s: float = 1.2  # the agent's reply is over after this much quiet
    sip_trunk_address: str = "127.0.0.1:5060"


@dataclass
class Heard:
    line: str
    heard_ms: float | None = None  # None: no reply, or the agent spoke before the caller finished
    reply_ms: float | None = None  # how long the agent's reply lasted


@dataclass
class CallResult:
    room: str
    greeting_ms: float | None = None  # from joining to the first agent audio
    turns: list[Heard] = field(default_factory=list)


class Ear:
    """Listens to the agent: when each reply starts and ends."""

    def __init__(self, end_silence_s: float) -> None:
        self.end_silence_s = end_silence_s
        self.speaking = False
        self.last_loud = 0.0
        self.started_at: float | None = None
        self.started = asyncio.Event()

    def hear(self, samples: np.ndarray, now: float) -> None:
        if loud(samples):
            self.last_loud = now
            if not self.speaking:
                self.speaking, self.started_at = True, now
                self.started.set()

    async def listen(self, track: rtc.Track) -> None:
        async for ev in rtc.AudioStream(track, sample_rate=RATE, num_channels=1):
            self.hear(np.frombuffer(ev.frame.data, dtype=np.int16), time.monotonic())

    async def reply(self, timeout_s: float) -> tuple[float, float] | None:
        """Wait for the agent to speak and then go quiet. Returns (start, end) or None."""
        try:
            await asyncio.wait_for(self.started.wait(), timeout_s)
        except TimeoutError:
            return None
        while time.monotonic() - self.last_loud < self.end_silence_s:
            await asyncio.sleep(0.02)
        start, end = self.started_at or 0.0, self.last_loud
        self.speaking, self.started_at = False, None
        self.started.clear()
        return start, end


def loud(samples: np.ndarray) -> bool:
    if len(samples) == 0:
        return False
    return float(np.sqrt(np.mean(samples.astype(np.float64) ** 2))) > LOUD_RMS


async def say(source: rtc.AudioSource, pcm: np.ndarray) -> float:
    """Play audio in real time; return when its last sample has been sent."""
    for i in range(0, len(pcm), FRAME):
        chunk = pcm[i : i + FRAME]
        if len(chunk) < FRAME:
            chunk = np.pad(chunk, (0, FRAME - len(chunk)))
        await source.capture_frame(rtc.AudioFrame(chunk.tobytes(), RATE, 1, FRAME))
    await source.wait_for_playout()
    return time.monotonic()


async def call(lk: LiveKit, plan: CallPlan, voice: CallerVoice) -> CallResult:
    """Place one call, speak every line, and hang up."""
    # Synthesise first, so speech generation is never inside a measurement.
    audio = [await voice.speak(line) for line in plan.lines]
    run = uuid.uuid4().hex[:8]
    lkapi = lk.api()
    try:
        room_name, dial = await _ring(lkapi, plan, run)
        result = CallResult(room=room_name)
        room, ear, source = await _join(lk, room_name, plan.end_silence_s)
        t0 = time.monotonic()
        try:
            if dial is not None:
                await dial  # SIP: returns once the agent side has answered
            greeting = await ear.reply(plan.reply_timeout_s)
            result.greeting_ms = (greeting[0] - t0) * 1000 if greeting else None
            for line, pcm in zip(plan.lines, audio, strict=True):
                ear.started.clear()
                ear.speaking = False
                spoke_end = await say(source, pcm)
                got = await ear.reply(plan.reply_timeout_s)
                heard = Heard(line)
                if got and got[0] >= spoke_end:
                    heard.heard_ms = (got[0] - spoke_end) * 1000
                    heard.reply_ms = (got[1] - got[0]) * 1000
                result.turns.append(heard)
        finally:
            await room.disconnect()
            await lkapi.room.delete_room(api.DeleteRoomRequest(room=room_name))  # hang up
        return result
    finally:
        await lkapi.aclose()


async def _ring(
    lkapi: api.LiveKitAPI, plan: CallPlan, run: str
) -> tuple[str, asyncio.Task[object] | None]:
    if plan.mode == "web":
        room_name = f"call-bench-{run}"
        await lkapi.room.create_room(api.CreateRoomRequest(name=room_name))
        await lkapi.agent_dispatch.create_dispatch(
            api.CreateAgentDispatchRequest(
                agent_name=plan.agent_name,
                room=room_name,
                metadata=json.dumps({"to_number": plan.to_number, "from_number": plan.from_number}),
            )
        )
        return room_name, None
    if plan.mode != "sip":
        raise ValueError(f"unknown mode {plan.mode!r}: use web or sip")
    room_name = f"bench-caller-{run}"
    trunk = await _loopback_trunk(lkapi, plan.sip_trunk_address, plan.from_number)
    dial: asyncio.Task[object] = asyncio.create_task(
        lkapi.sip.create_sip_participant(
            api.CreateSIPParticipantRequest(
                sip_trunk_id=trunk,
                sip_call_to=plan.to_number,
                room_name=room_name,
                participant_identity="phone",
                wait_until_answered=True,
            )
        )
    )
    return room_name, dial


async def _join(
    lk: LiveKit, room_name: str, end_silence_s: float
) -> tuple[rtc.Room, Ear, rtc.AudioSource]:
    token = (
        api.AccessToken(lk.key, lk.secret)
        .with_identity("bench-caller")
        .with_grants(api.VideoGrants(room_join=True, room=room_name))
        .to_jwt()
    )
    room = rtc.Room()
    ear = Ear(end_silence_s)
    listeners: set[asyncio.Task[None]] = set()

    def on_track(track: rtc.Track, *_: object) -> None:
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            task = asyncio.create_task(ear.listen(track))
            listeners.add(task)
            task.add_done_callback(listeners.discard)

    room.on("track_subscribed", on_track)
    await room.connect(lk.url, token)
    source = rtc.AudioSource(RATE, 1)
    await room.local_participant.publish_track(
        rtc.LocalAudioTrack.create_audio_track("mic", source),
        rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE),
    )
    return room, ear, source


async def _loopback_trunk(lkapi: api.LiveKitAPI, address: str, caller_id: str) -> str:
    """An outbound trunk whose 'carrier' is a SIP bridge we control (the dev LiveKit's own)."""
    name = "ringbridge-bench-loopback"
    existing = await lkapi.sip.list_outbound_trunk(api.ListSIPOutboundTrunkRequest())
    for t in existing.items:
        if t.name == name:
            return str(t.sip_trunk_id)
    t = await lkapi.sip.create_outbound_trunk(
        api.CreateSIPOutboundTrunkRequest(
            trunk=api.SIPOutboundTrunkInfo(name=name, address=address, numbers=[caller_id])
        )
    )
    return str(t.sip_trunk_id)
