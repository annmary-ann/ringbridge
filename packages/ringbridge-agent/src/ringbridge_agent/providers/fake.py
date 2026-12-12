"""`fake` providers: scripted, instant and free, for tests and CI (ADR-0016).

    voice:
      stt: { provider: fake, options: { text: "I'd like an appointment" } }
      llm: { provider: fake, options: { reply: "Sure, which day?" } }
      tts: { provider: fake }

`tone_hz: 440` makes the fake TTS audible (a tone), for the latency benchmark.
`fail: true` makes one raise like an unreachable provider, to exercise fallbacks.
"""

from __future__ import annotations

from typing import Any

from ringbridge_agent.providers.base import BuildContext, Kind, ProviderFactory
from ringbridge_core.spec.models import ProviderRef

_OPTIONS: dict[Kind, dict[str, Any]] = {
    "stt": {"text": {"type": "string", "description": "What it hears, every time"}},
    "llm": {
        "reply": {"type": "string", "description": "What it says, every time"},
        "delay_s": {"type": "number", "minimum": 0, "maximum": 60},
    },
    "tts": {
        "tone_hz": {
            "type": "number",
            "minimum": 0,
            "maximum": 4000,
            "description": "Play a tone instead of silence, so a listener can hear it",
        }
    },
}


class Fake(ProviderFactory):
    id = "fake"

    def __init__(self, kind: Kind) -> None:
        self.kind = kind
        self.description = f"Scripted {kind.upper()} for tests; no model, no network"

    def options_schema(self) -> dict[str, Any]:
        props = _OPTIONS[self.kind] | {"fail": {"type": "boolean"}}
        return {"type": "object", "properties": props, "additionalProperties": False}

    def create(self, ref: ProviderRef, ctx: BuildContext) -> Any:
        from ringbridge_agent.providers import _fake_impl as impl

        o = ref.options
        fail = bool(o.get("fail", False))
        if self.kind == "stt":
            return impl.FakeSTT(text=str(o.get("text", "hello")), fail=fail, language=ctx.language)
        if self.kind == "llm":
            return impl.FakeLLM(
                reply=str(o.get("reply", "OK.")), fail=fail, delay_s=float(o.get("delay_s", 0))
            )
        return impl.FakeTTS(fail=fail, tone_hz=float(o.get("tone_hz", 0)))


STT = Fake("stt")
LLM = Fake("llm")
TTS = Fake("tts")
