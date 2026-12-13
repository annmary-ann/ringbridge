"""`openai-compatible`: any server that speaks the OpenAI API, plus local presets of it.

One adapter covers OpenAI, Groq, Together, OpenRouter, vLLM, LM Studio, llama.cpp server and
Ollama for the LLM, and Speaches (or OpenAI) for speech. The `ollama` and `speaches` presets
are the free local defaults from `poe up-local`, with settings a laptop CPU needs:

- a long timeout and no retries, because a retry only restarts the same slow request;
- a warm-up that loads the model before the first call. A cold model takes longer to load than
  a request timeout, and the client would give up and cancel the load (telephony spike, #5).
"""

from __future__ import annotations

from typing import Any, ClassVar

import httpx

from ringbridge_agent.providers.base import ENV_NAME, BuildContext, Kind, ProviderFactory
from ringbridge_core.spec.models import ProviderRef

_COMMON: dict[str, Any] = {
    "base_url": {
        "type": "string",
        "pattern": "^https?://",
        "description": "API root, e.g. http://localhost:11436/v1",
    },
    "api_key_env": {
        "type": "string",
        "pattern": ENV_NAME,
        "description": "Env var holding the API key",
    },
    "timeout_s": {"type": "number", "exclusiveMinimum": 0, "maximum": 600},
    "max_retries": {"type": "integer", "minimum": 0, "maximum": 5},
}
_EXTRA: dict[Kind, dict[str, Any]] = {
    "llm": {"max_completion_tokens": {"type": "integer", "minimum": 1, "maximum": 4096}},
    "stt": {"prompt": {"type": "string", "maxLength": 500, "description": "Words to expect"}},
    "tts": {
        "response_format": {"enum": ["mp3", "wav", "pcm", "opus", "aac", "flac"]},
        "speed": {"type": "number", "minimum": 0.25, "maximum": 4.0},
    },
}


class OpenAICompatible(ProviderFactory):
    """Generic: the spec says where the server is (`options.base_url`)."""

    id = "openai-compatible"
    requires_model = True
    default_base_url: str | None = None  # None: the OpenAI SDK's default, api.openai.com
    default_timeout_s = 30.0
    default_retries = 2
    default_key_env: str | None = None

    def __init__(self, kind: Kind) -> None:
        self.kind = kind
        self.description = f"Any OpenAI-compatible {kind.upper()} API (set options.base_url)"

    def options_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": _COMMON | _EXTRA[self.kind],
            "additionalProperties": False,
        }

    # ---------------------------------------------------------------- resolution

    def base_url(self, ref: ProviderRef, ctx: BuildContext) -> str | None:  # noqa: ARG002
        url = ref.options.get("base_url", self.default_base_url)
        return str(url).rstrip("/") if url else None

    def api_key(self, ref: ProviderRef, ctx: BuildContext) -> str:
        name = ref.options.get("api_key_env", self.default_key_env)
        # Local servers ignore the key, but the SDK insists on one.
        return ctx.secret(str(name)) if name else "not-needed"

    def model(self, ref: ProviderRef) -> str:
        return ref.model or ""

    def limits(self, ref: ProviderRef) -> tuple[float, int]:
        return (
            float(ref.options.get("timeout_s", self.default_timeout_s)),
            int(ref.options.get("max_retries", self.default_retries)),
        )

    def client(self, ref: ProviderRef, ctx: BuildContext) -> Any:
        from openai import AsyncOpenAI

        timeout, _ = self.limits(ref)
        # Retries are LiveKit's job (see limits); retrying here too would multiply them.
        return AsyncOpenAI(
            base_url=self.base_url(ref, ctx),
            api_key=self.api_key(ref, ctx),
            timeout=timeout,
            max_retries=0,
        )

    # ---------------------------------------------------------------- build

    def create(self, ref: ProviderRef, ctx: BuildContext) -> Any:
        from livekit.agents import NOT_GIVEN
        from livekit.plugins import openai

        client = self.client(ref, ctx)
        if self.kind == "llm":
            kwargs: dict[str, Any] = {}
            if "max_completion_tokens" in ref.options:
                kwargs["max_completion_tokens"] = int(ref.options["max_completion_tokens"])
            return openai.LLM(
                model=self.model(ref),
                temperature=NOT_GIVEN if (t := self.temperature(ref)) is None else t,
                client=client,
                **kwargs,
            )
        if self.kind == "stt":
            stt_kwargs: dict[str, Any] = {}
            if "prompt" in ref.options:
                stt_kwargs["prompt"] = str(ref.options["prompt"])
            return openai.STT(
                model=self.model(ref), language=ctx.language, client=client, **stt_kwargs
            )
        tts_kwargs: dict[str, Any] = {}
        if "response_format" in ref.options:
            tts_kwargs["response_format"] = str(ref.options["response_format"])
        if "speed" in ref.options:
            tts_kwargs["speed"] = float(ref.options["speed"])
        return openai.TTS(model=self.model(ref), voice=self.voice(ref), client=client, **tts_kwargs)

    def voice(self, ref: ProviderRef) -> str:
        return ref.voice or "alloy"


