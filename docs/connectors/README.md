# Connectors

Connectors are what an agent's tools act on: a calendar for `calendar.*`, a CRM for
`crm.lookup_contact` and call logging, and messaging for `message.send` and follow-ups
([ADR-0007](../adr/0007-connector-sdk-and-tools.md)). An agent picks them in its spec:

```yaml
spec:
  business: { timezone: Asia/Kolkata, hours: { mon-sat: "09:00-19:00" } }
  connectors:
    calendar: { provider: fake, options: { slot_minutes: 30 } }
    crm: { provider: fake }
    messaging: { provider: fake }
```

Secrets never go in the spec. A connector that needs a key takes the name of an environment
variable in its options and reads the value from the worker's environment.

In a call, the agent's tools act on these connectors with typed arguments and idempotency
keys, and their results are phrased for speech ([agent-worker.md](../agent-worker.md#tools-in-a-call)).
A node that lists a tool whose connector isn't set gets a validation warning, and at call time
the agent tells the caller it can't do that yet rather than pretending it did.

## Available

| Connector | Kinds | Status |
|---|---|---|
| `fake` | calendar, crm, messaging | Built in. In memory with seeded data; for tests, simulations and demos |
| `jsonfile` | crm, messaging | [Example third-party package](../../examples/connectors/ringbridge-connector-jsonfile): contacts in a JSON file, messages written to a JSONL file |
| Google Calendar | calendar | #19 |
| HubSpot | crm | #21 |
| `smtp` | messaging | Built in. Email through any SMTP server; Mailpit in development ([messaging.md](../messaging.md#smtp-email)) |
| `http` | messaging | Built in. SMS or WhatsApp through any provider's HTTP API, described in the spec ([messaging.md](../messaging.md#http-sms-or-whatsapp-through-any-providers-api)) |
| Cal.com | calendar | #20 (help wanted) |

`ringbridge connectors list` shows what is installed where you run it.

## The `fake` connector

| Kind | Options |
|---|---|
| calendar | `slot_minutes` (5–120, default 30); `appointments`: already booked, each `{ start, duration_min, name, phone, email, service }` |
| crm | `contacts`: each `{ name, phone, email, notes }` |
| messaging | `channels`: any of `sms`, `email`, `whatsapp` (default all) |
| all | `fail: true` makes every call raise `UnavailableError`, to test what the agent says when a system is down |

The fake calendar is open during `spec.business.hours` (every day 09:00–17:00 if none are set),
offers slots on a `slot_minutes` grid, never in the past, and refuses double bookings.

## Writing one

See the [authoring guide](authoring.md).
