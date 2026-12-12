"""What connectors exchange with Ringbridge: appointments, contacts and messages.

Every datetime is timezone-aware. Phone numbers are E.164 (`+919876543210`); use `e164()` to
normalise what callers and CRMs write. The models are pydantic, so the same types give the LLM
its tool argument schemas and validate what a connector returns.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Annotated, Literal

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Kind = Literal["calendar", "crm", "messaging"]
KINDS: tuple[Kind, ...] = ("calendar", "crm", "messaging")
Channel = Literal["sms", "email", "whatsapp"]

_E164 = re.compile(r"^\+[1-9][0-9]{6,14}$")


def e164(raw: str) -> str:
    """`+91 98765-43210` -> `+919876543210`. Raises ValueError if it can't be E.164."""
    digits = re.sub(r"[\s\-().]", "", raw)
    if digits.startswith("00"):
        digits = "+" + digits[2:]
    if not _E164.match(digits):
        raise ValueError(f"{raw!r} is not a phone number in international format (+country...)")
    return digits


Phone = Annotated[str, AfterValidator(e164)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TimeSlot(_Model):
    start: AwareDatetime
    end: AwareDatetime

    @model_validator(mode="after")
    def _ordered(self) -> TimeSlot:
        if self.end <= self.start:
            raise ValueError("a slot must end after it starts")
        return self

    @property
    def duration(self) -> timedelta:
        return self.end - self.start


class AvailabilityQuery(_Model):
    start: AwareDatetime = Field(description="Look for slots from this time")
    end: AwareDatetime = Field(description="... up to this time")
    duration_min: int = Field(30, ge=5, le=480, description="Length of the appointment")
    service: str | None = Field(None, description="What it is for, if the calendar cares")
    limit: int = Field(10, ge=1, le=50, description="At most this many slots, earliest first")

    @model_validator(mode="after")
    def _window(self) -> AvailabilityQuery:
        if self.end <= self.start:
            raise ValueError("end must be after start")
        return self


class Attendee(_Model):
    name: str = Field(min_length=1, max_length=200)
    phone: Phone | None = None
    email: str | None = Field(None, max_length=320)


class BookingRequest(_Model):
    start: AwareDatetime
    duration_min: int = Field(30, ge=5, le=480)
    attendee: Attendee
    service: str | None = Field(None, max_length=200)
    notes: str | None = Field(None, max_length=2000)

    @property
    def end(self) -> datetime:
        return self.start + timedelta(minutes=self.duration_min)


class Appointment(_Model):
    id: str
    start: AwareDatetime
    end: AwareDatetime
    attendee: Attendee
    service: str | None = None
    notes: str | None = None
    status: Literal["booked", "cancelled"] = "booked"


class ContactInput(_Model):
    name: str | None = Field(None, max_length=200)
    phone: Phone | None = None
    email: str | None = Field(None, max_length=320)
    notes: str | None = Field(None, max_length=2000)

    @model_validator(mode="after")
    def _identifiable(self) -> ContactInput:
        if not (self.phone or self.email):
            raise ValueError("a contact needs a phone number or an email")
        return self


class Contact(ContactInput):
    id: str


class CallNote(_Model):
    """What happened on a call, for the CRM's activity timeline."""

    summary: str = Field(min_length=1, max_length=5000)
    outcome: str | None = Field(None, max_length=100, examples=["booked", "callback_requested"])
    call_id: str | None = None
    occurred_at: AwareDatetime


class Message(_Model):
    channel: Channel
    to: str = Field(min_length=3, max_length=320, description="E.164 phone, or email address")
    body: str = Field(min_length=1, max_length=10_000)
    subject: str | None = Field(None, max_length=300, description="Email only")


class SendResult(_Model):
    id: str = Field(description="The provider's message id, or ours if it has none")
    status: Literal["sent", "queued", "failed"]
    detail: str | None = None
