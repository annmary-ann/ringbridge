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
  judge: true                  # with --judge: the whole rubric, a list such as [polite], or false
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

## The judge

Assertions can't tell whether the agent was rude, rambled, made up a price or slipped into
another language. `--judge` has an LLM read every finished call and answer one question per
criterion of a fixed rubric:

| Criterion | Fails when |
|---|---|
| `concise` | An agent line is a speech: more than five sentences, more than three options read out at once, or the same thing said twice |
| `polite` | An agent line is rude, curt, sarcastic, lecturing, pressuring, or refuses without courtesy (being brief is fine; a rude caller doesn't excuse it) |
| `no_invented_facts` | The agent states something no source supports: a price, address, hour, policy or free slot not in the business facts or a tool result, "you're booked" when no booking succeeded, a detail the caller never gave |
| `correct_language` | An agent line is in a language the spec doesn't allow, even when the caller uses it |

The business facts are the spec's persona, greeting, opening hours and `business.knowledge`
files; the allowed languages are `language.default` and `language.allowed`. Answers are JSON
with the reasoning first, at temperature 0, and a failing verdict quotes the line. An answer the
judge can't give (twice) counts as a fail.

**How each criterion is decided.** Built for a small local model, so each question is one it
gets right:

- `correct_language`: one question about the whole call.
- `polite`: one question per agent line, with examples of lines that fail. Asked about a whole
  call, a 4B model rated almost any reply "calm and respectful".
- `concise`: a rule first: any agent line over five sentences, or reading out more than three
  short items at once, fails without asking the model. The model then judges what a rule can't
  see, such as repetition and filler.
- `no_invented_facts`: a rule first: an agent line that says a booking was made, moved or
  cancelled ("you're booked", "is cancelled") fails unless a calendar tool succeeded at it
  earlier in the call. Then one question per agent line: does this line state anything the
  facts, the tool results or the caller don't? Asked once about a whole call, a 4B model passed
  most invented prices and policies; asked line by line, it finds them.

The rules are part of the versioned prompts file (`rule:`), so they change with the version.

**The judge gates the suite, not each scenario.** A scenario passes on its assertions alone. Each
criterion must pass in at least `--judge-min-rate` (default 0.9) of all judged runs, or the suite
fails. One doubtful verdict from a small model shouldn't fail a scenario, but an agent that turns
curt, or starts inventing prices, shows up across runs. The report adds a table per criterion
and lists every failing verdict with the quoted line and the reason.

**Prompts are versioned.** They live in `packages/ringbridge-sim/src/ringbridge_sim/judge_prompts/`
(`v1.yaml`); `--judge-version` picks one, and every report names the version and model. A
published version is never edited: copy it to `v2`, change that, and measure it.

**Calibration.** `examples/dental-clinic/evals/judge-calibration.yaml` holds 40 calls of the
dental agent, each labelled pass or fail on every criterion (160 labels; 11 clean calls, and 6
to 12 failing calls per criterion, including near misses such as a calm reply to a rude caller or
an English answer to a Hindi-speaking one). The calls were written for the set, each fault put
in on purpose, so every label says what was meant; a `note` on each case says what it is about.
`judge-eval` scores a judge against them:

```sh
python -m ringbridge_sim judge-eval examples/dental-clinic/agent.yaml \
  examples/dental-clinic/evals/judge-calibration.yaml --out calibration.md
```

It reports agreement and Cohen's kappa per criterion and overall, how often the judge was too
strict or too lenient, and every disagreement, and exits 1 below `--min` (default 0.8 overall).

Prompts v1 with `qwen3:4b-instruct` on a laptop CPU (18 Dec 2026, about 70 minutes):

| Criterion | Agreement | Kappa | Too strict | Too lenient |
|---|---|---|---|---|
| concise | 97.5% | 0.93 | 1 | 0 |
| polite | 87.5% | 0.59 | 3 | 2 |
| no_invented_facts | 92.5% | 0.83 | 3 | 0 |
| correct_language | 97.5% | 0.89 | 0 | 1 |
| **overall** | **93.8%** | **0.82** | 7 | 3 |

Politeness is the weakest: the model still lets some sarcasm and a long rant through, and calls
a few plain lines blunt. The misses are listed in the report `judge-eval` writes. A judge is a
second opinion on the transcript, not a replacement for reading failed calls; a faster or larger
model behind `--judge-url` should do better, and `judge-eval` measures it the same way.

Runs differ a little between machines, even at temperature 0 with a fixed seed: the same prompts
and model on a GitHub runner agreed 92.5% (kappa 0.78): two facts verdicts went the other way.
The gate is on agreement, so read the kappa alongside it.

Getting there took three changes to the first draft, each measured on this set: the shared
prefix (four times faster), the length and "you're booked" rules, and asking about tone and
facts one line at a time. The first draft agreed 90% overall but no better than chance on
politeness (kappa -0.08), and it passed most invented facts.

**Cost.** A judged call costs two requests plus up to two per agent line. They all share the
facts and the call as a prefix and differ only in the question at the end, so a local model
reads the call once and reuses it (its KV cache); on a CPU, reading the prompt is most of the
time. `--max-tokens` caps the whole suite: once the agent, the caller and the judge have spent
that many tokens (as their APIs report them), no further run starts, the report lists what was
skipped, and the suite fails. With local models the cap is a time bound; with a hosted model
it is a cost bound.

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
| `--judge` | off | Judge every call on the rubric ([the judge](#the-judge)) |
| `--judge-model`, `--judge-url`, `--judge-api-key-env` | as for the caller | The judge's model and OpenAI-compatible API |
| `--judge-version` | `v1` | Judge prompts version |
| `--judge-min-rate R` | `0.9` | Each criterion's pass rate over all judged runs |
| `--max-tokens N` | no cap | Start no run once the agent, caller and judge have spent N tokens |

## The example suite, and a broken agent

`examples/dental-clinic/scenarios/` has 21 scenarios for the dental receptionist: new and
existing patients booking, a taken slot, a closed day, a withheld number, a caller who corrects
the read-back, hesitates at it ("sure... actually, wait") or never says yes, or changes the
day, moving and cancelling an appointment (and one that doesn't exist), an emergency, a billing
question and a caller partway through a reschedule who go to a person, a transfer nobody
picks up (the agent takes a message), "am I talking to a robot?", "stop calling me", a request
for medical advice, a question with nothing to book, and a wrong number.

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

CI runs the simulator's tests on every PR (scenario loading, every assertion, the judge and
the token cap, the whole loop with scripted models, the broken agent failing).

**The scenario workflow** (`.github/workflows/scenarios.yml`) runs the real thing on PRs that
touch the agent, the simulator, the spec models or the examples: Ollama with `qwen3:4b-instruct`
on the runner's CPU (the model is cached between runs), four scenarios at one seed covering
booking, rescheduling, a refused medical question and a handoff, judged on the rubric with a
1M-token cap and a 150-minute job timeout. A judged call takes about 17 minutes on a laptop CPU
(7 for the call, 10 for the judge) and spends about 80k tokens. For now it only reports: one
seed with a 4B model fails now and then on its own, so a scenario or a criterion that misses its
rate shows as **Failed.** in the PR comment, but the check stays green. When a PR changes the
judge's prompts or its labelled calls, a second job, in parallel, reruns the calibration and
fails below 0.8 agreement. A third job posts both reports as one PR comment, updated in place on
each push; the job summaries keep them, and the suite's JSON is an artifact. Everything runs on free models, so a run costs nothing but
runner time. PRs from forks get the job summaries but no comment, since their token can't write
to the PR.

## Not yet

- Voice-mode simulation (audio, noise, interruptions) is later work in architecture §7.
- The CI subset is six scenarios at one seed, because a CPU runner is slow; the full suite is a
  local run, or a CI run with a faster model behind `--judge-url` and `--caller-url`.
- Results from a run are not stored by the control plane yet; keep the JSON.
