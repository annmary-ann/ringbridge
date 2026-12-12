"""`fake` connectors: in-memory calendar, CRM and messaging with seeded data (ADR-0007).

For tests, simulations and trying an agent before connecting real systems. They follow the
same contract as real connectors (idempotency, conflicts, not-found), so an agent that works
against them behaves the same against Google Calendar or HubSpot.

    connectors:
      calendar:
        provider: fake
        options:
          slot_minutes: 30
          appointments:   # already booked
            - { start: "2027-01-05T10:00:00+05:30", name: Ravi, phone: "+919800000002" }
      crm:
        provider: fake
        options:
          contacts: [{ name: Priya Nair, phone: "+919800000001", email: priya@example.com }]
      messaging: { provider: fake }

The calendar is open during `spec.business.hours`. `fail: true` makes every call raise
`UnavailableError`, to test what the agent says when a system is down.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any, TypeVar

from ringbridge_core.connectors import (
    KINDS,
    Appointment,
    Attendee,
    AvailabilityQuery,
    BookingRequest,
    CallNote,
    Channel,
    ConflictError,
    ConnectorContext,
    ConnectorFactory,
    Contact,
    ContactInput,
    InvalidRequestError,
    Kind,
    Message,
    NotFoundError,
    OpeningHours,
    SendResult,
    TimeSlot,
    UnavailableError,
    e164,
)
from ringbridge_core.connectors.protocols import AnyProvider
from ringbridge_core.spec.models import ConnectorRef

T = TypeVar("T")
CHANNELS: tuple[Channel, ...] = ("sms", "email", "whatsapp")


class _Idempotent:
    """Remembers results by idempotency key, so a repeated request returns the first result."""

    def __init__(self, fail: bool) -> None:
        self.fail = fail
        self._done: dict[tuple[str, str], Any] = {}
        self._ids = itertools.count(1)

    def _check(self) -> None:
        if self.fail:
            raise UnavailableError("the fake connector is set to fail")

    def _next_id(self, prefix: str) -> str:
        return f"{prefix}-{next(self._ids)}"

    def _once(self, op: str, idem_key: str, do: Callable[[], T]) -> T:
        self._check()
        key = (op, idem_key)
        if key not in self._done:
            self._done[key] = do()
        result: T = self._done[key]
        return result

    async def aclose(self) -> None:
        pass


class FakeCalendar(_Idempotent):
    def __init__(
        self,
        hours: OpeningHours,
        now: Callable[[], datetime],
        *,
        slot_minutes: int = 30,
        booked: Iterable[Appointment] = (),
        fail: bool = False,
    ) -> None:
        super().__init__(fail)
        self.hours, self.now, self.slot = hours, now, timedelta(minutes=slot_minutes)
        self.appointments: dict[str, Appointment] = {a.id: a for a in booked}

    def _busy(self, start: datetime, end: datetime, ignore: str | None = None) -> bool:
        return any(
            a.status == "booked" and a.id != ignore and a.start < end and start < a.end
            for a in self.appointments.values()
        )

    def _bookable(self, start: datetime, end: datetime, ignore: str | None = None) -> str | None:
        """Why this time can't be booked, or None if it can."""
        if start < self.now():
            return "that time has already passed"
        if not self.hours.is_open(start, end):
            return "the business is closed then"
        if self._busy(start, end, ignore):
            return "that time is already taken"
        return None

    async def availability(self, query: AvailabilityQuery) -> list[TimeSlot]:
        self._check()
        length = timedelta(minutes=query.duration_min)
        out: list[TimeSlot] = []
        for lo, hi in self.hours.windows(max(query.start, self.now()), query.end):
            # Slots start on a grid (every slot_minutes from local midnight), like a receptionist's.
            lo, hi = lo.astimezone(self.hours.tz), hi.astimezone(self.hours.tz)
            day_start = lo.replace(hour=0, minute=0, second=0, microsecond=0)
            steps = -(-(lo - day_start) // self.slot)  # ceiling division
            start = day_start + steps * self.slot
            while start + length <= hi and len(out) < query.limit:
                if not self._busy(start, start + length):
                    out.append(TimeSlot(start=start, end=start + length))
                start += self.slot
        return out

    async def book(self, request: BookingRequest, *, idem_key: str) -> Appointment:
        def do() -> Appointment:
            if why := self._bookable(request.start, request.end):
                raise ConflictError(why)
            appt = Appointment(
                id=self._next_id("appt"),
                start=request.start,
                end=request.end,
                attendee=request.attendee,
                service=request.service,
                notes=request.notes,
            )
            self.appointments[appt.id] = appt
            return appt

        return self._once("book", idem_key, do)

    async def find_appointments(
        self,
        *,
        phone: str | None = None,
        email: str | None = None,
        after: datetime | None = None,
    ) -> list[Appointment]:
        self._check()
        number = _phone_or_invalid(phone)
        found = [
            a
            for a in self.appointments.values()
            if a.status == "booked"
            and ((number and a.attendee.phone == number) or _same_email(email, a.attendee.email))
            and (after is None or a.start >= after)
        ]
        return sorted(found, key=lambda a: a.start)

    async def reschedule(
        self, appointment_id: str, start: datetime, *, idem_key: str
    ) -> Appointment:
        def do() -> Appointment:
            appt = self._get(appointment_id)
            end = start + (appt.end - appt.start)
            if why := self._bookable(start, end, ignore=appt.id):
                raise ConflictError(why)
            moved = appt.model_copy(update={"start": start, "end": end})
            self.appointments[appt.id] = moved
            return moved

        return self._once(f"reschedule:{appointment_id}", idem_key, do)

    async def cancel(self, appointment_id: str, *, idem_key: str) -> Appointment:
        def do() -> Appointment:
            cancelled = self._get(appointment_id).model_copy(update={"status": "cancelled"})
            self.appointments[appointment_id] = cancelled
            return cancelled

        return self._once(f"cancel:{appointment_id}", idem_key, do)

    def _get(self, appointment_id: str) -> Appointment:
        appt = self.appointments.get(appointment_id)
        if appt is None or appt.status != "booked":
            raise NotFoundError(f"no booked appointment {appointment_id!r}")
        return appt


class FakeCRM(_Idempotent):
    def __init__(self, contacts: Iterable[ContactInput] = (), *, fail: bool = False) -> None:
        super().__init__(fail)
        self.contacts: dict[str, Contact] = {}
        self.activities: dict[str, tuple[str, CallNote]] = {}
        for c in contacts:
            new = Contact(id=self._next_id("contact"), **c.model_dump())
            self.contacts[new.id] = new

    def _find(self, phone: str | None, email: str | None) -> Contact | None:
        number = _phone_or_invalid(phone)
        for c in self.contacts.values():
            if (number and c.phone == number) or _same_email(email, c.email):
                return c
        return None

    async def find_contact(
        self, *, phone: str | None = None, email: str | None = None
    ) -> Contact | None:
        self._check()
        return self._find(phone, email)

    async def upsert_contact(self, contact: ContactInput, *, idem_key: str) -> Contact:
        def do() -> Contact:
            existing = self._find(contact.phone, contact.email)
            if existing is None:
                saved = Contact(id=self._next_id("contact"), **contact.model_dump())
            else:
                changes = contact.model_dump(exclude_none=True)
                saved = existing.model_copy(update=changes)
            self.contacts[saved.id] = saved
            return saved

        return self._once("upsert", idem_key, do)

    async def log_call(self, contact_id: str, note: CallNote, *, idem_key: str) -> str:
        def do() -> str:
            if contact_id not in self.contacts:
                raise NotFoundError(f"no contact {contact_id!r}")
            activity = self._next_id("activity")
            self.activities[activity] = (contact_id, note)
            return activity

        return self._once("log_call", idem_key, do)


class FakeMessaging(_Idempotent):
    def __init__(self, channels: Iterable[Channel] = CHANNELS, *, fail: bool = False) -> None:
        super().__init__(fail)
        self._channels = frozenset(channels)
        self.sent: list[tuple[str, Message]] = []

    @property
    def channels(self) -> frozenset[Channel]:
        return self._channels

    async def send(self, message: Message, *, idem_key: str) -> SendResult:
        def do() -> SendResult:
            check_recipient(message, self._channels)
            result = SendResult(id=self._next_id("msg"), status="sent")
            self.sent.append((result.id, message))
            return result

        return self._once("send", idem_key, do)


def check_recipient(message: Message, channels: frozenset[Channel]) -> None:
    """InvalidRequestError unless the channel is supported and `to` suits it."""
    if message.channel not in channels:
        raise InvalidRequestError(f"this connector can't send {message.channel}")
    if message.channel == "email":
        if "@" not in message.to:
            raise InvalidRequestError(f"{message.to!r} is not an email address")
    else:
        _phone_or_invalid(message.to)


def _phone_or_invalid(raw: str | None) -> str | None:
    if raw is None:
        return None
    try:
        return e164(raw)
    except ValueError as e:
        raise InvalidRequestError(str(e)) from None


def _same_email(a: str | None, b: str | None) -> bool:
    return bool(a and b and a.strip().lower() == b.strip().lower())


# ---------------------------------------------------------------- factory

_PERSON: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "phone": {"type": "string"},
        "email": {"type": "string"},
        "notes": {"type": "string"},
    },
    "additionalProperties": False,
}
_OPTIONS: dict[Kind, dict[str, Any]] = {
    "calendar": {
        "slot_minutes": {"type": "integer", "minimum": 5, "maximum": 120},
        "appointments": {
            "type": "array",
            "description": "Already booked",
            "items": {
                "type": "object",
                "properties": {
                    "start": {"type": "string", "description": "ISO 8601 with offset"},
                    "duration_min": {"type": "integer", "minimum": 5},
                    **_PERSON["properties"],
                    "service": {"type": "string"},
                },
                "required": ["start", "name"],
                "additionalProperties": False,
            },
        },
    },
    "crm": {"contacts": {"type": "array", "items": _PERSON}},
    "messaging": {
        "channels": {
            "type": "array",
            "items": {"enum": list(CHANNELS)},
            "uniqueItems": True,
            "minItems": 1,
        }
    },
}


