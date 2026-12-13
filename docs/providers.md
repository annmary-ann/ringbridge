# Speech and LLM providers

An agent needs three models: speech-to-text (STT), an LLM, and text-to-speech (TTS). Ringbridge
lets you choose each one in the agent's YAML ([ADR-0016](adr/0016-pluggable-providers-zero-cost-dev.md)):
free models on your own machine, any OpenAI-compatible API, or a hosted provider you already
pay for. Nothing in Ringbridge needs a paid account.

## Free, on your machine

The `local` Compose profile runs [Ollama](https://ollama.com) for the LLM and
[Speaches](https://github.com/speaches-ai/speaches) for STT (faster-whisper) and TTS (Piper,
Kokoro). Both run on a laptop CPU; no GPU or key is needed.

```sh
uv run poe up-local      # core stack + ollama (port 11436) + speech (port 8089)
uv run poe models        # download the default models, once (about 2 GB)
uv run poe smoke-local   # TTS -> STT round trip and an LLM reply
```

Already run Ollama yourself? Skip the container's copy of the model: set
`RINGBRIDGE_OLLAMA_URL=http://localhost:11434` in `.env` and pull the model there.

### Defaults, and what they cost in time

| Part | Default | Size | Warm time on an 8-core laptop CPU |
|---|---|---|---|
| LLM | `qwen3:4b-instruct` | 2.5 GB | about twice `qwen2.5:3b`'s ~10–15 s for a short reply |
| STT | `Systran/faster-whisper-base` | 145 MB | ~4 s per utterance |
| TTS | `speaches-ai/piper-en_US-amy-low` | 60 MB | ~1.5 s per sentence |

Measured on 26 Nov 2026 with other containers running, so treat the numbers as rough. The first
request after starting is slower while each model loads.

The default LLM was `qwen2.5:3b` until 13 Dec 2026. In text-mode runs of the dental example it
rarely moved between graph steps and told callers they were booked without calling the booking
tool; `qwen3:4b-instruct` followed the steps and called the tools with the right arguments (#95).
On the same CPU, a short warm reply took about 3 s against 1.5 s for `qwen2.5:3b` (native
Ollama, no tools in the prompt), so expect replies roughly twice as slow.

These defaults are chosen to work, not to feel like a real call: a full turn takes several
seconds on a CPU. That is fine for building and testing flows, tools and transcripts. For
natural latency, use a GPU (Ollama and the `-cuda` Speaches images use it automatically) or a
hosted provider. Latency reports separate Ringbridge's own overhead from model time (#15).

### Other free models

Change them with environment variables before `poe models` and `poe smoke-local`, and in your
agent's `voice` section:

| Variable | Try | Why |
|---|---|---|
| `RINGBRIDGE_LOCAL_LLM` | `qwen2.5:7b`, `llama3.1:8b` | Better answers and tool use; slower and more memory |
| | `qwen2.5:3b` | About twice as fast; often skips graph steps and claims bookings it didn't make |
| `RINGBRIDGE_LOCAL_STT` | `Systran/faster-whisper-small` | More accurate, ~2–3x slower |
| | `Systran/faster-whisper-base.en` | English only, a little faster |
| | `smcproject/vegam-whisper-medium-ml` | Malayalam |
| `RINGBRIDGE_LOCAL_TTS` | `speaches-ai/Kokoro-82M-v1.0-ONNX-int8` (voice `af_heart`) | More natural voice, ~5x slower on CPU |
| | other `speaches-ai/piper-*` voices | Other accents and languages |

`curl localhost:8089/v1/registry?task=text-to-speech` (or `automatic-speech-recognition`) lists
everything Speaches can download.

## Built-in providers

`uv run python -c "from ringbridge_agent.providers import Registry; [print(f.kind, f.id) for f in Registry.discover()]"`
lists what is installed. The built-ins:

| `provider:` | Stages | What it is |
|---|---|---|
| `ollama` | llm | Local LLM. Default model `qwen3:4b-instruct`, server `RINGBRIDGE_OLLAMA_URL` or `http://localhost:11436` |
| `speaches` | stt, tts | Local speech. Defaults `Systran/faster-whisper-base` and `speaches-ai/piper-en_US-amy-low` (voice `amy`), server `RINGBRIDGE_SPEECH_URL` or `http://localhost:8089` |
| `openai-compatible` | stt, llm, tts | Any OpenAI-style API; needs `model`, and usually `options.base_url` |
| `fake` | stt, llm, tts | Scripted and instant, for tests: `options: { text, reply, fail }` |

The local presets are tuned for a CPU: a 90 s (LLM) or 60 s (speech) timeout and no retries,
because a retry only restarts the same slow request. Before a call is answered, the worker
**warms up** the main providers. Ollama loads the model and keeps it loaded for 30 minutes;
Speaches downloads the model if needed, then loads it. A cold model takes longer to load than a
request timeout, so without warm-up the first reply never arrives (telephony spike, #5).

## Any OpenAI-compatible API

The `openai-compatible` provider talks to anything that speaks the OpenAI API. Ollama, vLLM,
LM Studio, llama.cpp server, Groq, Together, OpenRouter, Gemini's OpenAI endpoint and OpenAI itself
all work, and so does Speaches for audio. Moving the example agent from local models to Groq is
a YAML change:

```yaml
voice:
  llm:
    provider: openai-compatible
    model: llama-3.3-70b-versatile
    options:
      base_url: "https://api.groq.com/openai/v1"
      api_key_env: RINGBRIDGE_PROVIDER_GROQ_API_KEY   # the key itself stays in the environment
```

| Option | Stages | |
|---|---|---|
| `base_url` | all | API root. Omit for api.openai.com |
| `api_key_env` | all | Name of the env var with the key. Omit for servers that need none |
| `timeout_s`, `max_retries` | all | Defaults 30 s and 2 (local presets: see above) |
| `max_completion_tokens` | llm | Cap reply length |
| `prompt` | stt | Words to expect, e.g. the business's name and services |
| `response_format`, `speed` | tts | Audio format; speaking speed 0.25–4 |

Unknown options are errors, so a typo is caught when the agent is validated, not on a call.

## Fallbacks and turn-taking

```yaml
voice:
  llm: { provider: ollama }
  fallbacks:
    llm: [{ provider: openai-compatible, model: llama-3.3-70b-versatile, options: {...} }]
  turn:
    min_silence_s: 0.55            # silence that ends the caller's speech
    min_endpointing_delay_s: 0.5   # wait at least this long before replying
    max_endpointing_delay_s: 3.0
    allow_interruptions: true      # the caller can talk over the agent
    min_interruption_s: 0.5
```

When the main provider of a stage fails or times out, the next one in `fallbacks` takes over for
that request. Up to three fallbacks per stage. Every `turn` setting has the default shown.

## Hosted providers (your own account)

Hosted providers (Deepgram, Cartesia, ElevenLabs, Anthropic, Sarvam, ...) are optional packages,
installed only by people who use them. Until one exists for a provider, use its OpenAI-compatible
endpoint if it has one.

- Keys live in the environment, named by `options.api_key_env` (convention:
  `RINGBRIDGE_PROVIDER_<NAME>_API_KEY`), never in agent files. See `.env.example`.
- Each provider's own pricing page is the source of truth for cost. Set spending limits in its
  dashboard before using it in production.
- CI never uses hosted providers or secrets: tests run on the `fake` providers.

## Write your own provider

A provider is a Python package with a factory class registered under the `ringbridge.providers`
entry point:

```python
from typing import Any

from ringbridge_agent.providers import BuildContext, ProviderFactory
from ringbridge_core.spec.models import ProviderRef


class AcmeTTS(ProviderFactory):
    kind = "tts"
    id = "acme"  # what `provider:` says in an AgentSpec
    description = "Acme Voices TTS"

    def options_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"api_key_env": {"type": "string"}, "speed": {"type": "number"}},
            "additionalProperties": False,
        }

    def create(self, ref: ProviderRef, ctx: BuildContext) -> Any:
        from acme_livekit_plugin import TTS  # import LiveKit code here, not at module level

        key = ctx.secret(str(ref.options.get("api_key_env", "RINGBRIDGE_PROVIDER_ACME_API_KEY")))
        return TTS(api_key=key, voice=ref.voice, speed=ref.options.get("speed", 1.0))


ACME_TTS = AcmeTTS()
```

```toml
# pyproject.toml
[project.entry-points."ringbridge.providers"]
acme-tts = "ringbridge_provider_acme:ACME_TTS"
```

`create` returns a LiveKit Agents `STT`, `LLM` or `TTS`, so any provider with a LiveKit plugin
needs only this thin factory. Override `warm_up` if the model should be loaded before calls.
Then pass the contract in your tests; it needs no network:

```python
from ringbridge_agent.testing import check_provider_contract


def test_contract() -> None:
    check_provider_contract(ACME_TTS, env={"RINGBRIDGE_PROVIDER_ACME_API_KEY": "test"})
```
