# Outgoing webhooks

Ringbridge can POST events to your server as they happen, so your CRM, booking system or
internal tools can react without polling the API. Events are signed with HMAC-SHA256 and
delivered through the transactional outbox ([ADR-0010](adr/0010-outbox-for-side-effects.md)):
the event and its deliveries are written in the same database transaction as the fact that
caused them, then sent at-least-once with retries.

## Events

Every delivery body is a JSON envelope:

```json
{
  "id": "evt_9f2c1c0a8b4d4e5f9a0b1c2d3e4f5a6b",
  "type": "call.ended",
  "project_id": "00000000-0000-0000-0000-000000000001",
  "call_id": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
  "created_at": "2026-12-12T10:01:00Z",
  "data": { "... event specific fields ..." }
}
```

| Type | When | `data` fields |
|---|---|---|
| `call.started` | The callee answered and the agent is on the line | `call_id`, `direction`, `status`, `from_number`, `to_number`, `livekit_room`, `trace_id`, `agent_version_id`, `phone_number_id`, timestamps, `end_reason` |
| `call.ended` | The call finished (hangup, no answer, failure, or a LiveKit room closing) | The `call.started` fields plus `reason` |
| `call.analyzed` | Post-call extraction wrote the call's outcome | `call_id`, `analysis` (the extracted fields, e.g. `outcome` and `summary`) |
| `callback.requested` | A call ended after a transfer nobody took: someone should ring the caller back ([handoff](handoff.md)) | `call_id`, `reason` (`no_answer`, `declined`, `failed`, `after_hours`), `name`, `callback_number`, `message`, `from_number`, `to_number` |
| `booking.created` | A connector booked an appointment during a call | `call_id`, `tool_call_id`, `tool_name`, `booking` (the appointment: `id`, `start`, `end`, `attendee`, `service`, `notes`, `status`) |

`call.analyzed` is sent once a call's outcome passes validation ([post-call.md](post-call.md)),
in the same transaction that stores it. A call whose outcome failed validation sends none.

`booking.created` fires only for a booking a connector actually made: a `calendar.book` tool
result that carries the appointment. A book tool with no connector answers the caller that it
can't book yet, and that sends nothing.

## Register an endpoint

```sh
curl -X POST localhost:8088/v1/webhook-endpoints -H 'content-type: application/json' \
  -d '{"url": "https://your-app.example/ringbridge/webhooks", "secret": "pick-a-long-random-secret", "events": ["call.ended", "booking.created"]}'
```

| Field | Meaning |
|---|---|
| `url` | Where deliveries are POSTed. Must be `http` or `https` |
| `secret` | HMAC signing secret, at least 8 characters. Write-only: accepted here, never returned by any endpoint |
| `events` | Event types to receive. Omit or pass `[]` to receive all of them |
| `enabled` | Set `false` to pause an endpoint without deleting it |

`GET /v1/webhook-endpoints`, `GET /v1/webhook-endpoints/{id}`,
`PATCH /v1/webhook-endpoints/{id}` (url, secret, events, enabled) and
`DELETE /v1/webhook-endpoints/{id}` manage endpoints. Deleting one does not cancel deliveries
already queued for it: each outbox row snapshots the URL and secret at enqueue time, so rotate
a secret only after pending deliveries have arrived or dead-lettered, or your receiver must
accept the old secret until then.

## Destinations

Endpoint URLs come from API callers, so the control plane refuses to deliver to addresses that
are not publicly routable: loopback, private ranges, link-local (including cloud metadata at
`169.254.169.254`), shared/CGNAT, reserved and multicast addresses, IPv4 and IPv6.

- `localhost` and non-public IP literals are rejected when an endpoint is registered or
  updated (`422`).
- Host names are checked on every delivery, against every address they resolve to, and the
  connection goes to the address that was checked, so DNS rebinding cannot slip through. A
  refused delivery is dead-lettered at once with `last_error` starting `blocked destination:`.
- Redirects are never followed (a `3xx` is a failed attempt), and proxy settings from the
  environment are ignored.

To send webhooks to a receiver on your own machine during development, set
`RINGBRIDGE_WEBHOOK_ALLOW_PRIVATE=true`. Leave it off anywhere else.

## Delivery and retries

Each attempt is a `POST` with the envelope as the raw JSON body and these headers:

| Header | Meaning |
|---|---|
| `ringbridge-signature` | `t=<unix seconds>,v1=<hex HMAC-SHA256>` (see Signing) |
| `ringbridge-event` | The event `type` |
| `ringbridge-event-id` | The envelope `id` |
| `idempotency-key` | Stable per endpoint and event; identical across retries of one delivery |

Delivery is at-least-once, and retries may arrive out of order relative to other events, so:

- Answer `2xx` quickly. Any other status, or a connection error, schedules a retry.
- Deduplicate on the envelope `id` (or the `idempotency-key` header).
- Do not assume events arrive in the order they happened once a retry is involved.

Retries back off exponentially: about 30 s, 60 s, 120 s and so on (capped at 1 hour), with
jitter (each wait is between half and all of that), for 5 attempts in total. After that the
outbox row is dead-lettered (`status: dead`, with `attempts` and `last_error`). See dead rows
with `ringbridge outbox list --dead`, and send them again with `ringbridge outbox replay`: a
replay keeps the envelope `id` and idempotency key. The dispatcher polls every 5 seconds by
default; see the `RINGBRIDGE_OUTBOX_*` settings in [control-plane.md](control-plane.md) (the
older `RINGBRIDGE_WEBHOOK_*` names still work).

## Signing

The signed payload is `"{timestamp}."` followed by the raw request body, exactly as sent.
The header value is `t={timestamp},v1={hex digest}`, where the digest is HMAC-SHA256 with your
endpoint secret. A signature whose timestamp is more than 300 seconds from your clock is
refused, which bounds how long a captured request stays replayable.

Verify against the **raw body bytes, before parsing JSON**. Re-serialising a parsed body
changes whitespace and key order and will fail the check; a framework middleware that consumes
the body first will do the same.

### Verification snippet

```python
import hashlib
import hmac
import json
import time

from fastapi import FastAPI, HTTPException, Request

SECRET = "pick-a-long-random-secret"  # the secret you registered, from your own config
TOLERANCE_S = 300
seen_event_ids: set[str] = set()

app = FastAPI()


@app.post("/ringbridge/webhooks")
async def ringbridge_webhook(request: Request) -> dict[str, bool]:
    body = await request.body()  # raw bytes, before any JSON parsing
    header = request.headers.get("ringbridge-signature", "")
    try:
        parts = dict(part.split("=", 1) for part in header.split(","))
        timestamp = int(parts["t"])
        digest = parts["v1"]
    except (KeyError, ValueError):
        raise HTTPException(401, "bad signature") from None
    if abs(int(time.time()) - timestamp) > TOLERANCE_S:
        raise HTTPException(401, "stale signature")
    expected = hmac.new(
        SECRET.encode(), f"{timestamp}.".encode() + body, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, digest):
        raise HTTPException(401, "bad signature")

    event = json.loads(body)
    if event["id"] in seen_event_ids:  # a retry of a delivery you already handled
        return {"ok": True}
    seen_event_ids.add(event["id"])

    if event["type"] == "booking.created":
        booking = event["data"]["booking"]
        print("booked:", booking)
    elif event["type"] == "call.ended":
        print("call ended:", event["data"]["status"], event["data"]["reason"])
    return {"ok": True}
```

If you already depend on Ringbridge packages, `ringbridge_core.webhooks.verify(secret, header,
body)` performs the same check, including the timestamp tolerance.
