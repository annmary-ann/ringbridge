# Post-call: each call's outcome

When a call ends, Ringbridge reads it and writes down what happened, in the fields the agent's
spec asks for under `post_call.extract`. Your CRM, your dashboards and the follow-ups work from
those fields, so they are validated and never guessed.

```yaml
post_call:
  extract:
    outcome:
      type: enum
      values: [booked, rescheduled, cancelled, info_only, handoff, no_answer, voicemail]
      description: >-
        booked: a new appointment the booking succeeded for. rescheduled: ...
    summary: { type: string, max_words: 80 }
    urgent: { type: boolean, description: "Pain, swelling or bleeding was mentioned." }
```

Field types are `enum` (with `values`), `string` (optionally `max_words`), `number` and
`boolean`. **Write a `description` for every field whose meaning isn't obvious from its name**:
it goes into the prompt, and a value nobody defined is a value the model guesses.

## How it runs

1. **The call ends.** The worker's `call.ended` event, or LiveKit closing the room when the worker
   died, writes a post-call run in the same transaction. Each call gets one, however many times
   its end is reported.
2. **A short wait.** The run is due `RINGBRIDGE_POSTCALL_GRACE_S` (10 s) later, so the last batch
   of transcript events can land first.
3. **Extraction.** The agent's own LLM reads the transcript: what the caller and the agent said,
   plus what the agent's tools really did (`[action: calendar.book succeeded]`). It is asked for
   JSON matching a schema built from the fields, using `null` when the call doesn't settle a
   field, and to count an action as done only when a tool shows it succeeded.
4. **Validation and one repair.** The answer is checked here: every field present, no extra
   fields, enum values from the list, `max_words` kept, right types. If anything is wrong, the
   model gets one more try with the problems listed.
5. **The result.**
   - `done`: the outcome is stored and `call.analyzed` is sent to subscribed webhooks
     ([webhooks.md](webhooks.md)), in one transaction.
   - `failed`: still wrong after the repair, or the LLM refused the request. The problems are
     stored instead of an outcome, and no webhook fires. Nothing is guessed.
   - `skipped`: nothing to read. The call had no agent version, the agent extracts nothing, or
     nobody spoke.

```console
$ ringbridge calls show 3f2a
inbound completed (agent_hangup)
[00:00] Agent: Hi, this is Asha, Smile Dental's AI assistant...
...
outcome:
  outcome: booked
  existing_patient: False
  summary: Meera Thomas booked her first cleaning for Tuesday at 10.
  urgent: False
```

`GET /v1/calls/{id}/analysis` returns the same: `status`, `outcome`, `problems`, `last_error`,
`attempts`, `model` and `completed_at`.

## Crashes and retries

Runs are claimed the way the outbox claims rows ([control-plane.md](control-plane.md#the-outbox-side-effects-after-a-call)):
one at a time, with a lease (the timeout plus 60 s) committed before the LLM is called. If the
server dies mid-extraction, the run comes due again when the lease ends and starts over; a run
that outlived its lease can't store a second answer. An LLM that is down, slow or rate-limited is
retried with jittered backoff (from 60 s, doubling) up to `RINGBRIDGE_POSTCALL_MAX_ATTEMPTS`,
then the run is `failed` with the last error.

## Which LLM

The agent's own `voice.llm`, when it speaks the OpenAI API: `ollama` (the free local default) or
`openai-compatible` (OpenAI, Groq, OpenRouter, vLLM, ...), with the same `base_url` and key.
Extraction runs at temperature 0 and asks for a JSON schema response format.

To use one model for every agent's post-call work, for example a bigger local model than the
one that answers calls, set:

| Variable | |
|---|---|
| `RINGBRIDGE_POSTCALL_LLM_URL` | API root, e.g. `http://localhost:11434/v1` |
| `RINGBRIDGE_POSTCALL_LLM_MODEL` | Model name (default: the agent's) |
| `RINGBRIDGE_POSTCALL_LLM_API_KEY` | Bearer key, if the server needs one |

## Measuring accuracy

`examples/dental-clinic/evals/post-call.yaml` has 30 labelled calls: bookings, failed bookings,
an agent that *said* it booked without booking, reschedules, cancellations, handoffs, urgent
calls, wrong numbers, sales calls, voicemail, Hindi and Malayalam mixed with English. Score a
model on them:

```console
$ uv run python -m ringbridge_server.extraction_eval \
    examples/dental-clinic/agent.yaml examples/dental-clinic/evals/post-call.yaml
```

Enum, number and boolean fields are scored exactly; strings only have to be valid. It exits 1
below `--min` (0.95). Write a set like it for your own agent before trusting its outcomes.

## Not yet

- Follow-ups (`post_call.follow_ups`) are planned in the same transaction as the outcome and
  sent through the outbox: [messaging.md](messaging.md).
- Recordings are uploaded by LiveKit egress, with retention (#27).
