"""The provider protocols a connector implements (ADR-0007).

Every method that changes something takes `idem_key`: calling it again with the same key must
not do it twice, and returns the first result. Ringbridge derives keys from the call and tool
call ids mid-call, and from the outbox row after the call (ADR-0010), so retries are safe.
Connectors whose API has idempotency keys pass them through; others deduplicate themselves.

Raise the errors in `ringbridge_core.connectors.errors`, not the client library's own, so the
agent can tell the caller something useful and the outbox knows whether to retry.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from ringbridge_core.connectors.types import (
    Appointment,
    AvailabilityQuery,
    BookingRequest,
    CallNote,
    Channel,
    Contact,
    ContactInput,
    Message,
    SendResult,
    TimeSlot,
)


@runtime_checkable
class CalendarProvider(Protocol):
    async def availability(self, query: AvailabilityQuery) -> list[TimeSlot]:
        """Free slots of `query.duration_min` inside the window, earliest first."""
        ...

    async def book(self, request: BookingRequest, *, idem_key: str) -> Appointment:
        """Book it, or raise ConflictError if the time is no longer free."""
        ...

    async def find_appointments(
        self,
        *,
        phone: str | None = None,
        email: str | None = None,
        after: datetime | None = None,
    ) -> list[Appointment]:
        """Booked (not cancelled) appointments for this person, earliest first."""
        ...

    async def reschedule(
        self, appointment_id: str, start: datetime, *, idem_key: str
    ) -> Appointment:
        """Move it, keeping its length. NotFoundError if unknown; ConflictError if taken."""
        ...

    async def cancel(self, appointment_id: str, *, idem_key: str) -> Appointment:
        """Cancel it and return it with status `cancelled`. NotFoundError if unknown."""
        ...

    async def aclose(self) -> None: ...


@runtime_checkable
class CRMProvider(Protocol):
    async def find_contact(
        self, *, phone: str | None = None, email: str | None = None
    ) -> Contact | None:
        """The contact with this phone (any formatting) or email, or None."""
        ...

    async def upsert_contact(self, contact: ContactInput, *, idem_key: str) -> Contact:
        """Create it, or update the contact with the same phone or email."""
        ...

    async def log_call(self, contact_id: str, note: CallNote, *, idem_key: str) -> str:
        """Add the call to the contact's timeline; returns the activity id."""
        ...

    async def aclose(self) -> None: ...


@runtime_checkable
class MessagingProvider(Protocol):
    @property
    def channels(self) -> frozenset[Channel]:
        """What it can send. Sending on another channel raises InvalidRequestError."""
        ...

    async def send(self, message: Message, *, idem_key: str) -> SendResult: ...

    async def aclose(self) -> None: ...


AnyProvider = CalendarProvider | CRMProvider | MessagingProvider
