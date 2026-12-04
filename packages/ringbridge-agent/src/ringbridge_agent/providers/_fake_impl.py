"""LiveKit Agents components behind the `fake` providers. Imported only when one is built."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from livekit.agents import (
    DEFAULT_API_CONNECT_OPTIONS,
    APIConnectionError,
    APIConnectOptions,
    LanguageCode,
    llm,
    stt,
    tts,
)
from livekit.agents.utils import AudioBuffer

SAMPLE_RATE = 24000


class FakeSTT(stt.STT[Any]):
    def __init__(self, *, text: str, fail: bool, language: str) -> None:
        super().__init__(capabilities=stt.STTCapabilities(streaming=False, interim_results=False))
        self._text, self._fail, self._language = text, fail, language

    @property
    def model(self) -> str:
        return "fake"

    @property
    def provider(self) -> str:
        return "ringbridge-fake"

    async def _recognize_impl(
        self,
        buffer: AudioBuffer,  # noqa: ARG002 - LiveKit's signature; a fake ignores the audio
        *,
        language: Any = None,  # noqa: ARG002
        conn_options: APIConnectOptions,  # noqa: ARG002
    ) -> stt.SpeechEvent:
        if self._fail:
            raise APIConnectionError("fake STT is set to fail")
        return stt.SpeechEvent(
            type=stt.SpeechEventType.FINAL_TRANSCRIPT,
            alternatives=[stt.SpeechData(language=LanguageCode(self._language), text=self._text)],
        )


class FakeLLM(llm.LLM[Any]):
    def __init__(self, *, reply: str, fail: bool, delay_s: float) -> None:
        super().__init__()
        self.reply, self.fail, self.delay_s = reply, fail, delay_s

    @property
    def model(self) -> str:
        return "fake"

    @property
    def provider(self) -> str:
        return "ringbridge-fake"

    def chat(
        self,
        *,
        chat_ctx: llm.ChatContext,
        tools: list[llm.Tool] | None = None,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
        **_: Any,
    ) -> llm.LLMStream:
        return _FakeLLMStream(self, chat_ctx=chat_ctx, tools=tools or [], conn_options=conn_options)


class _FakeLLMStream(llm.LLMStream):
    _llm: FakeLLM

    async def _run(self) -> None:
        if self._llm.delay_s:
            await asyncio.sleep(self._llm.delay_s)
        if self._llm.fail:
            raise APIConnectionError("fake LLM is set to fail")
        request_id = uuid.uuid4().hex
        for word in self._llm.reply.split(" "):
            self._event_ch.send_nowait(
                llm.ChatChunk(
                    id=request_id, delta=llm.ChoiceDelta(role="assistant", content=word + " ")
                )
            )


class FakeTTS(tts.TTS[Any]):
    """Silence, 40 ms per character, so the pipeline has real audio frames to play."""

    def __init__(self, *, fail: bool) -> None:
        super().__init__(
            capabilities=tts.TTSCapabilities(streaming=False),
            sample_rate=SAMPLE_RATE,
            num_channels=1,
        )
        self.fail = fail

    @property
    def model(self) -> str:
        return "fake"

    @property
    def provider(self) -> str:
        return "ringbridge-fake"

    def synthesize(
        self, text: str, *, conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS
    ) -> tts.ChunkedStream:
        return _FakeChunkedStream(tts=self, input_text=text, conn_options=conn_options)


class _FakeChunkedStream(tts.ChunkedStream):
    _tts: FakeTTS

    async def _run(self, output_emitter: tts.AudioEmitter) -> None:
        if self._tts.fail:
            raise APIConnectionError("fake TTS is set to fail")
        output_emitter.initialize(
            request_id=uuid.uuid4().hex,
            sample_rate=SAMPLE_RATE,
            num_channels=1,
            mime_type="audio/pcm",
        )
        samples = int(SAMPLE_RATE * 0.04 * max(len(self.input_text), 1))
        output_emitter.push(b"\x00\x00" * samples)
        output_emitter.flush()
