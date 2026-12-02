# Agent worker

`ringbridge-agent` answers calls. LiveKit dispatches it into each call's room (web or SIP). It
asks the control plane which agent version answers, and runs that agent's voice pipeline on
the providers the spec names ([providers](providers.md)). Workers hold no state: run as many
as you like.

## Run it

The `local` Compose profile builds and starts the worker next to the free local models. The
control plane runs on your machine:

```sh
RINGBRIDGE_WORKER_TOKEN=dev-worker-token-change-me uv run poe serve-lan   # control plane
uv run poe up-local                                                       # stack + models + worker
uv run poe models                                                         # once
```

Then publish an agent and attach a number ([control plane](control-plane.md)). A SIP call to the
number, or a web call dispatched with `{"to_number": ...}` metadata, is answered.

Outside Compose: `python -m ringbridge_agent start`, with these variables:

| Variable | |
|---|---|
| `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` | The LiveKit server that dispatches calls |
| `RINGBRIDGE_SERVER_URL` | The control plane, e.g. `http://localhost:8088` |
| `RINGBRIDGE_WORKER_TOKEN` | The control plane's worker secret, exchanged for short-lived tokens |
| `RINGBRIDGE_AGENT_NAME` | Dispatch name; default `ringbridge`, the name the control plane's dispatch rules use |
| `RINGBRIDGE_OLLAMA_URL`, `RINGBRIDGE_SPEECH_URL` | Where the local providers are |
| Provider keys | Whatever the agents' `api_key_env` options name |

The image is `deploy/docker/agent.Dockerfile`. On Windows, run the worker in Docker: Smart App
Control can block the audio libraries it needs.

## What happens on a call

1. **Who was called.** SIP calls carry the dialled and calling numbers as participant
   attributes. Web calls take them from the dispatch metadata.
2. **Which agent.** `POST /internal/calls/inbound` returns the published spec to run, or a reason
   to reject: unknown number, number not bound, no published version.
3. **Can this worker run it?** The spec is parsed and every provider checked against this
   worker's installed providers. If anything is missing, the call is **rejected straight away**:
   a SIP caller gets a 486 instead of ringing until "no answer". The call is recorded as
   `failed` with reason `provider_unavailable` and the missing providers in the worker log.
4. **Warm up.** The main STT, LLM and TTS models are loaded before speaking (up to 3 minutes).
   A cold local model would otherwise time out on the first reply.
5. **Greet.** The disclosure greeting from the spec is spoken first and can't be interrupted.
6. **Talk.** The agent runs the persona and the start node's goal. The graph runtime (#11)
   adds node transitions, slots and tools.
7. **Report.** Turns, latency metrics (`llm_ttft_ms`, `tts_ttfb_ms`, `stt_ms`,
   `eou_delay_ms`) and the call's start and end go to the control plane as call events. They are
   batched, retried with the same ids, and never block the conversation.
8. **End.** When the caller hangs up, `call.ended` is sent at once, instead of waiting for the
   job's shutdown hook, which may not finish when the room is torn down.

## When something breaks

| Problem | What the caller hears | Call record |
|---|---|---|
| Number unknown, unbound, or no published version | Nothing; the call is rejected | `failed`, with the control plane's reason |
| The agent needs providers this worker doesn't have | Nothing; rejected at once (SIP 486) | `failed`, `provider_unavailable` |
| Control plane unreachable | Nothing; the worker hangs up | none (it could not be reached) |
| A provider fails and a fallback is configured | Nothing unusual; the fallback answers | normal |
| A provider fails with no fallback left | "Sorry, I'm having trouble right now. Please call back in a few minutes." Then it hangs up | `failed`, `provider_error` |
| The broken provider is TTS itself | Silence, then the call ends | `failed`, `provider_error` |

Taking a message or transferring to a person instead of apologising comes with human handoff
(#26).
