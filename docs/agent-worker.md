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
| A spec tool (`calendar.book`, `crm.lookup_contact`, ...) | Calls the connector the spec names (see [Tools in a call](#tools-in-a-call)). A tool whose connector isn't configured, or failed to start, answers that it is not connected, so the agent doesn't claim it was done |
| `call.end` | Ends the call |

A node with `action: transfer` isn't run by the LLM: the runtime hands the call to a person,
briefs them, and takes a message if nobody answers ([handoff](handoff.md)).

Only the current node's tools are offered, so a booking tool can't be called from triage.
Transitions and tool calls are reported as call events, and every turn carries the node it
happened in.

## Tools in a call

At the start of a call the worker builds the connectors in the spec's `connectors` block
([connectors](connectors/README.md)), and closes them when the call ends. One that can't be built
is logged and left out; only its tools are affected.

**Typed arguments.** Each built-in tool has its own JSON Schema, not a free-text field. Dates and
times are a local `YYYY-MM-DD` and a 24-hour `HH:MM` in `spec.business.timezone`, which small
models handle far better than ISO timestamps; the runtime turns them into the connector SDK's
timezone-aware types, and the SDK models validate them. A node with calendar tools is told
today's date and time zone in its instructions.

| Tool | Arguments | Default |
|---|---|---|
| `calendar.availability` | `date`, optional `days` (1-7), `from_time`, `to_time`, `duration_min` | 30 minutes, the whole day |
| `calendar.book` | `date`, `time`, `name`, optional `phone`, `email`, `service`, `notes`, `duration_min` | `phone` is the caller ID |
| `calendar.reschedule` | `new_date`, `new_time`, optional `phone`, `current_date` | finds the caller's upcoming appointment |
| `calendar.cancel` | optional `phone`, `date` | finds the caller's upcoming appointment |
| `crm.lookup_contact` | optional `phone`, `email` | the caller ID |
| `message.send` | `channel` (`sms`, `email`, `whatsapp`), `body`, optional `to`, `subject` | texts the caller ID |

**Idempotency.** Every connector call that changes something carries the key
`<call id>:<tool call id>` ([ADR-0010](adr/0010-outbox-for-side-effects.md)), so a replayed tool
call never books twice. If the LLM calls `calendar.book` again for the same time after it already
booked, the clash with the caller's own booking counts as booked, not as a taken slot.

**Results are phrased for speech.** The LLM gets "Booked for Priya Nair, tomorrow at 10:30 am",
not an ISO timestamp. Where it must pass a time back to another tool, the result also has the
exact values: `tomorrow at 10:30 am [date 2027-01-05, time 10:30]`.

**Errors become instructions.** A failure goes back as a tool error the LLM can act on:

| What happened | What the LLM is told |
|---|---|
| The time is taken (`ConflictError`) | It isn't free, with the nearest free times to offer |
| Bad or missing arguments (a date that isn't `YYYY-MM-DD`, a phone number without a country code) | What's wrong; check it with the caller and try again |
| No upcoming appointment, or several | Ask which number it was booked under, or which one they mean |
| The system is down (`UnavailableError`) | Apologise, don't say it was done, offer a call back |
| Bad credentials or configuration (`AuthError`, `ConfigError`) | Apologise and say the team will follow up (and the worker logs an error) |

Each tool call and result is a call event. A result with structured data is sent as
`{"text": <what the LLM was told>, ...}`: a booking carries its `appointment`, which is what the
`booking.created` webhook is built from ([webhooks](webhooks.md)).

**Confirmation before action (`confirm_before`).** The runtime enforces it: the prompt
alone isn't enough, since small models book the moment a caller picks a time. A guarded tool
runs only when one of these holds:

- the agent's last turn was a question that read the action back, and the caller's answer was
  a plain yes. For a booking or a move, the read-back must name the time being booked
  ("Tomorrow at 10:30 am, shall I book it?");
- the call was held, read back and agreed to. A guarded call with no read-back before it
  doesn't run: the LLM gets the read-back to say instead ("Priya Nair, cleaning, tomorrow,
  Tuesday 5 January at 10:30 am"). When the agent has said it and the caller answers yes, the
  runtime runs the held call itself before the agent's next reply, and gives the LLM the
  result to tell the caller. It doesn't wait for the LLM to call the tool again: small models
  often say "you're booked" instead.

Only a plain yes counts: "yes", "sure", "that's right", "haan ji", "theek hai". Anything that
hedges or changes the request is not a yes: "sure... actually, wait", "yes but make it 10",
"hmm", "hold on". The latest answer counts, and each yes allows one call. A held call is logged
(`guardrail held a tool call or claim`) and shows in simulation transcripts as `held >`; it is
not sent as a tool call, because nothing ran.

**No claims without a tool.** Small models also say "your appointment has been moved" when
nothing moved it, or "I'll update your record right away" and then do nothing. The runtime
reads each reply sentence by sentence as it streams out:

- a sentence saying an action was done (booked, moved, cancelled, sent) is not spoken unless
  that tool succeeded earlier in the call. If the reply starts with one, the caller hears "One
  moment." instead;
- a reply that promises an action ("I'll cancel it") and calls no tool is spoken.

Either way the LLM is then told what really happened and what to do: use the tool, or first
move to the step that has it. It replies again. This happens at most three times per call. A
question is never a claim ("Shall I book it?"). In a step that handles existing appointments,
"your appointment is booked for Tuesday" describes one, so it isn't held there. Each claim is
logged and added to the call's trace as a `ringbridge.guardrail` event (`false_claim` or
`empty_promise`).

Checking sentence by sentence means the caller waits for the first full sentence before hearing
anything, which text-to-speech mostly does anyway.

**Global intents, on every turn.** Some requests must work in every step, however the LLM is
doing. The runtime spots them in the caller's words (`graph/intents.py`, English and common
Hinglish) and acts in code before the LLM replies:

| The caller | The agent | Then |
|---|---|---|
| has an emergency ("bleeding that won't stop", "can't breathe", "chest pain") | "That sounds urgent. If anyone is in danger right now, please hang up and call 112." | to a person |
| asks for a person ("can I talk to someone at the front desk?") | "Of course, let me get someone from the team for you." | to a person |
| opts out ("stop calling me", "take my number off your list") | "Understood. I've made a note that you don't want any more calls from us." | the call ends with reason `opt_out` |
| asks "are you a robot?" | "Yes, I'm an AI assistant, not a person." | the LLM carries on, told not to claim otherwise |

"To a person" means a node with `action: transfer`: one the current step leads to, else any in
the graph, so a caller can reach a person even from a step with no route there. With no transfer
node, the LLM is told to say honestly that no one can take the call, and to offer a message
instead. The emergency number follows the country in `language.default` (`en-IN`: 112, `en-US`:
911, `en-GB`: 999), or "your local emergency number". The most urgent intent wins: an emergency,
then an opt-out, then a person. A refusal doesn't count ("no need for a person"), and neither
does "I need someone to look at my tooth". Each intent is logged and added to the call's trace
as a `ringbridge.intent` event; in simulations it shows as `intent >`. The do-not-call list that
an opt-out feeds is #35; until then the call's end reason records it.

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
