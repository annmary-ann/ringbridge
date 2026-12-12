import io
import json
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest

from ringbridge_sim import __main__ as cli
from ringbridge_sim import bench, stats
from ringbridge_sim.caller import Ear, loud
from ringbridge_sim.voice import resample, trim, wav_to_pcm

SPEC = Path(__file__).parents[3] / "examples" / "bench" / "fake-agent.yaml"


class FakeServer:
    """Just enough of the control plane for the benchmark's setup and lookups."""

    def __init__(self) -> None:
        self.agents: list[dict[str, Any]] = []
        self.trunks: list[dict[str, Any]] = []
        self.numbers: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []
        self.requests: list[str] = []

    def handle(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(f"{req.method} {req.url.path}")
        path, method = req.url.path, req.method
        if path == "/v1/agents" and method == "GET":
            return httpx.Response(200, json=self.agents)
        if path == "/v1/agents":
            agent = {"id": "a1", **json.loads(req.content)}
            self.agents.append(agent)
            return httpx.Response(201, json=agent)
        if path.endswith("/versions"):
            assert req.headers["content-type"] == "application/yaml"
            return httpx.Response(201, json={"version": 3})
        if path == "/v1/sip-trunks" and method == "GET":
            return httpx.Response(200, json=self.trunks)
        if path == "/v1/sip-trunks":
            trunk = {"id": "t1", **json.loads(req.content)}
            self.trunks.append(trunk)
            return httpx.Response(201, json=trunk)
        if path == "/v1/phone-numbers" and method == "GET":
            return httpx.Response(200, json=self.numbers)
        if path == "/v1/phone-numbers":
            number = {"id": "n1", **json.loads(req.content)}
            self.numbers.append(number)
            return httpx.Response(201, json=number)
        if path.startswith("/v1/phone-numbers/"):
            self.numbers[0] |= json.loads(req.content)
            return httpx.Response(200, json=self.numbers[0])
        if path == "/v1/calls":
            return httpx.Response(200, json=self.calls)
        return httpx.Response(404, json={"detail": "not found"})


@pytest.fixture
def server() -> FakeServer:
    return FakeServer()


@pytest.fixture
def cp(server: FakeServer) -> bench.ControlPlane:
    http = httpx.AsyncClient(base_url="http://cp", transport=httpx.MockTransport(server.handle))
    return bench.ControlPlane("http://cp", http=http)


@pytest.mark.anyio
async def test_setup_publishes_and_points_the_number_once(
    server: FakeServer, cp: bench.ControlPlane
) -> None:
    agent = await cp.publish(bench.load_spec(SPEC))
    assert agent == {"id": "a1", "name": "bench-fake", "version": 3}
    await cp.point_number(bench.BENCH_NUMBER, agent["id"])
    assert server.trunks[0]["name"] == bench.BENCH_TRUNK
    assert server.numbers[0]["agent_id"] == "a1"

    # A second run reuses the agent, trunk and number.
    await cp.publish(bench.load_spec(SPEC))
    await cp.point_number(bench.BENCH_NUMBER, "a1")
    assert len(server.agents) == len(server.trunks) == len(server.numbers) == 1
    assert "PATCH /v1/phone-numbers/n1" in server.requests
    await cp.aclose()


@pytest.mark.anyio
async def test_finished_call_waits_for_the_end(server: FakeServer, cp: bench.ControlPlane) -> None:
    since = datetime.now(UTC)
    old = (since - timedelta(minutes=1)).isoformat()
    server.calls = [
        {"id": "c0", "to_number": "+1555", "created_at": old, "ended_at": old, "status": "x"},
    ]
    with pytest.raises(TimeoutError, match="no call recorded"):
        await cp.finished_call("+1555", since, timeout_s=0)
    now = datetime.now(UTC).isoformat()
    server.calls.insert(
        0, {"id": "c1", "to_number": "+1555", "created_at": now, "ended_at": now, "status": "ok"}
    )
    assert (await cp.finished_call("+1555", since))["id"] == "c1"


@pytest.mark.anyio
async def test_errors_say_what_failed(cp: bench.ControlPlane) -> None:
    with pytest.raises(RuntimeError, match="GET /v1/calls/x/events: 404"):
        await cp.events("x")


RESULT = {
    "meta": {
        "label": "fake providers",
        "date": "2026-12-12T10:00:00+00:00",
        "mode": "web",
        "voice": {"stt": {"provider": "fake"}, "llm": {"provider": "ollama", "model": "q"}},
        "hardware": "a test machine",
        "runs": 2,
    },
    "summary": {
        "exchanges": 3,
        "unheard": 1,
        "stages": {"overhead_ms": {"n": 2, "p50": 100.0, "p95": 190.0, "max": 200.0}},
    },
}


def test_report_says_what_was_measured_and_on_what() -> None:
    text = bench.report(RESULT)
    assert "### fake providers" in text
    assert "2 calls over web, 3 exchanges (1 without" in text
    assert "STT fake, LLM ollama (q), TTS ?" in text
    assert "Turn-taking: defaults" in text
    assert "| Overhead: everything but models and the turn wait | 100 | 190 | 200 | 2 |" in text


def test_report_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    f = tmp_path / "r.json"
    f.write_text(json.dumps(RESULT))
    assert cli.main(["report", str(f)]) == 0
    assert "### fake providers" in capsys.readouterr().out


def test_budget_argument() -> None:
    assert cli._budget("overhead_ms:250:400") == stats.Budget("overhead_ms", 250, 400)
    for bad in ("overhead_ms:250", "nope:1:2", "overhead_ms:a:b"):
        with pytest.raises(Exception, match=bad.split(":")[0]):
            cli._budget(bad)


def test_hardware_is_described() -> None:
    assert "logical CPUs" in bench.hardware()


def wav(samples: np.ndarray, rate: int, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples.astype(np.int16).tobytes())
    return buf.getvalue()


def test_wav_to_pcm_resamples_and_downmixes() -> None:
    mono = wav_to_pcm(wav(np.full(1600, 1000), 16000))
    assert len(mono) == 4800  # 0.1 s at 48 kHz
    stereo = wav_to_pcm(wav(np.tile([1000, 3000], 160), 16000, channels=2))
    assert len(stereo) == 480
    assert int(stereo[0]) == 2000
    assert len(resample(np.zeros(0, np.int16), 8000, 48000)) == 0


def test_wav_to_pcm_needs_16_bit() -> None:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(1)
        w.setframerate(8000)
        w.writeframes(b"\x80" * 80)
    with pytest.raises(ValueError, match="16-bit"):
        wav_to_pcm(buf.getvalue())


@pytest.mark.anyio
async def test_ear_times_a_reply() -> None:
    ear = Ear(end_silence_s=0.0)
    quiet, tone = np.zeros(480, np.int16), np.full(480, 2000, np.int16)
    assert not loud(quiet)
    assert not loud(np.zeros(0, np.int16))
    ear.hear(quiet, 1.0)
    assert await ear.reply(0.01) is None
    ear.hear(tone, 2.0)
    ear.hear(tone, 2.5)
    ear.hear(quiet, 3.0)
    assert await ear.reply(1) == (2.0, 2.5)
    assert not ear.started.is_set()


def test_trim_drops_padding_around_speech() -> None:
    quiet, speech = np.zeros(4800, np.int16), np.full(960, 3000, np.int16)
    assert len(trim(np.concatenate([quiet, speech, quiet]))) == 960
    assert len(trim(quiet)) == 4800  # nothing to keep: leave it alone
    assert len(trim(np.zeros(10, np.int16))) == 10


def test_turn_overrides_are_merged_into_the_spec() -> None:
    doc = bench.load_spec(SPEC, {"min_silence_s": 0.3, "allow_interruptions": False})
    assert doc["spec"]["voice"]["turn"] == {"min_silence_s": 0.3, "allow_interruptions": False}
    assert "turn" not in bench.load_spec(SPEC)["spec"]["voice"]


def test_turn_argument() -> None:
    assert cli._turn("min_silence_s=0.3") == ("min_silence_s", 0.3)
    assert cli._turn("allow_interruptions=false") == ("allow_interruptions", False)
    with pytest.raises(Exception, match="key=value"):
        cli._turn("min_silence_s")