class Fake(ConnectorFactory):
    id = "fake"
    kinds = frozenset(KINDS)
    description = "In-memory calendar, CRM and messaging with seeded data, for tests and demos"

    def options_schema(self, kind: Kind) -> dict[str, Any]:
        props = _OPTIONS[kind] | {"fail": {"type": "boolean"}}
        return {"type": "object", "properties": props, "additionalProperties": False}

    def create(self, kind: Kind, ref: ConnectorRef, ctx: ConnectorContext) -> AnyProvider:
        o: Mapping[str, Any] = ref.options
        fail = bool(o.get("fail", False))
        if kind == "calendar":
            return FakeCalendar(
                ctx.opening_hours,
                ctx.now,
                slot_minutes=int(o.get("slot_minutes", 30)),
                booked=[_seeded(i, a) for i, a in enumerate(o.get("appointments", []), 1)],
                fail=fail,
            )
        if kind == "crm":
            return FakeCRM([ContactInput(**c) for c in o.get("contacts", [])], fail=fail)
        return FakeMessaging(o.get("channels", CHANNELS), fail=fail)


def _seeded(i: int, a: Mapping[str, Any]) -> Appointment:
    start = datetime.fromisoformat(a["start"])
    return Appointment(
        id=f"seeded-{i}",
        start=start,
        end=start + timedelta(minutes=int(a.get("duration_min", 30))),
        attendee=Attendee(name=a["name"], phone=a.get("phone"), email=a.get("email")),
        service=a.get("service"),
        notes=a.get("notes"),
    )


FAKE = Fake()
