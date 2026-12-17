"""Transfers on LiveKit (#26): the `Handoff` a phone call uses.

**Warm.** The person is dialled into the caller's own room and the two are kept apart with
LiveKit subscriptions until the person says yes:

    caller  hears hold music (its own track), not the agent's voice, not the person
    person  hears the agent's voice (the brief), not the caller, not the hold music
    agent   hears the person, through its own speech-to-text, not the session's

On yes, everyone hears everyone, the hold music stops and the agent leaves the room to the two
of them. A no, no answer, voicemail (it never says yes), or a hang-up removes the person and
gives the caller back to the agent. Moving a participant between rooms (LiveKit's own warm
transfer) needs LiveKit Cloud; subscriptions work on a self-hosted LiveKit too.

**Cold.** A SIP REFER of the caller's line: their carrier or PBX connects them to the number
and the agent's room is left. It works only where the caller's side follows a REFER.

The person's leg is a participant named `ringbridge-staff-...`, so the control plane can tell
it from the caller's when LiveKit reports one of them leaving.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from livekit import api, rtc
from livekit.agents import AgentSession, JobContext, stt
from livekit.agents.voice.background_audio import (
    AudioConfig,
    BackgroundAudioPlayer,
    BuiltinAudioClip,
)

from ringbridge_agent.graph import handoff
from ringbridge_agent.graph.handoff import Result
from ringbridge_core.events import STAFF_PREFIX

log = logging.getLogger("ringbridge.agent.transfer")

LISTEN_S = 10.0  # for a yes or no, after the brief and again after asking once more
JOIN_S = 10.0  # for the person's audio after they pick up
# SIP answers that mean nobody took the call, rather than a broken setup.
_NOT_ANSWERED = {408, 480, 486, 487, 600}
_DECLINED = {603}


@dataclass(frozen=True)
class TransferTrunk:
    """Where warm transfers dial from: the call's number's outbound trunk, and that number as
    the caller ID the person sees."""

    outbound_trunk_id: str
    from_number: str | None


class LiveKitHandoff:
    def __init__(
        self,
        ctx: JobContext,
        session: AgentSession[Any],
        caller: rtc.RemoteParticipant,
        trunk: TransferTrunk | None,
        *,
        listen_s: float = LISTEN_S,
    ) -> None:
        self._ctx, self._session, self._caller = ctx, session, caller
        self._trunk, self._listen_s = trunk, listen_s
        self.bridged = False  # the caller and the person are talking; the room must stay

    # ------------------------------------------------------------------ cold

    async def cold(self, to: str) -> Result:
        if self._caller.kind != rtc.ParticipantKind.PARTICIPANT_KIND_SIP:
            return Result("failed", "the caller isn't on a phone line")
        try:
            await self._ctx.api.sip.transfer_sip_participant(
                api.TransferSIPParticipantRequest(
                    room_name=self._ctx.room.name,
                    participant_identity=self._caller.identity,
                    transfer_to=f"tel:{to}",
                    play_dialtone=False,
                )
            )
        except Exception as e:  # the caller's side refused the REFER, or LiveKit did
            log.warning("cold transfer failed", extra={"error": repr(e)})
            return Result("failed", f"transfer refused: {e}"[:500])
        return Result("connected")

    # ------------------------------------------------------------------ warm

    async def warm(self, to: str, brief: str, ring_timeout_s: int) -> Result:
        if self._trunk is None:
            return Result("failed", "no outbound trunk for this number")
        room = self._ctx.room
        voice = _audio_sids(room.local_participant.track_publications.values())
        player = BackgroundAudioPlayer()
        await player.start(room=room, agent_session=self._session)
        music = player.play(AudioConfig(BuiltinAudioClip.HOLD_MUSIC, volume=0.6), loop=True)
        hold = _audio_sids(room.local_participant.track_publications.values()) - voice
        self._session.input.set_audio_enabled(False)
        await self._subscribe(self._caller.identity, voice, on=False)

        identity = f"{STAFF_PREFIX}{uuid.uuid4().hex[:8]}"
        tasks: set[asyncio.Task[None]] = set()
        left = asyncio.Event()

        def later(coro: Any) -> None:
            task = asyncio.create_task(coro)
            tasks.add(task)
            task.add_done_callback(tasks.discard)

        def joined(p: rtc.RemoteParticipant) -> None:
            if p.identity == identity:  # ringing: nothing flows yet, so this wins the race
                later(self._subscribe(identity, self._caller_sids() | hold, on=False))

        def published(pub: rtc.RemoteTrackPublication, p: rtc.RemoteParticipant) -> None:
            if p.identity == identity:
                later(self._subscribe(self._caller.identity, {pub.sid}, on=False))

        def gone(p: rtc.RemoteParticipant) -> None:
            if p.identity == identity:
                left.set()

        room.on("participant_connected", joined)
        room.on("track_published", published)
        room.on("participant_disconnected", gone)
        try:
            result = await self._dial_and_ask(
                self._trunk, identity, to, brief, ring_timeout_s, hold, left
            )
        finally:
            room.off("participant_connected", joined)
            room.off("track_published", published)
            room.off("participant_disconnected", gone)
            await asyncio.gather(*tasks, return_exceptions=True)
            music.stop()
            await player.aclose()
            if not self.bridged:
                await self._remove(identity)
                await self._subscribe(self._caller.identity, voice, on=True)
                self._session.input.set_audio_enabled(True)
        return result

    async def _dial_and_ask(
        self,
        trunk: TransferTrunk,
        identity: str,
        to: str,
        brief: str,
        ring_timeout_s: int,
        hold: set[str],
        left: asyncio.Event,
    ) -> Result:
        request = api.CreateSIPParticipantRequest(
            sip_trunk_id=trunk.outbound_trunk_id,
            sip_call_to=to,
            sip_number=trunk.from_number or "",
            room_name=self._ctx.room.name,
            participant_identity=identity,
            participant_name="Ringbridge handoff",
            wait_until_answered=True,
        )
        request.ringing_timeout.FromSeconds(ring_timeout_s)
        try:
            await asyncio.wait_for(
                self._ctx.api.sip.create_sip_participant(request), ring_timeout_s + 15
            )
        except TimeoutError:
            return Result("no_answer", f"no answer in {ring_timeout_s} s")
        except api.TwirpError as e:
            status = _sip_status(e)
            if status in _DECLINED:
                return Result("declined", f"SIP {status}")
            if status in _NOT_ANSWERED:
                return Result("no_answer", f"SIP {status}")
            log.warning("could not dial the person", extra={"error": repr(e)})
            return Result("failed", f"dialling failed: {e.message}"[:500])

        person = await self._audio_of(identity)
        if person is None:
            return Result("no_answer", "answered, but no audio")
        # Again, now the tracks surely exist: the events above may have raced the answer.
        await self._subscribe(identity, self._caller_sids() | hold, on=False)
        await self._subscribe(self._caller.identity, {person.sid}, on=False)

        async with Ear(self._session, person.track) as ear:
            await self._say(brief)
            answer = await ear.answer(self._listen_s, left)
            if answer is None and not left.is_set():
                await self._say(handoff.ASK_AGAIN_SAY)
                answer = await ear.answer(self._listen_s, left)
        if left.is_set():
            return Result("no_answer", "the person hung up")
        if answer is None:
            return Result("no_answer", "no yes or no (voicemail?)")
        if not answer:
            await self._say(handoff.DECLINED_SAY)
            return Result("declined")

        await self._say(handoff.CONNECTING_SAY)
        await self._subscribe(self._caller.identity, {person.sid}, on=True)
        await self._subscribe(identity, self._caller_sids(), on=True)
        self.bridged = True
        return Result("connected")

    # ------------------------------------------------------------------ helpers

    async def _say(self, text: str) -> None:
        handle = self._session.say(text, allow_interruptions=False, add_to_chat_ctx=False)
        await handle.wait_for_playout()

    def _caller_sids(self) -> set[str]:
        return _audio_sids(self._caller.track_publications.values())

    async def _subscribe(self, identity: str, sids: set[str], *, on: bool) -> None:
        if not sids:
            return
        try:
            await self._ctx.api.room.update_subscriptions(
                api.UpdateSubscriptionsRequest(
                    room=self._ctx.room.name,
                    identity=identity,
                    track_sids=sorted(sids),
                    subscribe=on,
                )
            )
        except api.TwirpError as e:  # the participant has just left
            log.debug("subscription change failed", extra={"error": repr(e)})

    async def _audio_of(self, identity: str) -> rtc.RemoteTrackPublication | None:
        """The person's audio, subscribed by the agent, once it arrives."""
        room = self._ctx.room
        deadline = asyncio.get_running_loop().time() + JOIN_S
        while asyncio.get_running_loop().time() < deadline:
            p = room.remote_participants.get(identity)
            if p is not None:
                for pub in p.track_publications.values():
                    if pub.kind == rtc.TrackKind.KIND_AUDIO and pub.track is not None:
                        return pub
            await asyncio.sleep(0.1)
        return None

    async def _remove(self, identity: str) -> None:
        if identity not in self._ctx.room.remote_participants:
            return
        with contextlib.suppress(api.TwirpError):
            await self._ctx.api.room.remove_participant(
                api.RoomParticipantIdentity(room=self._ctx.room.name, identity=identity)
            )


