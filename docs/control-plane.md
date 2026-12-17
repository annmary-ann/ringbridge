# Control plane

`ringbridge-server` holds all durable state: agents and their published versions, SIP trunks,
phone numbers, calls and call events. It is a FastAPI app on Postgres 16 (SQLAlchemy 2 async +
asyncpg, Alembic migrations). Design: [architecture §3.3 and §9](architecture.md).

## Run it

```sh
uv run poe up        # Postgres and the rest of the dev stack (docs/dev-stack.md)
uv run poe migrate   # create or upgrade the tables
uv run poe serve     # http://127.0.0.1:8088, OpenAPI UI at /docs
```

`python -m ringbridge_server serve --migrate` does both steps in one, which suits containers.

Settings come from `RINGBRIDGE_*` environment variables or `.env`:

| Variable | Default | |
|---|---|---|
| `RINGBRIDGE_DATABASE_URL` | `postgresql://ringbridge:ringbridge@localhost:5435/ringbridge` | Any `postgresql://` URL; the asyncpg driver is added for you |
| `RINGBRIDGE_HOST` / `RINGBRIDGE_PORT` | `127.0.0.1` / `8088` | |
| `RINGBRIDGE_LOG_LEVEL` | `INFO` | |
| `RINGBRIDGE_LOG_JSON` | `true` | One JSON object per line; `false` for plain text |
| `RINGBRIDGE_DB_POOL_SIZE` / `RINGBRIDGE_DB_MAX_OVERFLOW` | `5` / `10` | |
| `RINGBRIDGE_MAX_SPEC_BYTES` | `1000000` | Largest spec a publish accepts |
| `RINGBRIDGE_WORKER_TOKEN` | unset | Shared secret agent workers exchange for short-lived tokens; unset disables `/internal` |
| `RINGBRIDGE_WORKER_TOKEN_TTL_S` | `900` | Lifetime of a worker token |
| `LIVEKIT_URL` / `LIVEKIT_API_KEY` / `LIVEKIT_API_SECRET` | the dev stack's | Also accepted with a `RINGBRIDGE_` prefix |
| `RINGBRIDGE_SIP_RECONCILE_INTERVAL_S` | `300` | How often LiveKit's SIP setup is checked against the database; `0` turns it off |
| `RINGBRIDGE_AGENT_NAME` | `ringbridge` | LiveKit Agents worker name that dispatch rules send calls to |
| `RINGBRIDGE_OUTBOX_DISPATCH_INTERVAL_S` | `5` | How often due outbox rows (webhooks, CRM updates, messages) are delivered; `0` turns the dispatcher loop off |
| `RINGBRIDGE_OUTBOX_MAX_ATTEMPTS` | `5` | Delivery attempts before a row is dead-lettered |
| `RINGBRIDGE_OUTBOX_TIMEOUT_S` | `10` | Timeout for one delivery attempt |
| `RINGBRIDGE_OUTBOX_BACKOFF_BASE_S` | `30` | First retry delay; doubles per attempt with jitter, capped at 1 hour |
| `RINGBRIDGE_POSTCALL_INTERVAL_S` | `5` | How often due post-call runs are looked for; `0` turns post-call off ([post-call.md](post-call.md)) |
| `RINGBRIDGE_POSTCALL_GRACE_S` | `10` | Wait after a call ends before reading it, for the last transcript events |
| `RINGBRIDGE_POSTCALL_TIMEOUT_S` | `300` | Time one extraction may take |
| `RINGBRIDGE_POSTCALL_MAX_ATTEMPTS` | `4` | Tries when the LLM is down or slow, before the run is `failed` |
| `RINGBRIDGE_S3_ENDPOINT`, `RINGBRIDGE_RECORDING_*` | unset, ... | Call recordings: the store, retention and download links ([recordings.md](recordings.md#storage)) |
| `RINGBRIDGE_WEBHOOK_ALLOW_PRIVATE` | `false` | Allow webhook delivery to loopback and private addresses (development only; see [webhooks.md](webhooks.md#destinations)) |

## Health

- `GET /healthz`: the process is up. Never touches the database.
- `GET /readyz`: 200 when the database answers within 2 s **and** its schema is at the
  migration head this build ships; 503 with a reason otherwise. Point load balancer readiness
  probes here, so a server never takes traffic against an unmigrated database.

Every response carries `x-request-id` (the caller's, or a new one), and every API request is
logged once with its id, status and duration.

## Agents and versions

An agent is a name. Its behaviour lives in **versions**: each publish validates an
[AgentSpec](agent-spec.md) and stores an immutable snapshot.

```sh
# create the agent (the name must equal metadata.name in its specs)
curl -X POST localhost:8088/v1/agents -H 'content-type: application/json' \
  -d '{"name": "smile-dental-receptionist"}'

# publish a version from YAML (application/json works too)
curl -X POST localhost:8088/v1/agents/$AGENT_ID/versions \
  -H 'content-type: application/yaml' --data-binary @examples/dental-clinic/agent.yaml
```

| Result | Meaning |
|---|---|
| `201` | New version stored (`version` counts up from 1), with any validator warnings |
| `200` | The spec is identical to the latest version, so nothing new was stored. Formatting and comments do not count, so CI can publish on every merge |
| `422` | The spec has errors: `{"detail", "issues": [{"severity", "path", "message", "line"}]}`, the same issues `ringbridge agent validate` prints |
| `404` / `413` / `400` | Unknown agent / body over the size limit / body not UTF-8 |

Each version stores both `spec` (the validated document with defaults filled in, which is
exactly what a worker runs) and `source` (the text as submitted, comments included) plus a
SHA-256 of the canonical spec. Concurrent publishes lock the agent row, so version numbers never
collide or skip.

Other endpoints: `GET /v1/agents`, `GET /v1/agents/{id}`, `GET /v1/agents/{id}/versions`,
`GET /v1/agents/{id}/versions/{n}`.

## Calls and events

Agent workers report what happens on a call as **events**. The control plane stores them in
order, exactly once, and builds the transcript from them.

**Worker API** (`/internal/calls`, needs a worker token, see [Worker authentication](#worker-authentication)):

| Endpoint | |
|---|---|
| `POST /internal/calls` | Register a call for a LiveKit room: `{"direction", "livekit_room", ...}`. Repeating it for the same room returns the same call (200 instead of 201) |
| `POST /internal/calls/{id}/events` | A batch of up to 500 events: `{"events": [...]}`. Returns `{"accepted", "duplicates", "status"}` |

Every event has `event_id` (chosen by the worker, unique within the call), `seq` (its order on
the call), `occurred_at` (with a time zone) and a `type`:

| Type | Fields |
|---|---|
| `call.started` | `from_number`, `to_number`. The call becomes `in_progress` |
| `turn` | `speaker` (`caller` or `agent`), `text`, `language`, `node`, `interrupted`, `started_at` |
| `tool_call` | `tool_call_id`, `name`, `arguments` |
| `tool_result` | `tool_call_id`, `name`, `ok`, `result`, `error`, `duration_ms` |
| `transition` | `from_node`, `to_node`, `reason` |
| `metric` | `name` (e.g. `voice_to_voice_ms`), `value`, `unit`, `turn_seq` |
| `call.ended` | `status` (`completed`, `no_answer`, `busy`, `failed`, `canceled`), `reason` |

The models live in `ringbridge_core.events`, so workers and the server share one definition.

Retrying is always safe. Events already stored are skipped by `event_id` and listed under
`duplicates`, even when several retries race. `call.started` and `call.ended` change the call
only the first time, so a replayed batch never reopens a finished call. Batches may arrive out
of order; `seq` decides the order when reading.

**LiveKit webhooks close calls too.** The worker reports `call.ended` when the caller hangs up,
but a worker can crash or lose its connection. LiveKit posts room events to
`POST /internal/livekit/webhook`, signed with the LiveKit API key and secret, and the server
checks the signature. A call still open when its room finishes (`room_finished`), or when its SIP
caller leaves (`participant_left`), is closed: `completed` if it was answered, `canceled` if not,
with the reason `room_finished` or `caller_left`. A `call.ended` event is added to the call's
history. If the worker already ended the call, the webhook changes nothing; a late `call.ended`
from the worker doesn't change a call the webhook closed. After a warm transfer
([handoff.md](handoff.md)) the call is already `transferred` and the agent has left: the first
SIP participant to leave ends the room for the other side too. The person's leg
(`ringbridge-staff-*`) leaving never closes a call. The dev stack's LiveKit is configured
to post there (`deploy/compose/livekit.yaml`); in production, add the same `webhook:` block with
your server's URL.

**Reading** (`/v1/calls`):

- `GET /v1/calls`: newest first, `?status=` to filter.
- `GET /v1/calls/{id}` and `GET /v1/calls/{id}/events` (`?type=turn&type=tool_call` to filter).
- `GET /v1/calls/{id}/analysis`: the outcome read from the call once it ended, or why it
  couldn't be ([post-call.md](post-call.md)).
- `GET /v1/calls/{id}/recording`: the recording's status and an expiring download link;
  `DELETE` deletes it now ([recordings.md](recordings.md)). `GET`/`PATCH /v1/project` reads and
  sets how long recordings are kept.
- `GET /v1/callbacks?status=open|done|all` and `POST /v1/callbacks/{call_id}/done`: callers to
  ring back after a transfer nobody took ([handoff.md](handoff.md)).
- `GET /v1/calls/{id}/transcript`: speaker, text and milliseconds since the call started for
  each turn, plus `complete` once the call has ended. `?format=text` gives plain text:

```
[00:01] Agent: Hello, Smile Dental. This call is answered by an AI assistant.
[00:05] Caller: I'd like a cleaning tomorrow morning.
```

## Phone numbers and inbound routing

Numbers belong to a SIP trunk you bring ([ADR-0008](adr/0008-telephony-byo-sip-trunk.md)); for
development, a free softphone against the local SIP bridge is enough
([ADR-0016](adr/0016-pluggable-providers-zero-cost-dev.md)).

```sh
# a trunk that accepts calls from your provider's addresses
curl -X POST localhost:8088/v1/sip-trunks -H 'content-type: application/json'   -d '{"name": "main", "direction": "inbound", "allowed_addresses": ["203.0.113.0/24"]}'

# a number on it, answered by an agent (latest version unless pinned)
curl -X POST localhost:8088/v1/phone-numbers -H 'content-type: application/json'   -d '{"e164": "+914842000123", "sip_trunk_id": "'$TRUNK_ID'", "agent_id": "'$AGENT_ID'"}'
```

**LiveKit sync.** Each inbound trunk becomes one LiveKit inbound trunk (its numbers, allowed
addresses and optional digest auth) and one dispatch rule that puts every call in its own
`call-*` room and dispatches the `ringbridge` agent worker into it. Creating, renaming or deleting
trunks and adding, moving or removing numbers updates LiveKit straight away.

- A LiveKit failure never loses your change: the trunk shows `sync_status: error` with the reason,
  and `POST /v1/sip-trunks/{id}/sync` retries. Objects deleted in LiveKit by hand are recreated.
- **The server keeps LiveKit in step by itself.** At start and every
  `RINGBRIDGE_SIP_RECONCILE_INTERVAL_S` (default 300; 0 turns it off) it re-syncs every inbound
  trunk. That recreates whatever LiveKit lost, for example after Redis was restarted without
  persistence. It also deletes trunks and rules that Ringbridge created (marked with
  `ringbridge_trunk_id` in their metadata) but that are no longer current. Nothing else in LiveKit
  is touched. A Postgres advisory lock lets only one server instance do this at a time. Drift is
  logged as a warning. `POST /v1/sip-trunks/reconcile` runs it now and returns what it fixed.
- LiveKit refuses an inbound trunk that has no numbers, no `allowed_addresses` and no auth, so
  an open trunk stays in `sync_status: error` until its first number is added.
- `auth_password` is passed to LiveKit and never stored or returned.
- A trunk with neither `allowed_addresses` nor auth answers anyone who can reach the SIP port;
  responses carry a warning until you set one.
- Outbound trunks are stored now and wired up with outbound calling.

**Routing.** When a call arrives, the worker asks
`POST /internal/calls/inbound {"livekit_room", "to_number", "from_number"}` and gets back:

| `action` | When | The worker |
|---|---|---|
| `answer` | The number is bound to an agent with a published version | Runs `agent.spec` (the pinned version, or the latest) |
| `reject` | `reason` is `unknown_number`, `number_not_bound` or `no_published_version` | Hangs up without speaking. The call is recorded as `failed` with that reason |

The decision is stored on the call, so asking again for the same room returns the same answer.
Rebinding or pinning a number (`PATCH /v1/phone-numbers/{id}` with `agent_id` or
`pinned_version`) applies to the next call; nothing restarts. Each number's current route is shown
in `GET /v1/phone-numbers`. An answered route also names the LiveKit outbound trunk and caller
ID that a warm transfer dials through (`transfer`), when the number's trunk can place calls. `caller.contact` is always `null` until contacts arrive (#35).

## The outbox: side effects after a call

Anything that changes another system after the fact (a webhook, a CRM update, a message to
the caller) goes through the **outbox** (ADR-0010), so it happens once in effect: never lost
when something crashes, never done twice when something retries.

- **Written with the fact.** A producer writes the outbox row in the same transaction as what
  it's about (a call ending, a post-call outcome), so both are stored or neither is. Each row
  has an `idem_key` that names the effect; writing the same effect twice is a no-op.
- **Delivered by kind.** `connector: webhook` rows are signed POSTs ([webhooks.md](webhooks.md)).
  `connector: connector` rows call the agent's own connector: `crm.upsert_contact`,
  `crm.log_call` or `messaging.send` (`outbox.enqueue_connector_call`; mid-call tools such as
  booking stay synchronous). The connector is built from the agent version the row names.
- **Crash-safe.** The dispatcher claims one row at a time with a lease (the delivery timeout plus
  30 s) and commits the claim before sending. If it dies mid-send, the row comes back when the
  lease ends and is sent again with the same key: webhook receivers get it as the
  `idempotency-key` header, and connectors must return the first result for a key they've seen.
  A slow run whose lease ran out can't overwrite the result of the run that took over. Several
  dispatchers can run at once (`FOR UPDATE SKIP LOCKED`).
- **Retries and dead letters.** A failure that can pass (a timeout, HTTP 5xx, a connector's
  `UnavailableError`) is retried with exponential backoff and jitter; one that can't (a refused
  destination, `InvalidRequestError`, `AuthError`) is dead-lettered at once, as is a row out of
  attempts. `GET /v1/outbox?status=dead` or `ringbridge outbox list --dead` shows them, with
  `last_error`; `POST /v1/outbox/replay` or `ringbridge outbox replay [IDS...]` sends them again.
  Payloads aren't returned by the API: they can hold contact details and message bodies. A
  delivered row keeps `result`, what the destination answered: a webhook's HTTP status, or a
  message's provider id and status.

The tests include the chaos cases: the dispatcher killed after the provider acted, the provider
dropping the connection after acting, a dispatcher outliving its lease, and two dispatchers at
once. In each, every effect happens exactly once.

## Outgoing webhooks

Signed webhooks notify your own systems about `call.started`, `call.ended`, `call.analyzed` and
`booking.created` events. Register endpoints under `/v1/webhook-endpoints` (URL, write-only
signing secret, event subscriptions); deliveries are written to the **outbox** in the same
transaction as the event itself and POSTed by the dispatcher with exponential-backoff retries
(see [the outbox](#the-outbox-side-effects-after-a-call)).
`call.started` and `call.ended` fire from worker event ingestion (and from LiveKit closing a
call), `booking.created` from a `calendar.book` result that carries a connector's appointment,
and `call.analyzed` from the post-call outcome (`enqueue_call_analyzed`). Deliveries to
loopback, private and other non-public addresses are refused. Signing, headers, retry policy and a
receiver verification snippet: [webhooks.md](webhooks.md).

## Worker authentication

Agent workers hold the shared `RINGBRIDGE_WORKER_TOKEN` and exchange it for a short-lived token:

```sh
curl -X POST localhost:8088/internal/auth/token -H "authorization: Bearer $RINGBRIDGE_WORKER_TOKEN"
# {"token": "eyJ...", "token_type": "Bearer", "expires_at": 1764151200}
```

Every other `/internal` route accepts only that token (HS256, signed with a key derived from the
secret, 15 minutes by default), never the shared secret itself. Without the setting, `/internal`
answers 503.

## Data model

| Table | Notes |
|---|---|
| `projects` | Tenant boundary. One `default` project exists until multi-tenancy (#46) |
| `agents` | Unique `(project_id, name)`; name is a lowercase slug |
| `agent_versions` | Immutable: a trigger rejects every `UPDATE` |
| `sip_trunks` | `direction` is `inbound`, `outbound` or `both`; LiveKit trunk and dispatch rule ids and `sync_status` |
| `phone_numbers` | E.164 only, globally unique. Routes to an agent, optionally pinned to one version |
| `calls` | `direction` (`inbound`, `outbound`, `web`) and `status` checked by constraints; one call per LiveKit room |
| `call_events` | Append-only (`UPDATE` rejected); unique `(call_id, event_id)` makes ingestion idempotent |
| `webhook_endpoints` | Delivery URL, write-only signing secret and event subscriptions per destination |
| `post_call_runs` | One per ended call: `status` (`pending`, `done`, `failed`, `skipped`), the validated `outcome` or the `problems`, attempts and `next_attempt_at` (also the lease) |
| `callbacks` | One per call whose transfer nobody took: `reason`, `status` (`open`, `done`), name, number and message ([handoff.md](handoff.md)) |
| `outbox` | One row per side effect: a webhook delivery (envelope, snapshotted URL and secret) or a connector call (agent version and arguments); `idem_key`, attempts, `next_attempt_at` (also the claim's lease), dead-lettered after the attempt limit |

Every tenant table has `project_id`. Row-level security on it arrives with #46; until then all
requests act on the default project.

## Migrations

Migrations live in `packages/ringbridge-server/src/ringbridge_server/migrations/` and ship
inside the package, so no `alembic.ini` is needed.

```sh
uv run poe revision "add contacts"            # autogenerate from the models, then review it
uv run python -m ringbridge_server downgrade -1
```

A test compares the models with the migrated database and fails if a model changed without a
migration. Migrations never import from `models.py`, because a migration must not change when the
models do later.

## Tests

Integration tests (`pytest -m integration`) create a throwaway `ringbridge_test` database on the
dev stack's Postgres. They skip when Postgres is down. CI runs them against a Postgres service
with `RINGBRIDGE_REQUIRE_DB=1`, which turns a missing database into a failure.
