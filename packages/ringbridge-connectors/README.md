# ringbridge-connectors

Built-in calendar, CRM and messaging connectors for Ringbridge.

Part of [Ringbridge](https://github.com/annmary-ann/ringbridge). Pre-alpha: APIs will change.

## Cal.com calendar

`CalComCalendar` implements the `CalendarProvider` protocol in `ringbridge-core` against
the Cal.com API v2: availability for an event type, and book / reschedule / cancel, with
API key auth (`Authorization: Bearer cal_...`).

```python
from ringbridge_connectors import CalComCalendar
from ringbridge_core.connectors import Attendee, AvailabilityQuery, BookingRequest, EventTypeRef

cal = CalComCalendar(api_key="cal_...")  # or CalComCalendar.from_env()
slots = await cal.availability(
    AvailabilityQuery(
        event_type=EventTypeRef.by_id("123"), start=..., end=..., time_zone="Asia/Kolkata"
    )
)
booking = await cal.book(
    BookingRequest(
        event_type=EventTypeRef.by_id("123"),
        start=slots[0].start,
        attendee=Attendee(name="Asha Nair", email="asha@example.com", time_zone="Asia/Kolkata"),
    ),
    idem_key="call-42:book",
)  # a replay with this key books nothing new
await cal.reschedule(booking.booking_id, slots[1], idem_key="call-42:move", reason="busy")
await cal.cancel(booking.booking_id, idem_key="call-42:cancel", reason="no longer needed")
```

Notes:

- Create a key in Cal.com under Settings, API Keys (`cal_` test keys, `cal_live_` live ones).
  The server resolves it from the connector install, never from the LLM (ADR-0007); the
  connector also reads `RINGBRIDGE_CALCOM_API_KEY` via `CalComCalendar.from_env()` for
  single-tenant setups.
- Event types can be identified by numeric id (`EventTypeRef.by_id`) or by slug plus
  `username` / `team_slug` (`EventTypeRef.by_slug`).
- Cal.com has no idempotency keys, so the connector deduplicates repeats of the same
  `idem_key` in-process and stamps the key into the booking's Cal.com metadata. See
  `calcom.py` for what that does and does not cover.
- Rescheduling in Cal.com creates a new booking: use the returned `booking_id` afterwards.

Every calendar connector must pass the shared contract suite in
`ringbridge_connectors.testing.check_calendar_contract`; the Cal.com connector's tests run
it against a fake Cal.com. Against a real test account, opt in with
`RINGBRIDGE_CALCOM_LIVE=1`, `RINGBRIDGE_CALCOM_API_KEY` and
`RINGBRIDGE_CALCOM_EVENT_TYPE_ID` set, then run the connectors tests.
