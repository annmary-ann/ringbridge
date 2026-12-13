"""Provider registry, option validation and resolution. No LiveKit needed."""

from __future__ import annotations

from importlib.metadata import EntryPoint
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from ringbridge_agent.providers import (
    BuildContext,
    ProviderError,
    ProviderFactory,
    Registry,
    openai_compatible,
    registry,
)
from ringbridge_agent.providers.fake import Fake
from ringbridge_agent.providers.openai_compatible import Ollama, OpenAICompatible, Speaches
from ringbridge_core.spec import AgentSpec, load_file
from ringbridge_core.spec.models import LLMRef, ProviderRef

EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "dental-clinic" / "agent.yaml"


def test_builtins_are_discovered_through_entry_points() -> None:
    found = [(f.kind, f.id) for f in Registry.discover()]
    assert found == [
        ("llm", "fake"), ("llm", "ollama"), ("llm", "openai-compatible"),
        ("stt", "fake"), ("stt", "openai-compatible"), ("stt", "speaches"),
        ("tts", "fake"), ("tts", "openai-compatible"), ("tts", "speaches"),
    ]  # fmt: skip


class _Named(ProviderFactory):
    def __init__(self, kind: Any, provider_id: str) -> None:
        self.kind, self.id, self.description = kind, provider_id, "test"

    def create(self, ref: ProviderRef, ctx: BuildContext) -> Any:
        return None


@pytest.mark.parametrize(
    ("factories", "message"),
    [
        ([_Named("llm", "dup"), _Named("llm", "dup")], "both called 'dup'"),
        ([_Named("vad", "x1")], "unknown kind"),
        ([_Named("llm", "Bad_Name")], "lowercase"),
    ],
)
def test_registry_rejects_bad_factories(factories: list[ProviderFactory], message: str) -> None:
    with pytest.raises(ProviderError, match=message):
        Registry(factories)


def test_same_id_for_different_kinds_is_fine() -> None:
    r = Registry([_Named("llm", "acme"), _Named("tts", "acme")])
    assert r.ids("llm") == ["acme"]
    assert r.ids("stt") == []


def test_entry_point_must_be_a_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    bogus = EntryPoint(name="bogus", value="builtins:dict", group=registry.ENTRY_POINT_GROUP)
    monkeypatch.setattr(registry, "entry_points", lambda group: [bogus])
    with pytest.raises(ProviderError, match="'bogus' is not a ProviderFactory"):
        Registry.discover()


def test_entry_point_may_be_a_class(monkeypatch: pytest.MonkeyPatch) -> None:
    class Acme(_Named):
        def __init__(self) -> None:
            super().__init__("tts", "acme")

    ep = EntryPoint(name="acme", value="x:y", group=registry.ENTRY_POINT_GROUP)
    monkeypatch.setattr(EntryPoint, "load", lambda self: Acme)
    monkeypatch.setattr(registry, "entry_points", lambda group: [ep])
    assert [f.id for f in Registry.discover()] == ["acme"]


def test_unknown_provider_lists_what_is_installed() -> None:
    with pytest.raises(
        ProviderError,
        match=r"no stt provider 'deepgram' is installed "
        r"\(installed: fake, openai-compatible, speaches\)",
    ):
        Registry.discover().get("stt", "deepgram")


@pytest.mark.parametrize(
    ("factory", "ref", "expected"),
    [
        (OpenAICompatible("llm"), LLMRef(provider="openai-compatible"), ["needs a model"]),
        (OpenAICompatible("tts"), ProviderRef(provider="x", model="m", options={"speed": 9}),
         ["options.speed: 9 is greater than the maximum of 4.0"]),
        (OpenAICompatible("stt"),
         ProviderRef(provider="x", model="m", options={"base_url": "localhost"}),
         ["options.base_url: 'localhost' does not match '^https?://'"]),
        (OpenAICompatible("llm"),
         LLMRef(provider="x", model="m", options={"api_key_env": "my key"}),
         ["options.api_key_env: 'my key' does not match '^[A-Z][A-Z0-9_]{0,63}$'"]),
        (Fake("llm"), LLMRef(provider="fake", options={"reply": "hi", "colour": "red"}),
         ["options: Additional properties are not allowed ('colour' was unexpected)"]),
        (Ollama(), LLMRef(provider="ollama"), []),
    ],
)  # fmt: skip
def test_option_problems(factory: ProviderFactory, ref: ProviderRef, expected: list[str]) -> None:
    problems = factory.problems(ref)
    assert len(problems) == len(expected), problems
    for want, got in zip(expected, problems, strict=True):
        assert want in got


def test_example_agent_uses_only_installed_providers() -> None:
    report = load_file(EXAMPLE)
    assert report.spec is not None
    assert Registry.discover().check_spec(report.spec) == []


