# Latency benchmark

How long a caller waits between finishing a sentence and hearing the agent start to answer, and
where that time goes. The target from [architecture §6](../architecture.md#6-latency-budget) is
**p50 under 800 ms and p95 under 1300 ms**, end of caller speech to first agent audio.

The harness is `python -m ringbridge_sim bench` (package `ringbridge-sim`). It publishes an
AgentSpec, points a benchmark number at it, and calls it with a scripted caller that speaks
real audio and listens for the reply, then joins what the caller heard with the per-stage
metrics the worker stored for the same call.

## What is measured

Each *exchange* is one caller line and the agent's reply to it. The greeting is not counted.

| Row | Measured by | From → to |
|---|---|---|
| Voice-to-voice, heard by the caller | caller | last sample of its speech → first agent audio it receives |
| Voice-to-voice, measured by the worker | worker (LiveKit `e2e_latency`) | end of speech as the worker's VAD saw it → first agent audio sent |
| End of turn | worker | end of speech → turn committed: the silence wait, endpointing and the final transcript |
| STT final transcript | worker | end of speech → final transcript (inside the end of turn) |
| LLM time to first token | worker | turn committed → first token |
| TTS time to first audio | worker | first text sent → first audio |
| Overhead | derived | heard − end of turn − LLM − TTS |
| ↳ orchestration inside the worker | derived | worker voice-to-voice − end of turn − LLM − TTS |
| ↳ audio transport | derived | heard − worker voice-to-voice |

*Orchestration* is the time Ringbridge's and LiveKit Agents' code spends between the stages.
*Audio transport* is everything between the caller's ear and mouth and the worker's: WebRTC or
SIP both ways, jitter buffers, audio output buffering, and the gap between the caller's last
sample and the moment the worker's VAD decides speech ended. The caller trims the silence its
voice engine adds, so "end of speech" means the last voiced 10 ms frame.

## Budgets checked in CI

The *Dev stack* CI job runs three calls against [examples/bench/fake-agent.yaml](../../examples/bench/fake-agent.yaml)
(fake STT, LLM and TTS that answer instantly) and fails if a budget is missed:

| Stage | p50 | p95 | Why |
|---|--:|--:|---|
| `orchestration_ms` | 100 ms | 200 ms | Ringbridge's own cost between stages. Measured at ~25 ms; the budget catches a blocking call or an extra round trip added to the turn path. |
| `heard_ms` | 1200 ms | 1500 ms | What a caller hears with instant models and default turn-taking. Measured at ~850 ms on a laptop under Docker Desktop; the headroom absorbs slower CI machines. |

With the models taking ~0 ms, these are the platform's floor: no provider can make a reply
arrive sooner.

## Baseline results

Hardware for every row: AMD Ryzen 5 7520U laptop (4 cores, 8 threads, no GPU), Windows 11,
Docker Desktop with a WSL2 VM of 8 logical CPUs and 7 GB RAM. The caller joins over WebRTC
(`--mode web`) from a container on LiveKit's network. Six caller lines per call.

### Fake providers, default turn-taking

30 exchanges over 5 calls, all replies heard. Turn-taking defaults: `min_silence_s` 0.55,
`min_endpointing_delay_s` 0.5.

| Stage | p50 (ms) | p95 (ms) | max (ms) | n |
|---|--:|--:|--:|--:|
| Voice-to-voice, heard by the caller | 842 | 886 | 894 | 30 |
| Voice-to-voice, measured by the worker | 622 | 639 | 661 | 30 |
| End of turn (silence wait, endpointing, final transcript) | 582 | 584 | 585 | 30 |
| STT final transcript | 579 | 581 | 581 | 30 |
| LLM time to first token | 3 | 4 | 4 | 30 |
| TTS time to first audio | 13 | 21 | 30 | 30 |
| Overhead: everything but models and the turn wait | 248 | 280 | 294 | 30 |
|   of which orchestration inside the worker | 23 | 37 | 46 | 30 |
|   of which audio transport, caller to worker and back | 227 | 254 | 265 | 30 |

### Fake providers, tight turn-taking

The same, with `--turn min_silence_s=0.3 --turn min_endpointing_delay_s=0.2`.

| Stage | p50 (ms) | p95 (ms) | max (ms) | n |
|---|--:|--:|--:|--:|
| Voice-to-voice, heard by the caller | 582 | 608 | 615 | 30 |
| Voice-to-voice, measured by the worker | 364 | 371 | 375 | 30 |
| End of turn (silence wait, endpointing, final transcript) | 326 | 327 | 328 | 30 |
| STT final transcript | 323 | 324 | 325 | 30 |
| LLM time to first token | 2 | 4 | 4 | 30 |
| TTS time to first audio | 13 | 22 | 22 | 30 |
| Overhead: everything but models and the turn wait | 241 | 266 | 273 | 30 |
|   of which orchestration inside the worker | 23 | 28 | 28 | 30 |
|   of which audio transport, caller to worker and back | 221 | 245 | 251 | 30 |

### Free local models on CPU, the dental-clinic agent

[examples/dental-clinic/agent.yaml](../../examples/dental-clinic/agent.yaml) as shipped: Ollama
`qwen2.5:3b`, `faster-whisper-base` and Piper `en_US-amy-low` through Speaches, default
turn-taking, the full conversation graph and its tools. The caller speaks with Piper
(`--caller-voice speech-api`). 17 exchanges over 3 calls, every reply heard (one caller line
was merged into the next turn, so 17, not 18).

| Stage | p50 (ms) | p95 (ms) | max (ms) | n |
|---|--:|--:|--:|--:|
| Voice-to-voice, heard by the caller | 5866 | 16018 | 29203 | 17 |
| Voice-to-voice, measured by the worker | 6962 | 15733 | 28906 | 17 |
| End of turn (silence wait, endpointing, final transcript) | 2409 | 3748 | 4458 | 17 |
| STT final transcript | 2407 | 3746 | 4457 | 17 |
| LLM time to first token | 1421 | 7688 | 25296 | 17 |
| TTS time to first audio | 502 | 949 | 1461 | 17 |
| Overhead: everything but models and the turn wait | 1849 | 5806 | 6377 | 17 |
|   of which orchestration inside the worker | 1951 | 5512 | 6094 | 17 |
|   of which audio transport, caller to worker and back | 286 | 325 | 338 | 17 |

Reading it:

- Whisper on CPU needs ~2.4 s for a final transcript, so the end of turn is set by STT here,
  not by the silence wait.
- The LLM's first token is ~1.4 s once the model is warm; the 25 s maximum is the first reply of
  the first call, when Ollama evaluates the long graph prompt from cold.
- "Orchestration" is large here for two reasons the fake agent never hits. The TTS starts only
  when the LLM has produced a whole sentence, and on CPU that takes about a second after the first
  token. And a reply that calls a tool needs two LLM rounds (the tool call, then the answer),
  while the LLM metric covers one: most exchanges with a tool call show 5–6 s here. Splitting
  both out into their own rows is a follow-up.
- Audio transport was 250–340 ms on 14 of the 17 exchanges. The other three are all in the
  second call, where the agent's slow replies overlapped the caller's next line and the caller
  paired its line with the wrong reply. That is why the caller's p50 is below the worker's. With
  the fake providers it did not happen once in 60 exchanges; with slow ones, raise `--reply-timeout` and
  `--end-silence` or read the worker's row.

This answers "does it work for free": yes, every turn was answered, but 6 s p50 is far from
natural. Use a GPU or hosted providers for real calls.

## What the numbers say

1. **Ringbridge's own cost is small and steady:** about 25 ms p50 between the stages, whatever
   the turn settings.
2. **The turn wait is the biggest fixed cost, and it is a setting.** The end of turn tracks
   `max(min_silence_s, min_endpointing_delay_s)` plus ~30 ms. At the defaults that is ~580 ms,
   about twice the 200–300 ms the architecture budgets for it. The defaults are cautious on
   purpose: phone callers pause mid-sentence, and an agent that jumps in is worse than one
   that is a little slow. Agents that want snappier turns can set `voice.turn`. Lowering the
   defaults, or adding a turn-detector model (which can end a turn early when the sentence is
   clearly complete), is a follow-up to decide with real calls.
3. **Audio transport is ~220–250 ms, and not because of Docker Desktop.** CI's native Linux
   runner (AMD EPYC, 4 vCPUs) measured 227 ms p50 too, with orchestration at 7 ms and the caller
   hearing replies after 818 ms. With caller and LiveKit on the same machine, network time is
   near zero, so this is buffering: WebRTC jitter buffers on both legs, the agent's audio output
   queue, and the gap between the caller's last sample and the moment the worker's VAD marks
   the end of speech. The architecture budgets 50–100 ms for network and telephony, so this
   is the next thing to dig into: break it down per leg and see which buffers can shrink.
4. **On CPU-only local models the models dominate everything else.** See the local results:
   they work, but a GPU or hosted providers are needed for natural conversation.

## Run it yourself

Needs the dev stack, the control plane and an agent worker ([dev-stack.md](../dev-stack.md),
[agent-worker.md](../agent-worker.md)). On Windows and macOS, run the caller with
`scripts/bench.sh`, which puts it on LiveKit's container network (the dev LiveKit advertises
127.0.0.1 for media). On Linux it can run directly.

