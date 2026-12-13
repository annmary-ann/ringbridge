# ringbridge-connectors

Built-in calendar, CRM and messaging connectors for Ringbridge, and the contract suite every
connector must pass (`ringbridge_connectors.testing`, with the `testing` extra).

Today: `fake`, an in-memory calendar, CRM and messaging with seeded data, and `calcom`, a
Cal.com calendar. See [docs/connectors](../../docs/connectors/README.md) and the
[authoring guide](../../docs/connectors/authoring.md).

Part of [Ringbridge](https://github.com/annmary-ann/ringbridge). Pre-alpha: APIs will change.

## Cal.com calendar

`CalComCalendar` implements the `CalendarProvider` protocol in `ringbridge-core` against
the Cal.com API v2: availability for an event type, and book / reschedule / cancel, with
API key auth (`Authorization: Bearer cal_...`). In a spec:

```yaml
connectors:
  calendar:
    provider: calcom
    options: { event_type_id: "123" }   # or event_type_slug + username/team_slug
```

Or directly in Python:

```python
from ringbridge_connectors import CalComCalendar
from ringbridge_core.connectors import Attendee, AvailabilityQuery, BookingRequest

cal = CalComCalendar(api_key="cal_...", event_type_id="123", timezone="Asia/Kolkata")
slots = await cal.availability(AvailabilityQuery(start=..., end=..., duration_min=30))
appt = await cal.book(
    BookingRequest(
        start=slots[0].start,
        attendee=Attendee(name="Asha Nair", email="asha@example.com", phone="+919876543210"),
    ),
    idem_key="call-42:book",
)  # a replay with this key books nothing new
await cal.reschedule(appt.id, slots[1].start, idem_key="call-42:move")
await cal.cancel(appt.id, idem_key="call-42:cancel")
```

Notes:

- Create a key in Cal.com under Settings, API Keys (`cal_` test keys, `cal_live_` live ones).
  The server resolves it from the connector install, never from the LLM (ADR-0007); the
  connector also reads `RINGBRIDGE_CALCOM_API_KEY` (or the option `api_key_env`) for
  single-tenant setups.
- The event type is connector configuration: a numeric `event_type_id`, or
  `event_type_slug` plus `username` / `team_slug`.
- Cal.com has no idempotency keys, so `book` stamps the `idem_key` into the booking's
  Cal.com metadata and, before booking, looks for a booking around that time carrying the
  same key. A retry after a restart or from another worker returns the first booking
  instead of booking twice.
- Rescheduling in Cal.com creates a new booking: the connector keeps the Ringbridge
  appointment id stable and tracks the new Cal.com uid internally. That record, and the
  deduplication of `reschedule`/`cancel` replays, is in-process only for now, and so is
  `find_appointments` (Cal.com can filter bookings by attendee email but not by phone).
  See `calcom.py`.

The Cal.com connector passes the shared contract suite
(`ringbridge_connectors.testing.CalendarContract`) against a fake Cal.com in its tests.
Against a real test account, opt in with `RINGBRIDGE_CALCOM_LIVE=1`,
`RINGBRIDGE_CALCOM_API_KEY` and `RINGBRIDGE_CALCOM_EVENT_TYPE_ID` set, then run the
connectors tests.
