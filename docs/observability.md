# Observability: one trace per call

Every call is one OpenTelemetry trace ([ADR-0012](adr/0012-observability-otel.md)). The agent
worker exports it over OTLP; the dev stack's Jaeger shows it at http://localhost:16688
(service `ringbridge-agent`).

## Find a call's trace

The call record carries its trace id:

```sh
ringbridge calls show 94d3d4ec          # prints "trace <id> (dev stack: http://localhost:16688/trace/<id>)"
curl localhost:8088/v1/calls/<call id>  # "trace_id": "aeb511387c6ba274873ad1a8e2bac45e"
```

## What is in a trace

A real call from the dev stack (fake models, so model time is near zero; the structure and the
pipeline timings are real):

```
ringbridge.call  39389 ms  [call_id, agent=fake-desk, agent_version=2, direction=inbound, end_reason=caller_silent]
  room_connect  180 ms
  agent_session  40954 ms
    session_start  26 ms
      wait_for_audio_track  602 ms
      start_agent_activity  8 ms
    user_turn                      caller speaking, end-of-turn wait, transcript
      user_speaking / eou_wait / on_user_turn_completed
    agent_turn  1637 ms
      llm_node  36 ms  [gen_ai.request.model, lk.response.ttft]
        llm_request  33 ms  [gen_ai.operation.name=chat, gen_ai.usage.input_tokens/output_tokens,
                             gen_ai.response.time_to_first_chunk, ...]
      tts_node  74 ms
        tts_request ...
      agent_speaking  1585 ms
    function_tool                  graph tools: record_details, go_to, calendar_*, call_end
    session_close  2026 ms
```

- `ringbridge.call` is Ringbridge's span: the call id, agent, version, direction, and how the call
  ended (`end_reason`). It is marked as an error when the call failed.
- Everything under `agent_session` comes from LiveKit Agents, with GenAI semantic-convention
  attributes on LLM spans: model, provider, token usage and time to first chunk.

## Metrics

| Metric | Labels | |
|---|---|---|
| `ringbridge.turn.latency` (histogram, ms) | `stage`, `agent` | `stt_ms`, `eou_delay_ms`, `llm_ttft_ms`, `tts_ttfb_ms`, and `voice_to_voice_ms`: from the end of the caller's speech to the agent's first audio |
| `ringbridge.tool.calls` (counter) | `tool`, `ok`, `agent` | Tool errors are `ok=false` |
| `ringbridge.turn.interruptions` (counter) | `agent` | Agent turns the caller talked over |

The same per-turn numbers are also stored as `metric` call events (`GET /v1/calls/{id}/events?type=metric`).

## Configuration (agent worker)

| Variable | |
|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Turns tracing on, e.g. `http://jaeger:4318`. Unset: nothing is exported |
| `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT` | Full URL for metrics. Unset: no metrics export (Jaeger takes traces only) |
| `OTEL_SERVICE_NAME` | Default `ringbridge-agent` |
| `RINGBRIDGE_TRACE_CONTENT` | `true` puts what was said, and tool arguments and results, into traces. **Off by default**: calls carry personal data ([ADR-0013](adr/0013-compliance-as-features.md)), and a trace backend is rarely where it belongs |

The `agent` service in the `local` Compose profile is set up for the dev stack's Jaeger.