```sh
# The platform's floor, on fake providers (what CI runs)
bash scripts/bench.sh examples/bench/fake-agent.yaml --runs 5 --out bench/fake.json

# Free local models (`uv run poe up-local` first; the caller speaks with Piper)
bash scripts/bench.sh examples/dental-clinic/agent.yaml --runs 3 --caller-voice speech-api \
    --reply-timeout 180 --end-silence 1.6 --out bench/local.json

# Any providers: write a spec with them, and give the agent worker their keys
bash scripts/bench.sh my-agent.yaml --runs 10 --label "Deepgram + Groq + Cartesia" --out bench/mine.json

# Compare turn-taking settings on the same agent
bash scripts/bench.sh my-agent.yaml --turn min_silence_s=0.3 --turn min_endpointing_delay_s=0.2

# Print saved results as Markdown
uv run python -m ringbridge_sim report bench/*.json
```

Options worth knowing:

- `--budget STAGE:P50:P95` (repeatable) exits with status 1 if a percentile is over, for CI.
- `--mode sip` dials through LiveKit SIP over an outbound trunk back to the local SIP bridge,
  so the call takes the real inbound path (trunk, dispatch rule, routing).
- `--caller-voice espeak` (default) needs `espeak-ng`; `speech-api` uses any OpenAI-compatible
  `/v1/audio/speech` server (`--speech-url`, key in `RINGBRIDGE_BENCH_SPEECH_API_KEY`).
- `--end-silence` is how long the agent must be quiet before the caller decides the reply is
  over; raise it for TTS engines that pause between sentences.
- The benchmark publishes the spec as a new version of its agent and points
  `+15550100555` (trunk `ringbridge-bench`) at it. Use a dev control plane, not production.

The JSON results hold every exchange, the providers and turn settings measured, and the
hardware, so runs on different machines can be compared.
