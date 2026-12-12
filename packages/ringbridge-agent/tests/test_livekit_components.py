"""Building real LiveKit Agents components. Needs LiveKit's audio libraries, so these tests are
skipped where they can't load (Windows with Smart App Control); CI runs them on Linux."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

# PyAV (audio decoding) is what Windows Smart App Control blocks; LiveKit Agents needs it.
pytest.importorskip("av", reason="PyAV cannot load here (see CONTRIBUTING)")
pytest.importorskip("livekit.agents")

from livekit import rtc
from livekit.agents import AgentSession, llm, stt, tts

from ringbridge_agent.pipeline import build_components, build_session, plan, warm_up
from ringbridge_agent.providers import BuildContext, ProviderFactory, Registry
from ringbridge_agent.testing import ContractError, check_provider_contract
from ringbridge_core.spec import AgentSpec
from ringbridge_core.spec.models import LLMRef, ProviderRef

REGISTRY = Registry.discover()
EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "dental-clinic" / "agent.yaml"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def spec_factory() -> Callable[..., AgentSpec]:
    """The dental example, optionally with a different `voice` section."""

    def make(voice: dict[str, Any] | None = None) -> AgentSpec:
        data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
        if voice is not None:
            data["spec"]["voice"] = voice
        return AgentSpec.model_validate(data)

    return make


@pytest.mark.parametrize("factory", list(REGISTRY), ids=lambda f: f"{f.kind}-{f.id}")
def test_every_builtin_passes_the_contract(factory: ProviderFactory) -> None:
    check_provider_contract(factory, env={})


def test_contract_catches_a_provider_that_accepts_anything() -> None:
    class Sloppy(ProviderFactory):
        kind, id, description = "llm", "sloppy", "accepts any option"

        def options_schema(self) -> dict[str, Any]:
            return {"type": "object"}

        def create(self, ref: ProviderRef, ctx: BuildContext) -> Any:
            return None

    with pytest.raises(ContractError, match="additionalProperties"):
        check_provider_contract(Sloppy())


def test_contract_checks_the_component_type() -> None:
    class Wrong(ProviderFactory):
        kind, id, description = "tts", "wrong", "returns the wrong thing"

        def create(self, ref: ProviderRef, ctx: BuildContext) -> Any:
            return object()

    with pytest.raises(ContractError, match="returned object"):
        check_provider_contract(Wrong(), ProviderRef(provider="wrong"))


def fake_ref(kind: str, **options: Any) -> Any:
    cls = LLMRef if kind == "llm" else ProviderRef
    return cls(provider="fake", options=options)


async def collect_llm(model: llm.LLM[Any]) -> str:
    stream = model.chat(chat_ctx=llm.ChatContext.empty())
    parts = []
    async with stream:
        async for chunk in stream:
            if chunk.delta and chunk.delta.content:
                parts.append(chunk.delta.content)
    return "".join(parts).strip()


@pytest.mark.anyio
async def test_fake_llm_replies() -> None:
    model = REGISTRY.get("llm", "fake").create(
        fake_ref("llm", reply="Which day suits you?"), BuildContext()
    )
    assert await collect_llm(model) == "Which day suits you?"


@pytest.mark.anyio
async def test_llm_fallback_takes_over_when_the_main_one_fails() -> None:
    ctx = BuildContext()
    broken = REGISTRY.get("llm", "fake").create(fake_ref("llm", fail=True), ctx)
    backup = REGISTRY.get("llm", "fake").create(fake_ref("llm", reply="Backup here."), ctx)
    assert (
        await collect_llm(llm.FallbackAdapter([broken, backup], attempt_timeout=2))
        == "Backup here."
    )


@pytest.mark.anyio
async def test_fake_stt_and_tts() -> None:
    ctx = BuildContext(language="en")
    hearing = REGISTRY.get("stt", "fake").create(fake_ref("stt", text="ten o'clock"), ctx)
    frame = rtc.AudioFrame(b"\x00\x00" * 480, 48000, 1, 480)
    event = await hearing.recognize(buffer=[frame])
    assert event.alternatives[0].text == "ten o'clock"

    voice = REGISTRY.get("tts", "fake").create(fake_ref("tts"), ctx)
    frames = [ev.frame async for ev in voice.synthesize("Hello")]
    seconds = sum(f.samples_per_channel for f in frames) / voice.sample_rate
    assert seconds == pytest.approx(0.2, abs=0.05)  # 40 ms per character
    assert not any(any(f.data) for f in frames)  # silence by default

    tone = REGISTRY.get("tts", "fake").create(fake_ref("tts", tone_hz=440), ctx)
    loud = [ev.frame async for ev in tone.synthesize("Hello")]
    assert max(max(f.data) for f in loud) > 5000  # audible: a tone a listener can detect


FAKE_VOICE: dict[str, Any] = {
    "stt": {"provider": "fake"},
    "llm": {"provider": "fake"},
    "tts": {"provider": "fake"},
    "fallbacks": {"llm": [{"provider": "fake", "options": {"reply": "b"}}]},
}


def test_build_components_wraps_fallbacks(spec_factory: Any) -> None:
    parts = build_components(plan(spec_factory(FAKE_VOICE)), REGISTRY, env={})
    assert isinstance(parts["stt"], stt.STT)
    assert isinstance(parts["llm"], llm.FallbackAdapter)
    assert isinstance(parts["tts"], tts.TTS)
    assert not isinstance(parts["tts"], tts.FallbackAdapter)


@pytest.mark.anyio
async def test_build_session_applies_turn_settings(spec_factory: Any) -> None:
    """A worker builds sessions inside its event loop; so does this test."""
    voice = {
        "stt": {"provider": "fake"},
        "llm": {"provider": "fake"},
        "tts": {"provider": "fake"},
        "turn": {"min_endpointing_delay_s": 0.2, "allow_interruptions": False},
    }
    session = build_session(plan(spec_factory(voice)), REGISTRY, env={})
    assert isinstance(session, AgentSession)
    assert session.options.endpointing["min_delay"] == 0.2
    assert session.options.endpointing["max_delay"] == 3.0
    assert session.options.interruption["enabled"] is False


def test_local_providers_build_without_connecting(spec_factory: Any) -> None:
    """Building never touches the network; only warm_up and calls do."""
    parts = build_components(plan(spec_factory()), REGISTRY, env={})
    assert {type(p).__module__.split(".")[2] for p in parts.values()} == {"openai"}


@pytest.mark.anyio
async def test_warm_up_failures_are_logged_not_raised(
    spec_factory: Any, caplog: pytest.LogCaptureFixture
) -> None:
    env = {
        "RINGBRIDGE_OLLAMA_URL": "http://127.0.0.1:1",
        "RINGBRIDGE_SPEECH_URL": "http://127.0.0.1:1",
    }
    await warm_up(plan(spec_factory()), REGISTRY, env)
    stages = sorted(
        getattr(r, "stage", "") for r in caplog.records if r.getMessage() == "warm-up failed"
    )
    assert stages == ["llm", "stt", "tts"]


@pytest.mark.anyio
async def test_session_uses_each_providers_time_limits(spec_factory: Any) -> None:
    """LiveKit's own 10 s per request would cut off a CPU model; the provider's limit wins."""
    voice = {
        "stt": {"provider": "speaches"},
        "llm": {"provider": "ollama", "options": {"timeout_s": 120}},
        "tts": {"provider": "fake"},
        "fallbacks": {"llm": [{"provider": "fake"}]},
    }
    p = plan(spec_factory(voice))
    session = build_session(p, REGISTRY, env={})
    opts = session.conn_options
    assert (opts.llm_conn_options.timeout, opts.llm_conn_options.max_retry) == (120, 0)
    assert opts.llm_conn_options.liveness_timeout == 120
    assert (opts.stt_conn_options.timeout, opts.stt_conn_options.max_retry) == (60, 0)
    assert (opts.tts_conn_options.timeout, opts.tts_conn_options.max_retry) == (10, 3)
    parts = build_components(p, REGISTRY, env={})
    assert parts["llm"]._attempt_timeout == 120
