"""Warm-transfer demo over real SIP: a scripted caller, the dental agent, a scripted front desk.

    caller bot --SIP--> dental agent --(warm transfer, SIP)--> front-desk bot

On the dev stack LiveKit's SIP bridge calls itself, so no phone provider or number is needed.
Each bot saves what it heard to a WAV in OUTDIR. Needs, all local:

- the dev stack with the `sip` and `local` profiles (`docker compose --profile sip --profile
  local up -d`), the control plane on RINGBRIDGE_SERVER_URL and an agent worker;
- Ollama with qwen3:4b-instruct for the dental agent's LLM.

Run it where 127.0.0.1:7880 is LiveKit (dev LiveKit advertises 127.0.0.1 for media), e.g. in
a container started with `--network container:ringbridge-livekit-1`:

    python scripts/demo-handoff.py accept|decline OUTDIR

It creates the clinic's trunk, agent and number in Ringbridge, and a LiveKit inbound trunk for
the front desk's number that puts its calls in the room `front-desk`, where the bot answers.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import time
import uuid
import wave
from pathlib import Path

import httpx
import numpy as np
from livekit import api, rtc

from ringbridge_sim.caller import _loopback_trunk

SERVER = os.environ.get("RINGBRIDGE_SERVER_URL", "http://localhost:8088")
SPEECH = os.environ.get("RINGBRIDGE_SPEECH_URL", "http://localhost:8089")
TTS_MODEL = "speaches-ai/Kokoro-82M-v1.0-ONNX-int8"
LK_WS, LK_HTTP = "ws://127.0.0.1:7880", "http://127.0.0.1:7880"
KEY, SECRET = "devkey", "devsecret-devsecret-devsecret-devsecret"
SIP_BRIDGE = "127.0.0.1:5060"
NUMBER, STAFF, CALLER = "+914842000123", "+15555550100", "+919866667777"
RATE = 16000
LOUD_RMS = 300
T0 = time.monotonic()


def log(*parts: object) -> None:
    print(f"[{time.monotonic() - T0:6.1f}s]", *parts, flush=True)


async def tts(text: str, voice: str) -> np.ndarray:
    async with httpx.AsyncClient(timeout=120) as h:
        r = await h.post(
            f"{SPEECH}/v1/audio/speech",
            json={
                "model": TTS_MODEL,
                "voice": voice,
                "input": text,
                "response_format": "wav",
                "sample_rate": RATE,
            },
        )
        r.raise_for_status()
    with wave.open(io.BytesIO(r.content)) as w:
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        rate = w.getframerate()
    if rate != RATE:
        idx = np.linspace(0, len(pcm) - 1, int(len(pcm) * RATE / rate)).astype(int)
        pcm = pcm[idx]
    return pcm


class Bot:
    """Joins a room, speaks lines with a TTS voice and records everything it hears."""

    def __init__(self, room: str, identity: str, voice: str) -> None:
        self.room_name, self.identity, self.voice = room, identity, voice
        self.room = rtc.Room()
        self.source = rtc.AudioSource(RATE, 1)
        self.recorded: list[np.ndarray] = []
        self.last_loud = 0.0
        self.loud_since: float | None = None
        self.joined = asyncio.Event()
        self._tasks: set[asyncio.Task[None]] = set()

    async def join(self) -> None:
        grants = api.VideoGrants(room_join=True, room=self.room_name)
        token = api.AccessToken(KEY, SECRET).with_identity(self.identity).with_grants(grants)

        @self.room.on("track_subscribed")
        def _subscribed(track: rtc.Track, *_: object) -> None:
            if track.kind == rtc.TrackKind.KIND_AUDIO:
                self.joined.set()
                task = asyncio.ensure_future(self._listen(track))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)

        await self.room.connect(LK_WS, token.to_jwt())
        track = rtc.LocalAudioTrack.create_audio_track("mic", self.source)
        options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        await self.room.local_participant.publish_track(track, options)

    async def _listen(self, track: rtc.Track) -> None:
        async for ev in rtc.AudioStream(track, sample_rate=RATE, num_channels=1):
            samples = np.frombuffer(ev.frame.data, dtype=np.int16)
            self.recorded.append(samples.copy())
            if len(samples) and np.sqrt(np.mean(samples.astype(np.float64) ** 2)) > LOUD_RMS:
                now = time.monotonic()
                self.last_loud = now
                if self.loud_since is None:
                    self.loud_since = now

    async def heard_speech(self, timeout_s: float, quiet_s: float) -> bool:
        """Wait for sound to start, then for `quiet_s` of quiet."""
        self.loud_since = None
        deadline = time.monotonic() + timeout_s
        while self.loud_since is None:
            if time.monotonic() > deadline:
                return False
            await asyncio.sleep(0.05)
        while time.monotonic() - self.last_loud < quiet_s:
            await asyncio.sleep(0.05)
        return True

    async def say(self, text: str) -> None:
        log(f"{self.identity} says: {text}")
        pcm = await tts(text, self.voice)
        frame = RATE // 100
        for i in range(0, len(pcm), frame):
            chunk = pcm[i : i + frame]
            if len(chunk) < frame:
                chunk = np.pad(chunk, (0, frame - len(chunk)))
            await self.source.capture_frame(rtc.AudioFrame(chunk.tobytes(), RATE, 1, frame))
        await self.source.wait_for_playout()

    def save(self, path: Path) -> None:
        pcm = np.concatenate(self.recorded) if self.recorded else np.zeros(1, np.int16)
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(pcm.tobytes())
        log(f"saved {path} ({len(pcm) / RATE:.1f} s)")


async def setup(lk: api.LiveKitAPI, cp: httpx.AsyncClient) -> None:
    """The clinic's trunk, agent and number in Ringbridge; the front desk's line in LiveKit."""
    trunk = next((t for t in (await cp.get("/v1/sip-trunks")).json() if t["name"] == "demo"), None)
    if trunk is None:
        body = {
            "name": "demo",
            "direction": "both",
            "allowed_addresses": ["0.0.0.0/0"],
            "sip_address": SIP_BRIDGE,
        }
        r = await cp.post("/v1/sip-trunks", json=body)
        r.raise_for_status()
        trunk = r.json()
    agents = (await cp.get("/v1/agents")).json()
    agent = next((a for a in agents if a["name"] == "smile-dental-receptionist"), None)
    if agent is None:
        r = await cp.post("/v1/agents", json={"name": "smile-dental-receptionist"})
        agent = r.json()
        spec = Path("examples/dental-clinic/agent.yaml").read_text(encoding="utf-8")
        r = await cp.post(
            f"/v1/agents/{agent['id']}/versions",
            content=spec,
            headers={"content-type": "application/yaml"},
        )
        r.raise_for_status()
    numbers = (await cp.get("/v1/phone-numbers")).json()
    if not any(n["e164"] == NUMBER for n in numbers):
        body = {"e164": NUMBER, "sip_trunk_id": trunk["id"], "agent_id": agent["id"]}
        (await cp.post("/v1/phone-numbers", json=body)).raise_for_status()

    existing = await lk.sip.list_inbound_trunk(api.ListSIPInboundTrunkRequest())
    if not any(t.name == "demo-front-desk" for t in existing.items):
        info = api.SIPInboundTrunkInfo(name="demo-front-desk", numbers=[STAFF])
        t = await lk.sip.create_inbound_trunk(api.CreateSIPInboundTrunkRequest(trunk=info))
        rule = api.SIPDispatchRule(
            dispatch_rule_direct=api.SIPDispatchRuleDirect(room_name="front-desk")
        )
        await lk.sip.create_dispatch_rule(
            api.CreateSIPDispatchRuleRequest(
                rule=rule, trunk_ids=[t.sip_trunk_id], name="demo-front-desk"
            )
        )


async def converse(mode: str, caller: Bot, desk: Bot) -> None:
    await caller.heard_speech(60, 1.5)
    await caller.say("Hi. Can I talk to a person, please? It's about my bill.")
    await asyncio.wait_for(desk.joined.wait(), 120)
    log("the front desk answered the transfer")
    await desk.heard_speech(60, 2.5)  # the brief
    if mode == "accept":
        await desk.say("Yes, put them through.")
        await desk.heard_speech(20, 1.5)  # "Thank you, connecting you now."
        await asyncio.sleep(2)
        await desk.say("Hello, this is Maya at the front desk. How can I help with your bill?")
        await asyncio.sleep(1.5)
        await caller.say("Hi Maya, thanks. It's about my insurance claim.")
        await asyncio.sleep(3)
    else:
        await desk.say("No, sorry, I'm with a patient right now.")
        await desk.heard_speech(20, 1.5)
        await caller.heard_speech(60, 2.0)  # "...I can take a message..."
        await caller.say(
            "It's Lakshmi Iyer. Please ask someone to call me back about my insurance claim."
        )
        await caller.heard_speech(60, 3.0)
        await asyncio.sleep(3)


async def report(cp: httpx.AsyncClient) -> None:
    [call] = (await cp.get("/v1/calls", params={"limit": 1})).json()
    log("call:", call["status"], call["end_reason"])
    for e in (await cp.get(f"/v1/calls/{call['id']}/events")).json():
        if e["type"] == "turn":
            log(e["payload"]["speaker"], ":", e["payload"]["text"])
        elif e["type"] in ("handoff", "message.taken"):
            log(e["type"], json.dumps(e["payload"]))
    log("open callbacks:", json.dumps((await cp.get("/v1/callbacks")).json(), indent=2))


async def main(mode: str, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    lk = api.LiveKitAPI(LK_HTTP, KEY, SECRET)
    try:
        async with httpx.AsyncClient(base_url=SERVER, timeout=30) as cp:
            await setup(lk, cp)
            desk = Bot("front-desk", "maya", "bf_emma")
            await desk.join()
            room = f"demo-caller-{uuid.uuid4().hex[:6]}"
            caller = Bot(room, "lakshmi", "am_michael")
            trunk = await _loopback_trunk(lk, SIP_BRIDGE, CALLER)
            dial = lk.sip.create_sip_participant(
                api.CreateSIPParticipantRequest(
                    sip_trunk_id=trunk,
                    sip_call_to=NUMBER,
                    room_name=room,
                    participant_identity="phone",
                    wait_until_answered=True,
                )
            )
            await caller.join()
            await dial
            log("the clinic answered")
            try:
                await converse(mode, caller, desk)
            finally:
                log("the caller hangs up")
                await caller.room.disconnect()
                await lk.room.delete_room(api.DeleteRoomRequest(room=room))
                await asyncio.sleep(6)  # let the call's last events arrive
                await desk.room.disconnect()
                caller.save(out / f"{mode}-caller-heard.wav")
                desk.save(out / f"{mode}-front-desk-heard.wav")
            await report(cp)
    finally:
        await lk.aclose()


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("accept", "decline"):
        sys.exit(__doc__)
    asyncio.run(main(sys.argv[1], Path(sys.argv[2])))
