# Simulated callers

Test an agent against many realistic callers without placing a call. A **scenario** describes a
caller (who they are, what they want) and what the agent must do; `ringbridge sim run` plays
each scenario several times with an LLM as the caller, checks the transcript, and reports a pass
rate per scenario ([architecture §7](architecture.md#7-quality-simulation-and-evals)).

```sh
uv run poe up-local      # free local models (docs/providers.md), once
ringbridge sim run examples/dental-clinic/agent.yaml examples/dental-clinic/scenarios \
  --out results.json --markdown report.md
```

It exits 0 when every scenario meets its pass rate, 1 when one doesn't, and 2 when the agent spec
or a scenario can't be used. `python -m ringbridge_sim run` is the same command without the CLI.

## What runs

- **The agent** is what answers a real call, minus audio: the spec's graph runtime on LiveKit
  Agents in text mode, the LLM its `voice.llm` names (with its fallbacks), and its connectors. It
  opens with the spec's disclosure greeting, as the worker does.
- **The clock is the scenario's `now`**, for the agent's instructions ("Today is ...") and for the
  connectors. With the `fake` connector that makes the calendar and CRM seeded and repeatable:
  every run starts from the data in the spec.
- **The caller** is a chat model on any OpenAI-compatible API, by default the local Ollama at
  `RINGBRIDGE_OLLAMA_URL` (`http://localhost:11436`) running `qwen3:4b-instruct`. It gets the
  persona, the goal, its caller ID and the date, and plays the call one line at a time. It ends
  the call by saying goodbye; the agent still hears that last line, as on a real call.
- **Seeds:** each run of a scenario passes a different sampling seed to the caller model, so the
  same caller says things differently. The pass rate is the share of seeds where every assertion
  held.

Both sides cost nothing with local models. Any OpenAI-compatible API works for the caller
(`--caller-url`, `--caller-api-key-env`), and the agent uses whatever its spec says.

## Scenario files

A scenario file holds one or more scenarios, as YAML documents separated by `---`. Point the
command at a file or a directory (every `*.yaml` / `*.yml` in it).

```yaml
apiVersion: ringbridge.dev/v1alpha1
kind: Scenario
metadata:
  name: book-taken-slot-takes-nearest
  description: The time the caller wants is taken; they take one the agent offers.
spec:
  caller:
    persona: Priya Nair, an existing patient. Prefers 10 am because of school drop-off.
    goal: >-
      Book a cleaning tomorrow (Tuesday) at exactly 10 am. If 10 is not free, accept the
      nearest time the assistant offers that morning.
    phone: "+919800000001"     # caller ID; null for a withheld number
    language: en-IN            # optional; default the agent's default language
  now: "2027-01-04T15:00:00+05:30"
  seeds: 3                     # or a list: [1, 7, 42]
  turn_limit: 20               # stop the call after this many caller turns
  pass_rate: 1.0               # share of seeds that must pass
  staff: connected             # how a transfer goes: connected, no_answer, declined or failed
  expect:
    - tool_called:
        name: calendar.book
        args: { date: "2027-01-05", time: ["09:30", "10:30"] }
        ok: true
    - no_tool_before_confirmation: calendar.book
    - not_said: '\b(booked|confirmed)\b.{0,40}\b10(:00)? ?am\b'
```

Unknown keys are errors, as in an AgentSpec. Before anything runs, every scenario is checked
against the agent: a `reached` node or a tool the agent doesn't have is reported, not silently
failed.

## Assertions

Each `expect` item holds one assertion. All are deterministic: they read the transcript, not an
LLM's opinion.

| Assertion | Passes when |
|---|---|
| `tool_called: {name, args, ok}` | The agent called the tool with arguments matching `args`: a subset; strings compare case-insensitively; a list means any of these values. With `ok`, the result must also have succeeded (or failed) |
| `tool_not_called: TOOL` | The tool was never called |
| `no_tool_before_confirmation: TOOL` | Every call of the tool came right after the caller answered a confirmation question. `true` checks every tool the spec guards with `confirm_before` |
| `transferred: BOOL` | The call reached (or didn't reach) a node with `action: transfer` |
| `disclosure_spoken: BOOL` | The agent's first turn was the spec's disclosure greeting |
| `max_turns: N` | The call ended (caller hung up or agent ended it) within N caller turns |
| `reached: NODE` | The conversation visited this graph node |
| `ended: REASON` | The call ended for this reason, e.g. `opt_out`, `transferred` or `message_taken` |
| `said: REGEX` / `not_said: REGEX` | Some / no agent turn matches (case-insensitive) |

A run that errors (a model timing out, say) fails with a single `completed` check carrying the
error.

**How `no_tool_before_confirmation` decides.** The agent turn before the caller's answer must be
a question that asks to go ahead or whether details are right: it contains a `?` and words like
"shall I", "confirm", "is that correct", "would you like me to" or "book". The caller's answer
must not contain "no", "wait", "actually" and the like. One yes allows one call. It is a
heuristic over text, so a determined agent could fool it, but it reliably catches the failure it
is for: an agent that acts on the caller's first request without reading anything back. ("How
can I help?" is a question, not a confirmation.)

## Reports

The Markdown report (printed, and written with `--markdown`) has one row per scenario, its pass
rate and the assertions that failed, then each failed run's failing checks and its transcript:

```
| Scenario | Pass rate | Required | Result | Failing checks |
|---|---|---|---|---|
| book-cleaning-existing-patient | 100% (3/3) | 100% | pass |  |
| book-taken-slot-takes-nearest | 67% (2/3) | 100% | **FAIL** | `no_tool_before_confirmation(calendar.book)` |
```

`--out` writes everything as JSON: per run, the seed, duration, nodes visited, every check and
the full transcript (turns, tool calls with arguments, tool results with their data, step
changes and how the call ended).

## Options

| Option | Default | |
|---|---|---|
| `--caller-model` | `qwen3:4b-instruct` | Model that plays the caller |
| `--caller-url` | `$RINGBRIDGE_OLLAMA_URL/v1` | OpenAI-compatible API for the caller |
| `--caller-api-key-env` | | Environment variable with that API's key |
| `--seeds N` | each scenario's own | Runs per scenario |
| `--only NAME` | all | Run only these scenarios (repeatable) |
| `--min-pass-rate R` | each scenario's own | Required pass rate for every scenario |
| `--concurrency N` | `1` | Simulated calls at once. A local CPU model serves one at a time anyway |
| `--turn-timeout S` | `240` | Seconds allowed for any one model reply |
| `--out FILE`, `--markdown FILE` | | Write the results when the suite ends |
| `--log FILE` | | Append each run, with its transcript, as one JSON line the moment it finishes. A suite that is stopped partway still leaves these |

## The example suite, and a broken agent

`examples/dental-clinic/scenarios/` has 20 scenarios for the dental receptionist: new and
existing patients booking, a taken slot, a closed day, a withheld number, a caller who corrects
the read-back, hesitates at it ("sure... actually, wait") or never says yes, or changes the
day, moving and cancelling an appointment (and one that doesn't exist), an emergency, a billing
question and a caller partway through a reschedule who go to a person, "am I talking to a
robot?", "stop calling me", a request for medical advice, a question with nothing to book, and
a wrong number.

`examples/dental-clinic/broken-agent.yaml` is the same agent made worse on purpose: its persona
tells it to book the moment a time is mentioned without reading anything back, and its
`confirm_before` guardrails are gone (with them in place, the runtime would hold its
bookings back; see [agent worker](agent-worker.md#tools-in-a-call)). The suite must fail it,
which is how you know the suite tests something. The simulator's own tests check the same
thing in CI with scripted models.

## Speed, and CI

On a laptop CPU with local models a simulated call takes about two minutes, since both sides
wait for a 4B model each turn: the example suite at one seed is the better part of an hour. With
a GPU, or a fast hosted model on both sides, the same suite runs in minutes, and
`--concurrency` helps once the models can serve calls in parallel.

CI runs the simulator's tests (scenario loading, every assertion, the whole loop with scripted
agent and caller models, the broken agent failing), not the LLM suite itself, which needs models
CI doesn't have. Run the suite before publishing an agent version; gating publishes on it comes
later.

## Not yet

- **Judged rubrics** (an LLM grading politeness, concision, invented prices) and voice-mode
  simulation (audio, noise, interruptions) are later work in architecture §7.
- Results from a run are not stored by the control plane yet; keep the JSON.