class Ollama(OpenAICompatible):
    """Local LLM on Ollama: `poe up-local`, or your own Ollama via RINGBRIDGE_OLLAMA_URL."""

    id = "ollama"
    requires_model = False
    default_model = "qwen3:4b-instruct"
    default_timeout_s = 90.0
    default_retries = 0

    def __init__(self) -> None:
        super().__init__("llm")
        self.description = "Free local LLM on Ollama (default qwen3:4b-instruct)"

    def base_url(self, ref: ProviderRef, ctx: BuildContext) -> str:
        root = ref.options.get("base_url") or _local_url(ctx, "RINGBRIDGE_OLLAMA_URL", 11436)
        root = str(root).rstrip("/")
        return root if root.endswith("/v1") else root + "/v1"

    def model(self, ref: ProviderRef) -> str:
        return ref.model or self.default_model

    async def warm_up(self, ref: ProviderRef, ctx: BuildContext) -> None:
        """Ask Ollama to load the model and keep it loaded, waiting as long as loading takes."""
        root = self.base_url(ref, ctx).removesuffix("/v1")
        async with _http(timeout=300) as http:
            r = await http.post(
                f"{root}/api/generate",
                json={"model": self.model(ref), "prompt": "", "keep_alive": "30m"},
            )
            r.raise_for_status()


class Speaches(OpenAICompatible):
    """Local speech on Speaches: faster-whisper STT, Piper or Kokoro TTS."""

    id = "speaches"
    requires_model = False
    default_timeout_s = 60.0
    default_retries = 0
    defaults: ClassVar[dict[str, str]] = {
        "stt": "Systran/faster-whisper-base",
        "tts": "speaches-ai/piper-en_US-amy-low",
    }

    def __init__(self, kind: Kind) -> None:
        super().__init__(kind)
        self.description = f"Free local {kind.upper()} on Speaches (default {self.defaults[kind]})"

    def base_url(self, ref: ProviderRef, ctx: BuildContext) -> str:
        root = ref.options.get("base_url") or _local_url(ctx, "RINGBRIDGE_SPEECH_URL", 8089)
        root = str(root).rstrip("/")
        return root if root.endswith("/v1") else root + "/v1"

    def model(self, ref: ProviderRef) -> str:
        return ref.model or self.defaults[self.kind]

    def voice(self, ref: ProviderRef) -> str:
        return ref.voice or "amy"

    async def warm_up(self, ref: ProviderRef, ctx: BuildContext) -> None:
        """Download the model if missing (once, can take minutes), then load it into memory."""
        root = self.base_url(ref, ctx).removesuffix("/v1")
        model = self.model(ref)
        async with _http(timeout=600) as http:
            (await http.post(f"{root}/v1/models/{model}")).raise_for_status()
            r = await http.post(f"{root}/api/ps/{model}")
            if r.status_code != 409:  # 409: already loaded
                r.raise_for_status()


# Tests replace this with httpx.MockTransport; None means real network.
_TRANSPORT: httpx.AsyncBaseTransport | None = None


def _http(timeout: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout, transport=_TRANSPORT)


def _local_url(ctx: BuildContext, env_name: str, port: int) -> str:
    return ctx.env.get(env_name) or f"http://localhost:{port}"


# Entry points (see pyproject.toml).
LLM = OpenAICompatible("llm")
STT = OpenAICompatible("stt")
TTS = OpenAICompatible("tts")
OLLAMA = Ollama()
SPEACHES_STT = Speaches("stt")
SPEACHES_TTS = Speaches("tts")
