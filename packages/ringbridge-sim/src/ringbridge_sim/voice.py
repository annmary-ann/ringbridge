"""The scripted caller's voice: text to 48 kHz mono 16-bit audio.

- `espeak`: espeak-ng on this machine. Robotic but free, offline and in every Linux distro, so
  it is what CI uses. Speech recognisers understand it well enough for scripted lines.
- `speech-api`: any OpenAI-compatible `/v1/audio/speech` endpoint, e.g. the local Speaches
  server from `poe up-local` (Piper voices) or a hosted one with your own key.
"""

from __future__ import annotations

import asyncio
import io
import shutil
import wave
from typing import Protocol

import httpx
import numpy as np

RATE = 48000


class CallerVoice(Protocol):
    async def speak(self, text: str) -> np.ndarray:
        """`text` as 48 kHz mono int16 samples."""
        ...


def wav_to_pcm(data: bytes, rate: int = RATE) -> np.ndarray:
    """A mono 16-bit WAV file as int16 samples at `rate`."""
    with wave.open(io.BytesIO(data)) as w:
        if w.getsampwidth() != 2:
            raise ValueError(f"expected 16-bit audio, got {8 * w.getsampwidth()}-bit")
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        channels, src = w.getnchannels(), w.getframerate()
    if channels > 1:
        pcm = pcm.reshape(-1, channels).mean(axis=1).astype(np.int16)
    return resample(pcm, src, rate)


def resample(pcm: np.ndarray, src: int, dst: int) -> np.ndarray:
    if src == dst or len(pcm) == 0:
        return pcm.astype(np.int16)
    idx = np.arange(0, len(pcm), src / dst)
    out: np.ndarray = np.interp(idx, np.arange(len(pcm)), pcm).astype(np.int16)
    return out


def trim(pcm: np.ndarray, rate: int = RATE, threshold: float = 300.0) -> np.ndarray:
    """Without leading and trailing silence, so "the caller stopped talking" is the last speech
    sample, not the end of padding a TTS engine adds (espeak-ng adds a few hundred ms).
    """
    frame = rate // 100
    n = len(pcm) // frame
    if n == 0:
        return pcm
    frames = pcm[: n * frame].astype(np.float64).reshape(n, frame)
    voiced = np.flatnonzero(np.sqrt((frames**2).mean(axis=1)) > threshold)
    if len(voiced) == 0:
        return pcm
    return pcm[voiced[0] * frame : (voiced[-1] + 1) * frame]


class _Cached:
    """Each line is synthesised once per run: benchmarks repeat the same script."""

    def __init__(self) -> None:
        self._cache: dict[str, np.ndarray] = {}

    async def speak(self, text: str) -> np.ndarray:
        if text not in self._cache:
            self._cache[text] = trim(await self._synth(text))
        return self._cache[text]

    async def _synth(self, text: str) -> np.ndarray:
        raise NotImplementedError


class Espeak(_Cached):
    def __init__(self, voice: str = "en-us", words_per_minute: int = 160) -> None:
        super().__init__()
        exe = shutil.which("espeak-ng") or shutil.which("espeak")
        if exe is None:
            raise RuntimeError(
                "espeak-ng is not installed (apt install espeak-ng), "
                "or use --caller-voice speech-api with a speech server"
            )
        self.exe, self.voice, self.wpm = exe, voice, words_per_minute

    async def _synth(self, text: str) -> np.ndarray:
        proc = await asyncio.create_subprocess_exec(
            self.exe, "--stdout", "-v", self.voice, "-s", str(self.wpm), text,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )  # fmt: skip
        out, err = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"espeak-ng failed: {err.decode(errors='replace')[:300]}")
        return wav_to_pcm(out)


class SpeechApi(_Cached):
    def __init__(self, base_url: str, model: str, voice: str, api_key: str | None = None) -> None:
        super().__init__()
        self.base_url, self.model, self.voice = base_url.rstrip("/"), model, voice
        self.headers = {"authorization": f"Bearer {api_key}"} if api_key else {}

    async def _synth(self, text: str) -> np.ndarray:
        async with httpx.AsyncClient(timeout=120) as http:
            r = await http.post(
                f"{self.base_url}/v1/audio/speech",
                headers=self.headers,
                json={
                    "model": self.model,
                    "voice": self.voice,
                    "input": text,
                    "response_format": "wav",
                },
            )
            r.raise_for_status()
        return wav_to_pcm(r.content)
