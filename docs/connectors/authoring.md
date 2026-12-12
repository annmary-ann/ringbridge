# Writing a connector

A connector is an ordinary Python package. It depends on `ringbridge-core`, implements one or
more provider protocols, and registers a factory under the `ringbridge.connectors` entry point.
Ringbridge finds it once it is installed in the same environment as the agent worker: no fork,
no change to core. [ringbridge-connector-jsonfile](../../examples/connectors/ringbridge-connector-jsonfile)
is a complete example in under 200 lines.

## 1. Implement the protocols

`ringbridge_core.connectors` defines three protocols. Implement the ones your system supports:

| Protocol | Methods |
|---|---|
| `CalendarProvider` | `availability(query)`, `book(request, idem_key=)`, `find_appointments(phone=, email=, after=)`, `reschedule(id, start, idem_key=)`, `cancel(id, idem_key=)`, `aclose()` |
| `CRMProvider` | `find_contact(phone=, email=)`, `upsert_contact(contact, idem_key=)`, `log_call(contact_id, note, idem_key=)`, `aclose()` |
| `MessagingProvider` | `channels`, `send(message, idem_key=)`, `aclose()` |

They exchange pydantic models from the same module (`TimeSlot`, `BookingRequest`,
`Appointment`, `Contact`, `Message`, ...). All datetimes are timezone-aware, and phone numbers
are E.164; `e164()` normalises what people and other systems write.

Rules every connector follows (the contract suite checks them):

- **Idempotency.** Every method that changes something takes `idem_key`. The same key again must
  return the first result and not repeat the change: Ringbridge retries after timeouts and
  crashes ([ADR-0010](../adr/0010-outbox-for-side-effects.md)). Pass the key to your API if it
  supports idempotency keys; otherwise remember it yourself.
- **Errors.** Raise the SDK's errors, not your client library's: `InvalidRequestError`,
  `NotFoundError`, `ConflictError` (the slot was taken), `AuthError`, `UnavailableError` (down
  or rate-limited; the only retryable one) and `ConfigError`. The agent turns them into
  something sensible to say, and the outbox uses `retryable` to decide whether to try again.
- **Phone numbers in any format** find the same contact or appointment.
- **Availability** returns only free slots of the requested length inside the window, earliest
  first. Use `ctx.opening_hours` so you only offer times the business is open.

## 2. Wrap it in a factory

```python
from ringbridge_core.connectors import ConnectorContext, ConnectorFactory, Kind
from ringbridge_core.spec.models import ConnectorRef


class Acme(ConnectorFactory):
    id = "acme"  # what specs write: provider: acme
    kinds = frozenset({"calendar"})
    description = "Acme Scheduler"

    def options_schema(self, kind: Kind) -> dict:
        return {
            "type": "object",
            "properties": {
                "account": {"type": "string"},
                "api_key_env": {"type": "string", "default": "ACME_API_KEY"},
            },
            "required": ["account"],
            "additionalProperties": False,
        }

    def create(self, kind: Kind, ref: ConnectorRef, ctx: ConnectorContext):
        from acme_client import Client  # heavy imports here, not at the top

        key = ctx.secret(str(ref.options.get("api_key_env", "ACME_API_KEY")))
        return AcmeCalendar(Client(key), ref.options["account"], ctx.opening_hours)


ACME = Acme()
```

`options_schema` is JSON Schema; specs with unknown or wrong options fail validation with a
readable message before any call is answered. `ConnectorContext` gives you the environment
(`ctx.secret(name)`), the business time zone and opening hours, and a clock (`ctx.now()`) that
tests and simulations can fix. Never read secrets from the spec.

## 3. Register it

```toml
[project.entry-points."ringbridge.connectors"]
acme = "ringbridge_connector_acme:ACME"
```

Name the package `ringbridge-connector-<name>` so people can find it.

## 4. Prove it with the contract suite

```toml
[project.optional-dependencies]
test = ["ringbridge-connectors[testing]"]
```

```python
import pytest
from ringbridge_connectors.testing import CalendarContract


class TestAcme(CalendarContract):
    @pytest.fixture
    def calendar(self):
        return build_acme_against_a_sandbox_account()

    @pytest.fixture
    def window(self):
        return (start, end)  # a span with at least 4 free 30-minute slots
```

`CalendarContract`, `CRMContract` and `MessagingContract` each bring a dozen or so tests
(booking takes the slot, the same key books once, a taken slot conflicts, a phone number in any
format finds the contact, ...). Run them against a sandbox account or a local fake of your
API; they use random fictional numbers, so they don't touch real data.

## 5. Check it is picked up

```sh
pip install ringbridge-connector-acme
ringbridge connectors list
```

Then point a spec at it with `connectors: { calendar: { provider: acme, options: {...} } }`.
