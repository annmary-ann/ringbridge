"""Which providers a call uses, and how turns are taken. No LiveKit needed."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from ringbridge_agent.pipeline import check, plan
from ringbridge_agent.providers import ProviderError, Registry
from ringbridge_core.spec import AgentSpec
from ringbridge_core.spec.models import TurnConfig

EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "dental-clinic" / "agent.yaml"


def spec_with(voice: dict[str, Any] | None = None, **language: Any) -> AgentSpec:
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    if voice is not None:
        data["spec"]["voice"] = voice
    data["spec"]["language"].update(language)
    return AgentSpec.model_validate(data)


def test_example_plan_uses_the_local_providers() -> None:
    p = plan(spec_with())
    assert p.locale == "en-IN"
    assert p.language == "en"
    assert [r.provider for r in p.stt] == ["speaches"]
    assert [(r.provider, r.model, r.temperature) for r in p.llm] == [
        ("ollama", "qwen3:4b-instruct", 0.3)
    ]
    assert [(r.provider, r.voice) for r in p.tts] == [("speaches", "amy")]
    assert p.turn == TurnConfig()
    assert check(p, Registry.discover()) == []


VOICE: dict[str, Any] = {
    "stt": {"provider": "speaches"},
    "llm": {"provider": "ollama"},
    "tts": {"provider": "speaches"},
    "fallbacks": {
        "llm": [{"provider": "openai-compatible", "model": "llama-3.3-70b"}],
        "tts": [{"provider": "fake"}],
    },
    "turn": {"min_silence_s": 0.3, "max_endpointing_delay_s": 1.5, "allow_interruptions": False},
    "overrides": {"hi-IN": {"stt": {"provider": "openai-compatible", "model": "whisper-1"}}},
}


def test_fallbacks_follow_the_main_provider() -> None:
    p = plan(spec_with(VOICE, allowed=["hi-IN"]))
    assert [r.provider for r in p.llm] == ["ollama", "openai-compatible"]
    assert [r.provider for r in p.tts] == ["speaches", "fake"]
    assert [r.provider for r in p.stt] == ["speaches"]
    assert p.turn.min_silence_s == 0.3
    assert p.turn.allow_interruptions is False
    assert p.turn.min_endpointing_delay_s == 0.5  # default kept


def test_locale_override_replaces_only_its_stage() -> None:
    p = plan(spec_with(VOICE, allowed=["hi-IN"]), "hi-IN")
    assert p.language == "hi"
    assert [(r.provider, r.model) for r in p.stt] == [("openai-compatible", "whisper-1")]
    assert [r.provider for r in p.llm] == ["ollama", "openai-compatible"]


def test_unknown_locale_is_refused() -> None:
    with pytest.raises(ProviderError, match="ta-IN is not in this agent's languages"):
        plan(spec_with(), "ta-IN")


def test_check_names_the_broken_stage() -> None:
    voice = dict(VOICE, tts={"provider": "cartesia"})
    problems = check(plan(spec_with(voice, allowed=["hi-IN"])), Registry.discover())
    assert len(problems) == 1
    assert problems[0].startswith("tts[0] cartesia: no tts provider 'cartesia' is installed")


def test_turn_delays_must_be_ordered() -> None:
    with pytest.raises(ValueError, match="max_endpointing_delay_s must be >= min"):
        TurnConfig(min_endpointing_delay_s=2.0, max_endpointing_delay_s=1.0)
