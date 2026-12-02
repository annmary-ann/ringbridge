"""What a speech or LLM provider is to Ringbridge (ADR-0016).

A provider is a factory registered under the `ringbridge.providers` entry point. Given the
`provider:` block of an AgentSpec, it builds a LiveKit Agents component (an STT, LLM or TTS).
Factories import LiveKit only inside `create`, so listing and validating providers works
without loading any audio libraries.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from jsonschema import Draft202012Validator

from ringbridge_core.spec.models import LLMRef, ProviderRef

Kind = Literal["stt", "llm", "tts"]
KINDS: tuple[Kind, ...] = ("stt", "llm", "tts")
ID_PATTERN = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
ENV_NAME = r"^[A-Z][A-Z0-9_]{0,63}$"


class ProviderError(Exception):
    """A provider is missing, misconfigured or cannot be built."""


@dataclass(frozen=True)
class BuildContext:
    """What a factory may use besides the spec: secrets come only from here, never the spec."""

    env: Mapping[str, str] = field(default_factory=dict)
    language: str = "en"  # the call's language, e.g. "en" from the locale "en-IN"

    def secret(self, name: str) -> str:
        value = self.env.get(name, "")
        if not value:
            raise ProviderError(f"environment variable {name} is not set")
        return value


class ProviderFactory(ABC):
    """Subclass this to add a provider. Register an instance under `ringbridge.providers`."""

    kind: Kind
    id: str
    description: str = ""
    requires_model: bool = False

    def options_schema(self) -> dict[str, Any]:
        """JSON Schema for the spec's `options` block. Unknown options are rejected."""
        return {"type": "object", "properties": {}, "additionalProperties": False}

    def problems(self, ref: ProviderRef) -> list[str]:
        """Everything wrong with this provider block, as readable messages."""
        out = []
        if self.requires_model and not ref.model:
            out.append(f"{self.kind} provider '{self.id}' needs a model")
        validator = Draft202012Validator(self.options_schema())
        for err in sorted(validator.iter_errors(ref.options), key=lambda e: list(e.path)):
            where = ".".join(str(p) for p in err.path)
            out.append(f"options{'.' + where if where else ''}: {err.message}")
        return out

    @abstractmethod
    def create(self, ref: ProviderRef, ctx: BuildContext) -> Any:
        """Return a LiveKit Agents STT, LLM or TTS for this spec block."""

    def limits(self, ref: ProviderRef) -> tuple[float, int]:  # noqa: ARG002 - for overrides
        """(timeout in seconds, retries) for one request. LiveKit applies these around every
        request and they override any timeout inside the provider's own client. The default is
        LiveKit's own: 10 s and 3 retries."""
        return 10.0, 3

    async def warm_up(self, ref: ProviderRef, ctx: BuildContext) -> None:  # noqa: B027
        """Load models before the first call needs them. Optional; the default does nothing."""

    @staticmethod
    def temperature(ref: ProviderRef) -> float | None:
        return ref.temperature if isinstance(ref, LLMRef) else None