def _audio_sids(pubs: Iterable[rtc.TrackPublication]) -> set[str]:
    return {p.sid for p in pubs if p.kind == rtc.TrackKind.KIND_AUDIO}


def _sip_status(e: api.TwirpError) -> int | None:
    raw = (e.metadata or {}).get("sip_status_code")
    try:
        return int(raw) if raw is not None else None
    except ValueError:
        return None


class Ear:
    """The person's words, through the call's own speech-to-text (wrapped with the voice
    activity detector when the STT can't stream), apart from the conversation with the caller."""

    def __init__(self, session: AgentSession[Any], track: Any) -> None:
        engine = session.stt
        if engine is None:
            raise RuntimeError("the session has no speech-to-text")
        if not engine.capabilities.streaming:
            if session.vad is None:
                raise RuntimeError("a non-streaming STT needs a VAD")
            engine = stt.StreamAdapter(stt=engine, vad=session.vad)
        self._stream = engine.stream()
        self._audio = rtc.AudioStream(track, sample_rate=16000, num_channels=1)
        self._heard: asyncio.Queue[str] = asyncio.Queue()
        self._tasks: list[asyncio.Task[None]] = []

    async def __aenter__(self) -> Ear:
        self._tasks = [asyncio.create_task(self._feed()), asyncio.create_task(self._read())]
        return self

    async def __aexit__(self, *_: object) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self._stream.aclose()
        await self._audio.aclose()

    async def _feed(self) -> None:
        async for ev in self._audio:
            self._stream.push_frame(ev.frame)

    async def _read(self) -> None:
        async for ev in self._stream:
            final = ev.type == stt.SpeechEventType.FINAL_TRANSCRIPT and ev.alternatives
            if final and (text := ev.alternatives[0].text.strip()):
                log.info("person said", extra={"text": text})
                await self._heard.put(text)

    async def answer(self, timeout_s: float, left: asyncio.Event) -> bool | None:
        """The first yes or no heard within `timeout_s`; None for neither, or a hang-up."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while (remaining := deadline - loop.time()) > 0 and not left.is_set():
            gone = asyncio.create_task(left.wait())
            heard = asyncio.create_task(self._heard.get())
            done, pending = await asyncio.wait(
                {gone, heard}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
            )
            for t in pending:
                t.cancel()
            if heard in done and (answer := handoff.answer_of(heard.result())) is not None:
                return answer
        return None
