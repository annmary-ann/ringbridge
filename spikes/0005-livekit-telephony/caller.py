# /// script
# requires-python = ">=3.12"
# dependencies = ["livekit==1.2.1", "livekit-api==1.2.3", "httpx>=0.28", "numpy>=2"]
# ///
"""Spike #5: a scripted caller, so calls can be tested without a person or a softphone app.

  --mode sip  dials a number through LiveKit SIP: an outbound trunk that points back at the
              local SIP bridge, so the call arrives through the real inbound path (trunk,
              dispatch rule, room, routing). The caller hears and speaks through the SIP leg.
  --mode web  joins a room over WebRTC like a browser and dispatches the agent into it.

It speaks each scripted line (text-to-speech from the local speech server), measures
voice-to-voice latency from the audio it actually receives, records the agent, and writes
results to /out.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import time
import uuid
import wave
from pathlib import Path

import httpx
import numpy as np
from livekit import api, rtc

LIVEKIT_URL = os.environ.get("LIVEKIT_URL", "ws://127.0.0.1:7880")
KEY = os.environ.get("LIVEKIT_API_KEY", "devkey")
SECRET = os.environ.get("LIVEKIT_API_SECRET", "devsecret-devsecret-devsecret-devsecret")
SPEECH = os.environ.get("RINGBRIDGE_SPEECH_URL", "http://speech:8000")
VOICE_MODEL = os.environ.get("CALLER_TTS", "speaches-ai/piper-en_US-amy-low")
OUT = Path(os.environ.get("SPIKE_OUT", "/out"))
RATE = 48000
FRAME = RATE // 100  # 10 ms
SPEECH_RMS = 300.0  # int16 RMS above this is speech
END_SILENCE_S = 1.6  # the agent's turn is over after this much quiet

LINES = [
    "Hi, I would like to book a teeth cleaning.",
    "Tomorrow morning, if possible.",
    "My name is Priya Nair.",
    "Yes, ten o'clock is fine.",
    "Do you take walk-ins on Saturday?",
    "Thank you, goodbye.",
]


async def synth(http: httpx.AsyncClient, text: str) -> np.ndarray:
    """Caller speech as 48 kHz mono int16, from the local speech server."""
    r = await http.post(
        f"{SPEECH}/v1/audio/speech",
        json={"model": VOICE_MODEL, "voice": "amy", "input": text, "response_format": "wav"},
    )
    r.raise_for_status()
    with wave.open(io.BytesIO(r.content)) as w:
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        src_rate = w.getframerate()
    idx = np.arange(0, len(pcm), src_rate / RATE)
    return np.interp(idx, np.arange(len(pcm)), pcm).astype(np.int16)


class Ear:
    """Listens to the agent: speech start/end times and a recording."""

    def __init__(self) -> None:
        self.speaking = False
        self.last_loud = 0.0
        self.started_at: float | None = None
        self.recording: list[np.ndarray] = []
        self.started = asyncio.Event()

    async def listen(self, track: rtc.Track) -> None:
        async for ev in rtc.AudioStream(track, sample_rate=RATE, num_channels=1):
            samples = np.frombuffer(ev.frame.data, dtype=np.int16)
            self.recording.append(samples.copy())
            loud = float(np.sqrt(np.mean(samples.astype(np.float64) ** 2))) > SPEECH_RMS
            t = time.monotonic()
            if loud:
                self.last_loud = t
                if not self.speaking:
                    self.speaking, self.started_at = True, t
                    self.started.set()

    async def turn(self, timeout: float) -> tuple[float, float] | None:
        """Wait for the agent to speak and finish. Returns (start, end) or None."""
        try:
            await asyncio.wait_for(self.started.wait(), timeout)
        except TimeoutError:
            return None
        while time.monotonic() - self.last_loud < END_SILENCE_S:
            await asyncio.sleep(0.05)
        start, end = self.started_at or 0.0, self.last_loud
        self.speaking, self.started_at = False, None
        self.started.clear()
        return start, end


async def say(source: rtc.AudioSource, pcm: np.ndarray) -> float:
    """Play the audio in real time; return when its last sample has been sent."""
    for i in range(0, len(pcm), FRAME):
        chunk = pcm[i : i + FRAME]
        if len(chunk) < FRAME:
            chunk = np.pad(chunk, (0, FRAME - len(chunk)))
        await source.capture_frame(rtc.AudioFrame(chunk.tobytes(), RATE, 1, FRAME))
    await source.wait_for_playout()
    return time.monotonic()


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["sip", "web"], default="sip")
    ap.add_argument("--to", default="+914842000123")
    ap.add_argument("--turns", type=int, default=len(LINES))
    ap.add_argument("--reply-timeout", type=float, default=90)
    args = ap.parse_args()

    lk = api.LiveKitAPI(LIVEKIT_URL.replace("ws", "http", 1), KEY, SECRET)
    run_id = uuid.uuid4().hex[:6]
    t0 = time.monotonic()

    if args.mode == "sip":
        room_name = f"caller-{run_id}"
        trunk = await ensure_loopback_trunk(lk)
        dial = asyncio.create_task(
            lk.sip.create_sip_participant(
                api.CreateSIPParticipantRequest(
                    sip_trunk_id=trunk,
                    sip_call_to=args.to,
                    room_name=room_name,
                    participant_identity="phone",
                    wait_until_answered=True,
                )
            )
        )
    else:
        room_name = f"call-web-{run_id}"
        await lk.room.create_room(api.CreateRoomRequest(name=room_name))
        await lk.agent_dispatch.create_dispatch(
            api.CreateAgentDispatchRequest(
                agent_name="ringbridge",
                room=room_name,
                metadata=json.dumps({"to_number": args.to, "from_number": "+919800000001"}),
            )
        )
        dial = None

    token = (
        api.AccessToken(KEY, SECRET)
        .with_identity("scripted-caller")
        .with_grants(api.VideoGrants(room_join=True, room=room_name))
        .to_jwt()
    )
    room = rtc.Room()
    ear = Ear()
    listeners: set[asyncio.Task[None]] = set()

    @room.on("track_subscribed")
    def _on_track(track: rtc.Track, *_: object) -> None:
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            task = asyncio.create_task(ear.listen(track))
            listeners.add(task)
            task.add_done_callback(listeners.discard)

    await room.connect(LIVEKIT_URL, token)
    source = rtc.AudioSource(RATE, 1)
    await room.local_participant.publish_track(
        rtc.LocalAudioTrack.create_audio_track("mic", source),
        rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE),
    )
    if dial is not None:
        await dial  # SIP: returns once the agent side answered

    results: dict[str, object] = {"mode": args.mode, "room": room_name, "turns": []}
    async with httpx.AsyncClient(timeout=120) as http:
        greeting = await ear.turn(args.reply_timeout)
        results["greeting_after_s"] = round(greeting[0] - t0, 2) if greeting else None
        for line in LINES[: args.turns]:
            pcm = await synth(http, line)
            spoke_end = await say(source, pcm)
            reply = await ear.turn(args.reply_timeout)
            turn = {"caller": line, "voice_to_voice_s": None, "agent_speech_s": None}
            if reply:
                turn["voice_to_voice_s"] = round(reply[0] - spoke_end, 2)
                turn["agent_speech_s"] = round(reply[1] - reply[0], 2)
            results["turns"].append(turn)  # type: ignore[union-attr]
            print(json.dumps(turn), flush=True)

        # Transcribe what the caller heard, to check it was speech and not noise.
        audio = np.concatenate(ear.recording) if ear.recording else np.zeros(1, np.int16)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1), w.setsampwidth(2), w.setframerate(RATE)
            w.writeframes(audio.tobytes())
        (OUT / f"heard-{room_name}.wav").write_bytes(buf.getvalue())
        r = await http.post(
            f"{SPEECH}/v1/audio/transcriptions",
            files={"file": ("heard.wav", buf.getvalue(), "audio/wav")},
            data={"model": "Systran/faster-whisper-base", "language": "en"},
        )
        results["heard"] = r.json().get("text", "")

    await room.disconnect()
    await lk.room.delete_room(api.DeleteRoomRequest(room=room_name))  # hang up
    (OUT / f"result-{room_name}.json").write_text(json.dumps(results, indent=2))
    print(json.dumps(results, indent=2))
    await lk.aclose()


async def ensure_loopback_trunk(lk: api.LiveKitAPI) -> str:
    """An outbound trunk whose 'carrier' is the local SIP bridge itself."""
    name = "spike-loopback"
    existing = await lk.sip.list_outbound_trunk(api.ListSIPOutboundTrunkRequest())
    for t in existing.items:
        if t.name == name:
            return str(t.sip_trunk_id)
    t = await lk.sip.create_outbound_trunk(
        api.CreateSIPOutboundTrunkRequest(
            trunk=api.SIPOutboundTrunkInfo(
                name=name,
                address=os.environ.get("LOOPBACK_SIP_ADDRESS", "127.0.0.1:5060"),
                numbers=["+15550100"],  # caller ID; reserved fictional range
            )
        )
    )
    return str(t.sip_trunk_id)


if __name__ == "__main__":
    asyncio.run(main())
