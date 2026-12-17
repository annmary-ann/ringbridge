# Messaging: follow-ups after a call

When a call ends and its outcome is known ([post-call.md](post-call.md)), the agent's
`post_call.follow_ups` decide what to send: a booking confirmation on WhatsApp, a reminder by
SMS, a summary by email. Messages go through the outbox ([control-plane.md](control-plane.md#the-outbox-side-effects-after-a-call)),
so each is sent once in effect, retried when a provider is down, and never lost in a crash.

Nothing here needs a paid account to develop or test: email goes to **Mailpit** in the dev stack,
and SMS goes to any HTTP endpoint, including a fake one. In production you bring your own email
and SMS providers.

## Rules

```yaml
post_call:
  extract:
    outcome: { type: enum, values: [booked, rescheduled, no_answer, ...] }
  follow_ups:
    - when: outcome == 'booked'
      send: { channel: whatsapp, template: booking-confirmation, fallback: sms }
    - when: outcome == 'booked' and not urgent
      send: { channel: email, template: booking-confirmation }
```

`when` is a condition over the extracted fields plus `attempt`, `direction` and `duration_s`:
`==`, `!=`, `<`, `<=`, `>`, `>=`, `in`, `not in`, `is`, `and`, `or`, `not`, text in quotes,
numbers, `true`, `false` and `none`. Nothing else (no function calls, attributes or arithmetic),
so a spec can't run code. A field the extraction left `null` compares as `none`.

Every matching rule sends one message. **Fallback:** the `fallback` channel is used instead when
the first one can't be:
- the messaging connector doesn't send on it;
- the template has no text for it;
- there is no address. Email needs one from the booking or the CRM contact; a phone message
  goes to the number given for the booking, else the caller's number.

A message that fails later, at the provider, is retried and then dead-lettered like any outbox
row. It isn't moved to the fallback channel.

`schedule_call` rules are recorded as not supported yet: calling back arrives with outbound
campaigns (M3).

## Templates

```yaml
templates:
  booking-confirmation:
    en-IN:
      whatsapp: "Hi {caller_name}, you're booked for {appointment}."
      sms: "Smile Dental: you're booked for {appointment}."
      email:
        subject: "Your appointment, {appointment}"
        body: |
          Hi {caller_name},
          See you on {appointment_date} at {appointment_time}.
    hi-IN:
      whatsapp: "Namaste {caller_name}, aapka appointment {appointment} ko hai."
```

Templates are keyed by name, then locale, then channel. The locale is the one the caller spoke
when the template has it, else the agent's default. Email needs a `subject`; other channels have
none. `{{` and `}}` are literal braces.

| Variable | |
|---|---|
| Every `post_call.extract` field | As extracted; empty when `null`, `yes`/`no` for booleans |
| `caller_name`, `caller_email`, `caller_phone` | From the booking's attendee, else the CRM contact the agent looked up, else (phone) the caller ID |
| `appointment` | `Tue 5 Jan, 10:00 AM`, in `spec.business.timezone` |
| `appointment_date`, `appointment_time` | `Tue 5 Jan` and `10:00 AM` |
| `service` | The booked service |
| `direction` | `inbound` or `outbound` |

The appointment is the last one `calendar.book` or `calendar.reschedule` succeeded with on the call.
Publishing fails on an unknown variable, a missing subject, a missing template, or a template
with no text for the rule's channels in the default locale.

## Connectors

`connectors.messaging` names one connector, or one per channel:

```yaml
connectors:
  messaging:
    email: { provider: smtp, options: {...} }
    sms:   { provider: http, options: {...} }
```

### `smtp`: email

Any SMTP server: Gmail or Google Workspace (an app password), Zoho, Amazon SES, Brevo, Mailgun,
your own.

| Option | |
|---|---|
| `host` *(required)* | e.g. `smtp.gmail.com`; `mailpit` or `localhost` in development |
| `from` *(required)* | `Smile Dental <frontdesk@example.com>` |
| `security` | `starttls` (default, port 587), `ssl` (465) or `none` (Mailpit, 1025) |
| `port` | Defaults by `security` |
| `username_env`, `password_env` | Environment variables holding the login |
| `reply_to`, `timeout_s` | |

Development: `uv run poe up` starts Mailpit, which catches every message. Read them at
http://localhost:8025.

```yaml
email: { provider: smtp, options: { host: localhost, port: 1025, security: none, from: "Smile Dental <desk@smile.example>" } }
```

SMTP has no idempotency keys. Each message's `Message-ID` is derived from its key, and a key
already sent by the process is answered from memory. A crash after the server accepted a
message but before the outbox recorded it can still send it twice.

### `http`: SMS or WhatsApp through any provider's API

One connector for every SMS provider: the spec says where to post and what to send.

| Option | |
|---|---|
| `url` *(required)* | The API endpoint |
| `channels` | `[sms]` (default), `[whatsapp]` or both |
| `encoding` | `json` (default) or `form` |
| `body` | The request body; nested objects and lists allowed. Default `{ to: "{to}", body: "{body}" }` |
| `headers` | Extra headers |
| `auth` | `{ type: bearer, token_env }`, `{ type: basic, username_env, password_env }` or `{ type: header, name, value_env }` |
| `idem_header` | Header that carries the idempotency key, if the provider supports one |
| `id_field`, `status_field` | Where the provider's message id and status are in its answer (dotted, e.g. `data.messages.0.id`) |
| `method`, `timeout_s` | `POST` (default) or `PUT`; seconds |

Placeholders in `url`, `headers` and `body`: `{to}` (E.164), `{to_digits}` (without `+`), `{body}`,
`{subject}`, `{channel}`, `{idem_key}` and `{env:NAME}` for any environment variable.

Answers: 2xx is sent; 401 and 403 are an auth error; 408, 429, 5xx and no answer are retried; any
other 4xx is refused. A status of `failed`, `undelivered` or `rejected` dead-letters the message.

Twilio:

```yaml
sms:
  provider: http
  options:
    url: "https://api.twilio.com/2010-04-01/Accounts/{env:TWILIO_ACCOUNT_SID}/Messages.json"
    encoding: form
    auth: { type: basic, username_env: TWILIO_ACCOUNT_SID, password_env: TWILIO_AUTH_TOKEN }
    body: { To: "{to}", From: "{env:TWILIO_FROM}", Body: "{body}" }
    id_field: sid
    status_field: status
```

Plivo:

```yaml
sms:
  provider: http
  options:
    url: "https://api.plivo.com/v1/Account/{env:PLIVO_AUTH_ID}/Message/"
    auth: { type: basic, username_env: PLIVO_AUTH_ID, password_env: PLIVO_AUTH_TOKEN }
    body: { src: "{env:PLIVO_FROM}", dst: "{to_digits}", text: "{body}" }
    id_field: message_uuid.0
```

These follow each provider's public API documentation and haven't been run against the live
services (that would need paid accounts). Check them against your provider's docs. Indian
gateways (MSG91, Exotel and others) work the same way, usually with DLT template ids in `body`.

## What happened

`GET /v1/calls/{id}/analysis` and `ringbridge calls show` list every rule:
- `queued`, with its channel, locale, recipient and `delivery`: the outbox row's status,
  attempts, last error and `result`, the provider's message id and status;
- `skipped`, and why;
- `not_matched`;
- `not_supported`.

```
follow-ups:
  booking-confirmation by whatsapp to +919800000007: delivered
```

Delivery receipts that a provider reports later, through its own webhook, aren't collected yet.