def test_check_spec_reports_every_provider_block_with_its_path() -> None:
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    data["spec"]["language"]["allowed"] = ["hi-IN"]
    data["spec"]["voice"] = {
        "stt": {"provider": "deepgram", "model": "nova-3"},
        "llm": {"provider": "ollama", "options": {"timeout_s": -1}},
        "tts": {"provider": "fake"},
        "fallbacks": {"llm": [{"provider": "openai-compatible"}]},
        "overrides": {"hi-IN": {"tts": {"provider": "sarvam"}}},
    }
    spec = AgentSpec.model_validate(data)
    issues = Registry.discover().check_spec(spec)
    got = {(i.dotted, i.message.split(" (")[0]) for i in issues}
    assert got == {
        ("spec.voice.stt", "no stt provider 'deepgram' is installed"),
        ("spec.voice.llm", "options.timeout_s: -1 is less than or equal to the minimum of 0"),
        ("spec.voice.fallbacks.llm[0]", "llm provider 'openai-compatible' needs a model"),
        ("spec.voice.overrides.hi-IN.tts", "no tts provider 'sarvam' is installed"),
    }


# ------------------------------------------------------------------ resolution


def test_build_context_secrets() -> None:
    ctx = BuildContext(env={"KEY": "s3cret"})
    assert ctx.secret("KEY") == "s3cret"
    with pytest.raises(ProviderError, match="MISSING is not set"):
        ctx.secret("MISSING")


def test_openai_compatible_resolution() -> None:
    f = OpenAICompatible("llm")
    ctx = BuildContext(env={"RINGBRIDGE_PROVIDER_GROQ_API_KEY": "gsk"})
    hosted = LLMRef(
        provider="openai-compatible",
        model="llama",
        options={
            "base_url": "https://api.groq.com/openai/v1/",
            "api_key_env": "RINGBRIDGE_PROVIDER_GROQ_API_KEY",
        },
    )
    assert f.base_url(hosted, ctx) == "https://api.groq.com/openai/v1"
    assert f.api_key(hosted, ctx) == "gsk"
    local = LLMRef(provider="openai-compatible", model="m")
    assert f.base_url(local, ctx) is None  # the SDK's default: api.openai.com
    assert f.api_key(local, ctx) == "not-needed"
    with pytest.raises(ProviderError):
        f.api_key(local.model_copy(update={"options": {"api_key_env": "NOPE"}}), ctx)


def test_local_presets_default_to_the_dev_stack() -> None:
    ctx = BuildContext()
    ollama, stt, tts = Ollama(), Speaches("stt"), Speaches("tts")
    assert ollama.base_url(LLMRef(provider="ollama"), ctx) == "http://localhost:11436/v1"
    assert ollama.model(LLMRef(provider="ollama")) == "qwen3:4b-instruct"
    assert stt.model(ProviderRef(provider="speaches")) == "Systran/faster-whisper-base"
    assert tts.model(ProviderRef(provider="speaches")) == "speaches-ai/piper-en_US-amy-low"
    assert tts.voice(ProviderRef(provider="speaches")) == "amy"
    own = BuildContext(env={"RINGBRIDGE_OLLAMA_URL": "http://localhost:11434"})
    assert ollama.base_url(LLMRef(provider="ollama"), own) == "http://localhost:11434/v1"
    explicit = LLMRef(provider="ollama", options={"base_url": "http://gpu-box:11434/v1/"})
    assert ollama.base_url(explicit, own) == "http://gpu-box:11434/v1"


# ------------------------------------------------------------------ warm-up


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, int]]:
    seen: list[tuple[str, str, int]] = []
    status = {"/api/ps/Systran/faster-whisper-base": 409}

    def handler(req: httpx.Request) -> httpx.Response:
        code = status.get(req.url.path, 200)
        seen.append((req.method, str(req.url), code))
        return httpx.Response(code, json={})

    monkeypatch.setattr(openai_compatible, "_TRANSPORT", httpx.MockTransport(handler))
    return seen


@pytest.mark.anyio
async def test_ollama_warm_up_loads_and_keeps_the_model(requests: list[Any]) -> None:
    await Ollama().warm_up(LLMRef(provider="ollama"), BuildContext())
    assert requests == [("POST", "http://localhost:11436/api/generate", 200)]


@pytest.mark.anyio
async def test_speaches_warm_up_downloads_then_loads(requests: list[Any]) -> None:
    await Speaches("stt").warm_up(ProviderRef(provider="speaches"), BuildContext())
    assert [(m, u.split("8089")[1]) for m, u, _ in requests] == [
        ("POST", "/v1/models/Systran/faster-whisper-base"),
        ("POST", "/api/ps/Systran/faster-whisper-base"),  # 409 already loaded: fine
    ]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
