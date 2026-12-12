"""Connector protocols and the domain types they exchange (ADR-0007).

A connector is a Python package implementing one of these protocols, registered under the
`ringbridge.connectors` entry-point group. Built-ins live in `ringbridge-connectors`; a
third party ships `pip install ringbridge-connector-zoho` without forking.

Every side-effecting method takes an `idem_key`: the caller (the outbox dispatcher, ADR-0010)
chooses it, and a retry with the same key must not create a second booking. Providers that
cannot honour a key natively deduplicate on our side and say so in their docs.
"""

from __future__ import annotations

from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class ConnectorError(Exception):
    """A connector could not complete an operation.

    `status_code` is the provider's HTTP status when it sent one. `retryable` is what the
    outbox dispatcher needs: transient failures (network, 408, 429, 5xx) are worth retrying,
    a 4xx about the request itself is not.
    """

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code

    @property
    def retryable(self) -> bool:
        if self.status_code is None:  # never reached the provider
            return True
        return self.status_code in (408, 429) or self.status_code >= 500


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Attendee(_Model):
    """Who a booking is for. Either an email or a phone number (preferably both)."""

    name: str = Field(min_length=1, max_length=200)
    email: str | None = Field(default=None, max_length=254)
    phone: str | None = Field(
        default=None, max_length=32, description="International format, e.g. +919876543210"
    )
    time_zone: str = Field(default="UTC", max_length=64, description="IANA name, e.g. Asia/Kolkata")
    language: str | None = Field(default=None, max_length=16, examples=["en-IN"])

    @model_validator(mode="after")
    def _reachable(self) -> Attendee:
        if not self.email and not self.phone:
            raise ValueError("attendee needs an email or a phone number")
        return self


class EventTypeRef(_Model):
    """Identifies one event type on a provider, in whichever way that provider accepts.

    Exactly one identification path: a provider `id`, or a `slug` with its owner (`username`
    for a person, `team_slug` for a team). Cal.com accepts both; Google Calendar ids are
    opaque strings, so a slug ref simply will not validate there.
    """

    id: str | None = Field(default=None, max_length=255, description="Provider event type id")
    slug: str | None = Field(default=None, max_length=255)
    username: str | None = Field(default=None, max_length=255)
    team_slug: str | None = Field(default=None, max_length=255)
    organization_slug: str | None = Field(default=None, max_length=255)

    @model_validator(mode="after")
    def _identified(self) -> EventTypeRef:
        if self.id and self.slug:
            raise ValueError("give either an event type id or a slug, not both")
        if self.slug and not (self.username or self.team_slug):
            raise ValueError("a slug needs a username (personal) or team_slug (team)")
        if self.username and self.team_slug:
            raise ValueError("a slug belongs to a username or a team_slug, not both")
        if not self.id and not self.slug:
            raise ValueError("an event type needs an id, or a slug with its owner")
        return self

    @classmethod
    def by_id(cls, event_type_id: str) -> EventTypeRef:
        return cls(id=event_type_id)

    @classmethod
    def by_slug(
        cls,
        slug: str,
        *,
        username: str | None = None,
        team_slug: str | None = None,
        organization_slug: str | None = None,
    ) -> EventTypeRef:
        return cls(
            slug=slug,
            username=username,
            team_slug=team_slug,
            organization_slug=organization_slug,
        )


class Slot(_Model):
    """A bookable start time. `end` is the end of the appointment, when the provider says."""

    start: AwareDatetime
    end: AwareDatetime | None = None

    @model_validator(mode="after")
    def _ordered(self) -> Slot:
        if self.end is not None and self.end <= self.start:
            raise ValueError("slot end must be after its start")
        return self


class AvailabilityQuery(_Model):
    """Free slots for one event type in one window."""

    event_type: EventTypeRef
    start: AwareDatetime
    end: AwareDatetime
    time_zone: str = Field(default="UTC", max_length=64, description="IANA name")
    duration_minutes: int | None = Field(default=None, ge=1, description="Override event length")
    reschedule_booking_id: str | None = Field(
        default=None,
        max_length=255,
        description="Booking being moved; its current time counts as free",
    )

    @model_validator(mode="after")
    def _ordered(self) -> AvailabilityQuery:
        if self.end <= self.start:
            raise ValueError("availability end must be after its start")
        return self


class BookingRequest(_Model):
    """Everything needed to make one booking."""

    event_type: EventTypeRef
    start: AwareDatetime
    attendee: Attendee
    duration_minutes: int | None = Field(default=None, ge=1)
    booking_fields: dict[str, Any] = Field(
        default_factory=dict, description="Answers to the event type's booking questions"
    )
    guests: list[str] = Field(default_factory=list, description="Extra attendee emails")
    metadata: dict[str, str] = Field(default_factory=dict)


BookingStatus = Literal["accepted", "pending", "cancelled", "rejected"]


class Booking(_Model):
    """A booking a provider confirmed (or is holding pending confirmation)."""

    booking_id: str = Field(description="Provider booking id/uid, used to reschedule or cancel")
    event_type_id: str | None = None
    title: str | None = None
    start: AwareDatetime
    end: AwareDatetime | None = None
    # Providers add their own states (Cal.com: awaiting_host); keep the known ones named.
    status: BookingStatus | str = "accepted"
    meeting_url: str | None = Field(
        default=None, description="Join link, when the provider has one"
    )


@runtime_checkable
class CalendarProvider(Protocol):
    """Check availability and book, reschedule or cancel appointments (docs/architecture.md)."""

    async def availability(self, query: AvailabilityQuery) -> list[Slot]: ...

    async def book(self, request: BookingRequest, *, idem_key: str) -> Booking: ...

    async def reschedule(
        self, booking_id: str, slot: Slot, *, idem_key: str, reason: str | None = None
    ) -> Booking: ...

    async def cancel(
        self, booking_id: str, *, idem_key: str, reason: str | None = None
    ) -> None: ...
