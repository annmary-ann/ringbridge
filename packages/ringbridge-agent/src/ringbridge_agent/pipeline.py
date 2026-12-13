"""From an AgentSpec to a running voice pipeline.

`plan()` is pure: it decides which providers a call uses (locale overrides, fallbacks) and how
turns are taken. `build_session()` turns a plan into a LiveKit Agents `AgentSession`.
Keeping them apart means the decisions are tested without loading any audio libraries.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from ringbridge_agent.providers.base import BuildContext, Kind, ProviderError
from ringbridge_agent.providers.registry import Registry
from ringbridge_core.spec import AgentSpec
from ringbridge_core.spec.models import LLMRef, ProviderRef, TurnConfig

log = logging.getLogger("ringbridge.agent.pipeline")


@dataclass(frozen=True)
class Plan:
    """Providers in the order they are tried, and turn-taking settings, for one call."""

    locale: str
    stt: tuple[ProviderRef, ...]
    llm: tuple[LLMRef, ...]
    tts: tuple[ProviderRef, ...]
    turn: TurnConfig

    @property
    def language(self) -> str:
        """`en-IN` -> `en`: what STT engines take."""
        return self.locale.split("-")[0]

    def refs(self, kind: Kind) -> tuple[ProviderRef, ...]:
        chain: tuple[ProviderRef, ...] = getattr(self, kind)
        return chain


def plan(spec: AgentSpec, locale: str | None = None) -> Plan:
    """The providers for a call in `locale` (default: the agent's default language).

    A locale override replaces the main provider for that stage; fallbacks stay as declared.
    """
    body = spec.spec
    voice = body.voice
    locale = locale or body.language.default
    allowed = {body.language.default, *body.language.allowed}
    if locale not in allowed:
        raise ProviderError(f"locale {locale} is not in this agent's languages: {sorted(allowed)}")
    override = voice.overrides.get(locale)

    def chain(kind: Kind) -> tuple[Any, ...]:
        main = getattr(override, kind, None) if override else None
        return (main or getattr(voice, kind), *getattr(voice.fallbacks, kind))

    return Plan(
        locale=locale, stt=chain("stt"), llm=chain("llm"), tts=chain("tts"), turn=voice.turn
    )


def check(p: Plan, registry: Registry) -> list[str]:
    """Problems that would stop this plan from being built, before a call is answered."""
    return [
        f"{kind}[{i}] {ref.provider}: {msg}"
        for kind in ("stt", "llm", "tts")
        for i, ref in enumerate(p.refs(kind))
        for msg in registry.problems(kind, ref)
    ]


def limits(p: Plan, registry: Registry, kind: Kind) -> tuple[float, int]:
    """The main provider's (timeout, retries) for a stage."""
    ref = p.refs(kind)[0]
    return registry.get(kind, ref.provider).limits(ref)


def build_components(
    p: Plan,
    registry: Registry,
    env: dict[str, str],
    kinds: tuple[Kind, ...] = ("stt", "llm", "tts"),
) -> dict[Kind, Any]:
    """One LiveKit component per stage; a FallbackAdapter when there are fallbacks. Text
    simulations build only the `llm` stage."""
    from livekit.agents import llm, stt, tts

    ctx = BuildContext(env=env, language=p.language)
    # Each fallback adapter gives an attempt as long as the main provider's timeout (its own
    # default is 5-10 s, which a CPU model can't meet).
    adapters: dict[Kind, Any] = {
        "stt": lambda items: stt.FallbackAdapter(
            items, attempt_timeout=limits(p, registry, "stt")[0]
        ),
        "llm": lambda items: llm.FallbackAdapter(
            items, attempt_timeout=limits(p, registry, "llm")[0]
        ),
        "tts": lambda items: tts.FallbackAdapter(items),
    }
    out: dict[Kind, Any] = {}
    for kind in kinds:
        built = [registry.get(kind, r.provider).create(r, ctx) for r in p.refs(kind)]
        out[kind] = built[0] if len(built) == 1 else adapters[kind](built)
    return out


def build_session(p: Plan, registry: Registry, env: dict[str, str]) -> Any:
    """An AgentSession with this plan's providers, VAD and turn-taking."""
    from livekit.agents import AgentSession, APIConnectOptions
    from livekit.agents.voice.agent_session import SessionConnectOptions
    from livekit.plugins import silero

    def opts(kind: Kind) -> APIConnectOptions:
        timeout, retries = limits(p, registry, kind)
        return APIConnectOptions(
            max_retry=retries, retry_interval=1.0, timeout=timeout, liveness_timeout=timeout
        )

    parts = build_components(p, registry, env)
    t = p.turn
    return AgentSession(
        conn_options=SessionConnectOptions(
            stt_conn_options=opts("stt"), llm_conn_options=opts("llm"), tts_conn_options=opts("tts")
        ),
        vad=silero.VAD.load(min_silence_duration=t.min_silence_s),
        stt=parts["stt"],
        llm=parts["llm"],
        tts=parts["tts"],
        turn_handling={
            "turn_detection": "vad",
            "endpointing": {
                "min_delay": t.min_endpointing_delay_s,
                "max_delay": t.max_endpointing_delay_s,
            },
            "interruption": {
                "enabled": t.allow_interruptions,
                "min_duration": t.min_interruption_s,
                "min_words": t.min_interruption_words,
            },
        },
    )


async def warm_up(p: Plan, registry: Registry, env: dict[str, str]) -> None:
    """Load every main provider's model now, in parallel, so the first reply isn't a cold start.

    Fallbacks are not warmed: they are for when the main provider is down.
    """
    ctx = BuildContext(env=env, language=p.language)
    tasks = [
        registry.get(kind, p.refs(kind)[0].provider).warm_up(p.refs(kind)[0], ctx)
        for kind in ("stt", "llm", "tts")
    ]
    for kind, result in zip(
        ("stt", "llm", "tts"), await asyncio.gather(*tasks, return_exceptions=True), strict=True
    ):
        if isinstance(result, BaseException):
            log.warning("warm-up failed", extra={"stage": kind, "error": repr(result)})
