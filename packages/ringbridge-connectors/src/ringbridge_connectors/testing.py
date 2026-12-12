"""The calendar contract: what every calendar connector must pass (ADR-0007).

In a connector package's tests, against a sandbox or a fake Cal.com:

    async def test_contract():
        await check_calendar_contract(provider, event_type=..., attendee=..., ...)

The suite is what issue #20 means by "passes the contract suite": availability returns
aware, ordered slots inside the asked window; booking, rescheduling and cancelling work;
replaying a side effect with the same idempotency key returns the first result instead of
doing the work twice; and an empty idempotency key is rejected rather than silently booked.

The caller picks the times: `book_start` must be a time the provider will accept (inside the
event type's availability), otherwise the failure is the fixture's, not the connector's.
The booking the suite makes is cancelled again at the end, through the rescheduled booking.
"""

from __future__ import annotations

from datetime import datetime

from ringbridge_core.connectors import (
    Attendee,
    AvailabilityQuery,
    BookingRequest,
    CalendarProvider,
    EventTypeRef,
    Slot,
)


class CalendarContractError(AssertionError):
    """A calendar connector breaks the contract; the message says how."""


def _fail(problem: str) -> CalendarContractError:
    return CalendarContractError(f"calendar contract: {problem}")


async def check_calendar_contract(
    provider: CalendarProvider,
    *,
    event_type: EventTypeRef,
    attendee: Attendee,
    window_start: datetime,
    window_end: datetime,
    book_start: datetime,
    reschedule_start: datetime,
    idem_prefix: str = "contract",
) -> None:
    """Run the whole availability -> book -> reschedule -> cancel cycle against `provider`."""
    if not isinstance(provider, CalendarProvider):
        raise _fail(f"{type(provider).__name__} does not implement CalendarProvider")

    slots = await provider.availability(
        AvailabilityQuery(
            event_type=event_type,
            start=window_start,
            end=window_end,
            time_zone=attendee.time_zone,
        )
    )
    if not isinstance(slots, list) or not all(isinstance(s, Slot) for s in slots):
        raise _fail(f"availability returned {type(slots).__name__}, not a list of Slot")
    if [s.start for s in slots] != sorted(s.start for s in slots):
        raise _fail("availability slots are not in start order")
    for slot in slots:
        if slot.start.tzinfo is None:
            raise _fail(f"availability slot {slot.start!r} has no time zone")
        if not (window_start <= slot.start <= window_end):
            raise _fail(f"availability slot {slot.start!r} is outside the asked window")

    request = BookingRequest(event_type=event_type, start=book_start, attendee=attendee)
    rejected = False
    try:
        await provider.book(request, idem_key="")
    except Exception:  # any rejection counts; acceptance is the failure
        rejected = True
    if not rejected:
        raise _fail("book with an empty idem_key was accepted")

    book_key = f"{idem_prefix}:book"
    booking = await provider.book(request, idem_key=book_key)
    if not booking.booking_id:
        raise _fail("book returned a booking with no booking_id")
    if booking.start != book_start:
        raise _fail(f"book returned start {booking.start!r}, asked for {book_start!r}")
    if booking.status not in ("accepted", "pending"):
        raise _fail(f"book returned status {booking.status!r}, expected accepted or pending")

    replayed = await provider.book(request, idem_key=book_key)
    if replayed.booking_id != booking.booking_id:
        raise _fail(
            f"book replayed with the same idem_key created {replayed.booking_id!r}, "
            f"first booking was {booking.booking_id!r}"
        )

    reschedule_key = f"{idem_prefix}:reschedule"
    moved = await provider.reschedule(
        booking.booking_id,
        Slot(start=reschedule_start),
        idem_key=reschedule_key,
        reason="contract test",
    )
    if not moved.booking_id:
        raise _fail("reschedule returned a booking with no booking_id")
    if moved.start != reschedule_start:
        raise _fail(f"reschedule returned start {moved.start!r}, asked for {reschedule_start!r}")

    moved_replay = await provider.reschedule(
        booking.booking_id,
        Slot(start=reschedule_start),
        idem_key=reschedule_key,
        reason="contract test",
    )
    if moved_replay.booking_id != moved.booking_id:
        raise _fail("reschedule replayed with the same idem_key created a second booking")

    cancel_key = f"{idem_prefix}:cancel"
    await provider.cancel(moved.booking_id, idem_key=cancel_key, reason="contract test")
    # A replayed cancel (the outbox retrying after a doubtful failure) must not raise.
    await provider.cancel(moved.booking_id, idem_key=cancel_key, reason="contract test")


__all__ = ["CalendarContractError", "check_calendar_contract"]
