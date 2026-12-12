"""The contract every connector must pass (ADR-0007). Needs `ringbridge-connectors[testing]`.

Subclass a contract in your package's tests and provide its fixtures:

    from ringbridge_connectors.testing import CalendarContract

    class TestMyCalendar(CalendarContract):
        @pytest.fixture
        def calendar(self):
            return MyCalendar(...)          # a sandbox account, or a local fake of the API

        @pytest.fixture
        def window(self):
            return (start, end)             # a span with at least 4 free slots

pytest then runs every test below against your connector. Tests use fresh random phone numbers
and emails, so they don't collide with data already in a sandbox.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

import pytest

from ringbridge_core.connectors import (
    PROTOCOLS,
    Attendee,
    AvailabilityQuery,
    BookingRequest,
    CalendarProvider,
    CallNote,
    Channel,
    ConflictError,
    ContactInput,
    CRMProvider,
    InvalidRequestError,
    Message,
    MessagingProvider,
    NotFoundError,
    TimeSlot,
)

ALL_CHANNELS: tuple[Channel, ...] = ("sms", "email", "whatsapp")


def random_phone() -> str:
    """A fresh number in the +1 555 fictional range."""
    return f"+1555{secrets.randbelow(10**7):07d}"


def spaced(phone: str) -> str:
    """The same number as people write it: `+1 555 0123 456`."""
    return f"{phone[:2]} {phone[2:5]} {phone[5:9]} {phone[9:]}"


def key() -> str:
    return secrets.token_hex(8)


@pytest.mark.anyio
class CalendarContract:
    duration_min = 30

    @pytest.fixture
    def calendar(self) -> CalendarProvider:
        raise NotImplementedError("provide a `calendar` fixture")

    @pytest.fixture
    def window(self) -> tuple[datetime, datetime]:
        raise NotImplementedError("provide a `window` fixture: (start, end) with free slots")

    async def slots(
        self, calendar: CalendarProvider, window: tuple[datetime, datetime]
    ) -> list[TimeSlot]:
        query = AvailabilityQuery(start=window[0], end=window[1], duration_min=self.duration_min)
        found = await calendar.availability(query)
        assert len(found) >= 4, "the window needs at least 4 free slots for the contract tests"
        return found

    def booking(self, slot: TimeSlot, phone: str | None = None) -> BookingRequest:
        who = Attendee(name="Contract Test", phone=phone or random_phone())
        return BookingRequest(start=slot.start, duration_min=self.duration_min, attendee=who)

    async def test_is_a_calendar_provider(self, calendar: CalendarProvider) -> None:
        assert isinstance(calendar, PROTOCOLS["calendar"])

    async def test_slots_are_free_ordered_and_inside_the_window(
        self, calendar: CalendarProvider, window: tuple[datetime, datetime]
    ) -> None:
        found = await self.slots(calendar, window)
        assert found == sorted(found, key=lambda s: s.start)
        for s in found:
            assert window[0] <= s.start
            assert s.end <= window[1]
            assert s.duration == timedelta(minutes=self.duration_min)
            assert s.start.tzinfo is not None

    async def test_limit_is_respected(
        self, calendar: CalendarProvider, window: tuple[datetime, datetime]
    ) -> None:
        query = AvailabilityQuery(
            start=window[0], end=window[1], duration_min=self.duration_min, limit=2
        )
        assert len(await calendar.availability(query)) <= 2

    async def test_booking_takes_the_slot(
        self, calendar: CalendarProvider, window: tuple[datetime, datetime]
    ) -> None:
        slot = (await self.slots(calendar, window))[0]
        appt = await calendar.book(self.booking(slot), idem_key=key())
        assert appt.status == "booked"
        assert (appt.start, appt.end) == (slot.start, slot.end)
        assert slot not in await self.slots(calendar, window)

    async def test_booking_twice_with_one_key_books_once(
        self, calendar: CalendarProvider, window: tuple[datetime, datetime]
    ) -> None:
        slot, phone, k = (await self.slots(calendar, window))[0], random_phone(), key()
        first = await calendar.book(self.booking(slot, phone), idem_key=k)
        again = await calendar.book(self.booking(slot, phone), idem_key=k)
        assert again.id == first.id
        assert [a.id for a in await calendar.find_appointments(phone=phone)] == [first.id]

    async def test_a_taken_slot_conflicts(
        self, calendar: CalendarProvider, window: tuple[datetime, datetime]
    ) -> None:
        slot = (await self.slots(calendar, window))[0]
        await calendar.book(self.booking(slot), idem_key=key())
        with pytest.raises(ConflictError):
            await calendar.book(self.booking(slot), idem_key=key())

    async def test_find_by_phone_in_any_format(
        self, calendar: CalendarProvider, window: tuple[datetime, datetime]
    ) -> None:
        slots, phone = await self.slots(calendar, window), random_phone()
        later = await calendar.book(self.booking(slots[2], phone), idem_key=key())
        earlier = await calendar.book(self.booking(slots[0], phone), idem_key=key())
        found = await calendar.find_appointments(phone=spaced(phone))
        assert [a.id for a in found] == [earlier.id, later.id]
        assert await calendar.find_appointments(phone=random_phone()) == []
        after = await calendar.find_appointments(phone=phone, after=slots[1].start)
        assert [a.id for a in after] == [later.id]

    async def test_reschedule_moves_it_and_frees_the_old_slot(
        self, calendar: CalendarProvider, window: tuple[datetime, datetime]
    ) -> None:
        slots, k = await self.slots(calendar, window), key()
        appt = await calendar.book(self.booking(slots[0]), idem_key=key())
        moved = await calendar.reschedule(appt.id, slots[2].start, idem_key=k)
        assert moved.id == appt.id
        assert (moved.start, moved.end) == (slots[2].start, slots[2].end)
        again = await calendar.reschedule(appt.id, slots[2].start, idem_key=k)
        assert again.start == moved.start
        free = await self.slots(calendar, window)
        assert slots[0] in free
        assert slots[2] not in free

    async def test_reschedule_into_a_taken_slot_conflicts(
        self, calendar: CalendarProvider, window: tuple[datetime, datetime]
    ) -> None:
        slots = await self.slots(calendar, window)
        mine = await calendar.book(self.booking(slots[0]), idem_key=key())
        await calendar.book(self.booking(slots[1]), idem_key=key())
        with pytest.raises(ConflictError):
            await calendar.reschedule(mine.id, slots[1].start, idem_key=key())

    async def test_cancel_frees_the_slot_once(
        self, calendar: CalendarProvider, window: tuple[datetime, datetime]
    ) -> None:
        slot, phone, k = (await self.slots(calendar, window))[0], random_phone(), key()
        appt = await calendar.book(self.booking(slot, phone), idem_key=key())
        cancelled = await calendar.cancel(appt.id, idem_key=k)
        assert cancelled.status == "cancelled"
        assert (await calendar.cancel(appt.id, idem_key=k)).status == "cancelled"
        assert slot in await self.slots(calendar, window)
        assert await calendar.find_appointments(phone=phone) == []

    async def test_unknown_appointments_are_not_found(
        self, calendar: CalendarProvider, window: tuple[datetime, datetime]
    ) -> None:
        slot = (await self.slots(calendar, window))[0]
        with pytest.raises(NotFoundError):
            await calendar.cancel("no-such-appointment", idem_key=key())
        with pytest.raises(NotFoundError):
            await calendar.reschedule("no-such-appointment", slot.start, idem_key=key())


@pytest.mark.anyio
class CRMContract:
    @pytest.fixture
    def crm(self) -> CRMProvider:
        raise NotImplementedError("provide a `crm` fixture")

    def note(self) -> CallNote:
        return CallNote(
            summary="Booked a cleaning.", outcome="booked", occurred_at=datetime.now(UTC)
        )

    async def test_is_a_crm_provider(self, crm: CRMProvider) -> None:
        assert isinstance(crm, PROTOCOLS["crm"])

    async def test_a_new_contact_is_found_by_phone_or_email(self, crm: CRMProvider) -> None:
        phone, email = random_phone(), f"contract-{key()}@example.com"
        made = await crm.upsert_contact(
            ContactInput(name="Contract Test", phone=phone, email=email), idem_key=key()
        )
        assert made.id
        by_phone = await crm.find_contact(phone=spaced(phone))
        by_email = await crm.find_contact(email=email.upper())
        assert by_phone is not None
        assert by_phone.id == made.id
        assert by_email is not None
        assert by_email.id == made.id
        assert await crm.find_contact(phone=random_phone()) is None

    async def test_upsert_with_one_key_creates_once(self, crm: CRMProvider) -> None:
        contact, k = ContactInput(name="Once", phone=random_phone()), key()
        first = await crm.upsert_contact(contact, idem_key=k)
        assert (await crm.upsert_contact(contact, idem_key=k)).id == first.id

    async def test_upsert_updates_the_same_person(self, crm: CRMProvider) -> None:
        phone = random_phone()
        first = await crm.upsert_contact(ContactInput(phone=phone), idem_key=key())
        named = await crm.upsert_contact(ContactInput(name="Asha", phone=phone), idem_key=key())
        assert named.id == first.id
        assert named.name == "Asha"

    async def test_log_call_once_per_key(self, crm: CRMProvider) -> None:
        contact = await crm.upsert_contact(ContactInput(phone=random_phone()), idem_key=key())
        k = key()
        activity = await crm.log_call(contact.id, self.note(), idem_key=k)
        assert activity
        assert await crm.log_call(contact.id, self.note(), idem_key=k) == activity

    async def test_logging_to_an_unknown_contact_is_not_found(self, crm: CRMProvider) -> None:
        with pytest.raises(NotFoundError):
            await crm.log_call("no-such-contact", self.note(), idem_key=key())


@pytest.mark.anyio
class MessagingContract:
    @pytest.fixture
    def messaging(self) -> MessagingProvider:
        raise NotImplementedError("provide a `messaging` fixture")

    def recipient(self, channel: Channel) -> str:
        """Where test messages go. Override to point at your sandbox's test numbers."""
        return "contract-test@example.com" if channel == "email" else "+15550100123"

    def message(self, channel: Channel) -> Message:
        subject = "Contract test" if channel == "email" else None
        return Message(channel=channel, to=self.recipient(channel), body="Hello", subject=subject)

    async def test_is_a_messaging_provider(self, messaging: MessagingProvider) -> None:
        assert isinstance(messaging, PROTOCOLS["messaging"])
        assert messaging.channels

    async def test_sends_on_every_channel_it_supports(self, messaging: MessagingProvider) -> None:
        for channel in sorted(messaging.channels):
            result = await messaging.send(self.message(channel), idem_key=key())
            assert result.id
            assert result.status in ("sent", "queued")

    async def test_one_key_sends_once(self, messaging: MessagingProvider) -> None:
        channel, k = sorted(messaging.channels)[0], key()
        first = await messaging.send(self.message(channel), idem_key=k)
        assert (await messaging.send(self.message(channel), idem_key=k)).id == first.id

    async def test_unsupported_channels_and_bad_recipients_are_refused(
        self, messaging: MessagingProvider
    ) -> None:
        for channel in ALL_CHANNELS:
            if channel not in messaging.channels:
                with pytest.raises(InvalidRequestError):
                    await messaging.send(self.message(channel), idem_key=key())
        channel = sorted(messaging.channels)[0]
        bad = Message(channel=channel, to="nobody", body="Hello")
        with pytest.raises(InvalidRequestError):
            await messaging.send(bad, idem_key=key())
