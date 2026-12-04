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
   **Outbound calls** the control plane placed (`ringbridge call test`) carry their call id
   instead; the worker asks `/internal/calls/{id}/route`, warms up while the phone rings, and
   greets only once the callee answers (`no_answer` after 60 s).
2. **Which agent.** `POST /internal/calls/inbound` returns the published spec to run, or a reason
   to reject: unknown number, number not bound, no published version.
3. **Can this worker run it?** The spec is parsed and every provider checked against this
   worker's installed providers. If anything is missing, the call is **rejected straight away**:
   a SIP caller gets a 486 instead of ringing until "no answer". The call is recorded as
   `failed` with reason `provider_unavailable` and the missing providers in the worker log.
4. **Warm up.** The main STT, LLM and TTS models are loaded before speaking (up to 3 minutes).
   A cold local model would otherwise time out on the first reply.
5. **Greet.** The disclosure greeting from the spec is spoken first and can't be interrupted.
6. **Talk.** The conversation follows the spec's graph (see below).
7. **Report.** Turns, latency metrics (`llm_ttft_ms`, `tts_ttfb_ms`, `stt_ms`,
   `eou_delay_ms`) and the call's start and end go to the control plane as call events. They are
   batched, retried with the same ids, and never block the conversation.
8. **End.** When the caller hangs up, `call.ended` is sent at once, instead of waiting for the
   job's shutdown hook, which may not finish when the room is torn down.

## The conversation graph

Each node of the spec's `graph` runs as its own LiveKit agent, with instructions built from the
persona, the node's goal, the slots it collects, what is already known, and where it can go next.
The LLM proposes; the runtime decides:

| The LLM calls | The runtime |
|---|---|
| `record_details` with some of the node's slots | Checks each value against its type (enum values, `YYYY-MM-DD`, `HH:MM`, E.164 phone, email, ...), stores the good ones, and says back what was refused and what is still needed |
| `go_to(step)` | Allows only the node's own transitions, and only once every **required** slot of the node is filled. A refusal goes back to the LLM as a tool error saying what to collect first |
| A spec tool (`calendar.book`, `crm.lookup_contact`, ...) | Calls the connector. Until connectors exist (#18-#22) it answers that the tool is not connected, so the agent doesn't claim it was done |
| `call.end` | Ends the call |

Only the current node's tools are offered, so a booking tool can't be called from triage.
Transitions and tool calls are reported as call events, and every turn carries the node it
happened in.

**Limits per node:**

- `max_turns`: after that many caller turns in the node, the call goes to a node with
  `action: transfer` if the current node has a transition to one; otherwise the agent apologises
  and ends the call.
- `silence_timeout_s` (default 15 s): after that long without the caller speaking, the agent asks
  if they are still there; a second silence in a row ends the call politely.

**Handoff nodes** (`action: transfer`) currently promise a call back and end the call. Live
transfer to a person arrives with #26.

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
