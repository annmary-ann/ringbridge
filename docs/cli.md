# The `ringbridge` CLI

Everything needed for a first call, from a terminal. Commands that talk to the control plane take
`--server` (default `http://localhost:8088`, or `RINGBRIDGE_SERVER_URL`), and every command takes
`--json` for scripts. Errors go to stderr with exit code 1.

On Windows with Smart App Control, run it in Docker: `bash scripts/check-in-docker.sh ringbridge ...`.

## Quickstart, with only the CLI

With the stack, the free local models and the control plane running
([dev stack](dev-stack.md), [providers](providers.md), [control plane](control-plane.md)):

```sh
ringbridge init front-desk --business "Smile Dental"     # front-desk/agent.yaml, free local models
ringbridge agent validate front-desk/agent.yaml
ringbridge agent publish front-desk/agent.yaml           # creates the agent; v1

# your phone line: who may send calls, and where outbound calls go
ringbridge trunks add main --allow 203.0.113.0/24 --address sip.your-provider.example

ringbridge numbers attach +914842000123 front-desk       # this number answers with front-desk
ringbridge call test +919876543210 --as +914842000123    # front-desk calls you; transcript at the end
```

For development without a phone line, point the trunk at a softphone or at the local SIP bridge
itself (`--address 127.0.0.1:5060 --allow 127.0.0.0/8 --allow 172.16.0.0/12`): calling your own
number then reaches your own agent.

## Commands

| Command | What it does |
|---|---|
| `init [DIR] [--name] [--business]` | A folder with a starter `agent.yaml` on the free local models. Never overwrites |
| `agent validate FILES... [--strict]` | Check specs; errors fail, warnings fail with `--strict` |
| `agent schema` | Print the AgentSpec JSON Schema |
| `agent publish FILE` | Validate, create the agent if new, publish the next version. Says `unchanged` if the spec didn't change |
| `agent list` | Agents and their latest version |
| `trunks add NAME [--direction] [--allow CIDR...] [--address HOST] [--username] [--password]` | Register a SIP trunk; it is set up in LiveKit straight away |
| `trunks list` | Trunks, their numbers and LiveKit sync state |
| `numbers attach NUMBER AGENT[@VERSION] [--trunk]` | Make an agent answer a number (the latest version, or pin one with `@3`). Adds the number if new |
| `numbers list` | Each number and what answers it right now |
| `call test DESTINATION --as NUMBER [--no-wait] [--timeout]` | The agent on NUMBER calls DESTINATION through its trunk; prints the transcript when the call ends |
| `calls list [--limit]` | Recent calls |
| `calls show ID` | A call's details, transcript and post-call outcome; the short id from `calls list` works |
| `calls recording ID [--delete]` | A call's recording and a download link that expires; or delete it now ([recordings](recordings.md)) |
| `callbacks list [--all]` | Callers to ring back: transfers nobody took, with their messages ([handoff](handoff.md)) |
| `callbacks done ID` | Mark a callback done; the short id works |
| `project show` | This project's settings |
| `project retention DAYS\|default` | How long recordings are kept |
| `outbox list [--dead] [--limit]` | Webhooks, CRM updates and messages waiting to go out, sent, or given up on, with the last error |
| `outbox replay [IDS...]` | Send dead rows again (these, or all of them). They keep their idempotency keys, so nothing is done twice |
| `connectors list` | Connectors installed here, built-in and third-party, and the kinds each backs ([connectors](connectors/README.md)) |
| `sim run AGENT SCENARIOS [--seeds] [--only] [--judge] [--max-tokens] [--out] [--markdown] ...` | Run scenarios against an agent in text mode, with an LLM playing each caller and, with `--judge`, another grading each call on a rubric; exits 1 if a scenario or a rubric criterion misses its pass rate. Needs `ringbridge-cli[sim]` ([simulation](simulation.md)) |

## Outbound test calls

`call test` asks the control plane to place the call (`POST /v1/calls/test`):

1. It needs the number's trunk to allow outbound calls: direction `outbound` or `both`, with an
   `--address`. LiveKit also needs a caller ID, so outbound works once the trunk has a number;
   until then the trunk shows `sync_status: pending` with that reason.
2. The control plane records an outbound call, creates its room, sends the agent worker in, and
   dials DESTINATION through the trunk.
3. The worker warms up the models while the phone rings, and greets only once the call is
   answered. A call nobody answers within 60 s is recorded as `no_answer`.
