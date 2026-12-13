"""Cal.com calendar connector (issue #20, ADR-0007).

Talks to the Cal.com API v2 with an API key (`Authorization: Bearer cal_...`, minted in
Cal.com settings under API Keys; `cal_` keys are test keys, `cal_live_` are live). Each
endpoint family pins its own `cal-api-version` header: slots `2024-09-04`, bookings
`2026-02-25`. Sending the wrong one silently falls back to an older contract, so the
versions live here as constants, not config.

Configure it as a connector (the calendar's event type is connector configuration, since
the SDK's `AvailabilityQuery`/`BookingRequest` carry no event type):

    connectors:
      calendar:
        provider: calcom
        options: { event_type_id: "123" }   # or event_type_slug + username/team_slug

or directly in Python:

    cal = CalComCalendar(api_key="cal_...", event_type_id="123", timezone="Asia/Kolkata")
    slots = await cal.availability(AvailabilityQuery(start=..., end=..., duration_min=30))
    appt = await cal.book(BookingRequest(start=slots[0].start, attendee=...),
                          idem_key=call_id + ":book")

Cal.com has no idempotency-key support, so this connector deduplicates side effects itself.
`book` stores the key in the booking's Cal.com `metadata` (`ringbridge_idem_key`), and before
creating a booking it lists the bookings around the requested start (narrowed by event type id
and attendee email when it has them) and returns the one carrying the same key, if any. So a
retry after a restart, or from another worker, finds the first booking instead of making a
second one (ADR-0010). Within a process, replays are answered from memory without a request.
Two attempts with the same key running at the same moment can still both book; the outbox
dispatcher (ADR-0010, #24) runs one attempt per row at a time, so retries do not race.

`reschedule` and `cancel` replays are deduplicated in memory only (see below).

Cal.com can list bookings by attendee email but not by phone, and rescheduling through
Cal.com creates a *new* booking (a new uid). This connector therefore keeps the bookings it
made in this process and answers `find_appointments` from that record, filters `availability`
for times it has booked, and keeps the Ringbridge appointment id stable across a reschedule
while tracking the current Cal.com uid internally. The record is per-process: after a
restart, appointments booked before it are unknown to `find_appointments`/`reschedule`/
`cancel` here, which raise `NotFoundError` rather than guessing a uid from a person's details.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from ringbridge_core.connectors import (
    Appointment,
    Attendee,
    AuthError,
    AvailabilityQuery,
    BookingRequest,
    CalendarProvider,
    ConfigError,
    ConflictError,
    ConnectorContext,
    ConnectorError,
    ConnectorFactory,
    InvalidRequestError,
    Kind,
    NotFoundError,
    TimeSlot,
    UnavailableError,
    e164,
)
from ringbridge_core.spec.models import ConnectorRef

DEFAULT_BASE_URL = "https://api.cal.com/v2"
SLOTS_API_VERSION = "2024-09-04"
BOOKINGS_API_VERSION = "2026-02-25"
# Listing bookings pins a newer version than creating them (Cal.com docs, GET /v2/bookings).
BOOKINGS_LIST_API_VERSION = "2026-05-01"
IDEM_METADATA_KEY = "ringbridge_idem_key"
# How many pages of 100 bookings the idempotency lookup reads before giving up.
LOOKUP_MAX_PAGES = 5
DEFAULT_API_KEY_ENV = "RINGBRIDGE_CALCOM_API_KEY"


def _iso(value: datetime) -> str:
    """ISO 8601 in UTC with a `Z`, as Cal.com expects for booking starts."""
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_dt(value: Any) -> datetime:
    if not isinstance(value, str) or not value:
        raise ConnectorError(f"Cal.com returned an unusable time: {value!r}")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _message_of(payload: Any) -> str:
    if isinstance(payload, dict):
        for key in ("message", "error"):
            found = payload.get(key)
            if isinstance(found, str) and found:
                return found
            if isinstance(found, dict):  # {"error": {"message": ...}}
                nested = _message_of(found)
                if nested:
                    return nested
    return ""


def _error_for_status(status_code: int, message: str) -> ConnectorError:
    """The SDK error an HTTP status maps to: retryable only when trying again can help."""
    if status_code in (401, 403):
        return AuthError(message)
    if status_code == 404:
        return NotFoundError(message)
    if status_code == 409:
        return ConflictError(message)
    if status_code in (408, 429) or status_code >= 500:
        return UnavailableError(message)
    return InvalidRequestError(message)


def _require_idem_key(idem_key: str) -> None:
    if not idem_key or not idem_key.strip():
        raise InvalidRequestError("idem_key must be a non-empty string")


def _same_email(a: str | None, b: str | None) -> bool:
    return bool(a and b and a.strip().lower() == b.strip().lower())


def _phone_or_invalid(raw: str | None) -> str | None:
    if raw is None:
        return None
    try:
        return e164(raw)
    except ValueError as e:
        raise InvalidRequestError(str(e)) from None


class CalComCalendar:
    """A `CalendarProvider` backed by one Cal.com API key and one event type."""

    id = "calcom"
    description = "Cal.com event types over API v2 (API key auth)"

    def __init__(
        self,
        api_key: str | None = None,
        *,
        event_type_id: str | None = None,
        event_type_slug: str | None = None,
        username: str | None = None,
        team_slug: str | None = None,
        organization_slug: str | None = None,
        timezone: str = "UTC",
        base_url: str = DEFAULT_BASE_URL,
        timeout_s: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        # An empty key is allowed at construction (listing connectors needs no credentials,
        # the same way providers build without connecting); the first call fails clearly.
        self._api_key = api_key if api_key is not None else os.environ.get(DEFAULT_API_KEY_ENV, "")
        self._event_type_id = event_type_id
        self._event_type_slug = event_type_slug
        self._username = username
        self._team_slug = team_slug
        self._organization_slug = organization_slug
        self._timezone = timezone
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"), timeout=timeout_s, transport=transport
        )
        # Bookings made in this process, by stable Ringbridge id. See the module docstring.
        self._appointments: dict[str, Appointment] = {}
        self._uid_by_id: dict[str, str] = {}
        # (operation, idem_key) -> first result, per process.
        self._done: dict[tuple[str, str], Appointment] = {}

    @classmethod
    def from_env(
        cls,
        *,
        api_key_env: str = DEFAULT_API_KEY_ENV,
        event_type_id: str | None = None,
        event_type_slug: str | None = None,
        username: str | None = None,
        team_slug: str | None = None,
        organization_slug: str | None = None,
        timezone: str = "UTC",
        base_url: str = DEFAULT_BASE_URL,
        timeout_s: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> CalComCalendar:
        """Build from an environment variable, the way the server resolves install secrets."""
        return cls(
            os.environ.get(api_key_env, ""),
            event_type_id=event_type_id,
            event_type_slug=event_type_slug,
            username=username,
            team_slug=team_slug,
            organization_slug=organization_slug,
            timezone=timezone,
            base_url=base_url,
            timeout_s=timeout_s,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> CalComCalendar:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    # ------------------------------------------------------------------ calendar

    async def availability(self, query: AvailabilityQuery) -> list[TimeSlot]:
        params: dict[str, Any] = {
            "start": _iso(query.start),
            "end": _iso(query.end),
            "timeZone": self._timezone,
            "format": "range",
            "duration": query.duration_min,
            **self._event_type_params(),
        }
        data = await self._request("GET", "/slots", version=SLOTS_API_VERSION, params=params)
        slots = _slots_from(data, duration_min=query.duration_min)
        free = [
            slot
            for slot in slots
            if query.start <= slot.start
            and slot.end <= query.end
            and not self._busy(slot.start, slot.end)
        ]
        return free[: query.limit]

    async def book(self, request: BookingRequest, *, idem_key: str) -> Appointment:
        _require_idem_key(idem_key)
        if (cached := self._done.get(("book", idem_key))) is not None:
            return cached
        if (earlier := await self._booked_with_key(request, idem_key)) is not None:
            return earlier
        if self._busy(request.start, request.end):
            raise ConflictError("that time is already taken")
        fields: dict[str, Any] = {}
        if request.service:
            fields["service"] = request.service
        if request.notes:
            fields["notes"] = request.notes
        body: dict[str, Any] = {
            "start": _iso(request.start),
            "attendee": _attendee_body(request.attendee, self._timezone),
            "lengthInMinutes": request.duration_min,
            "metadata": {IDEM_METADATA_KEY: idem_key},
            **self._event_type_params(),
        }
        if fields:
            body["bookingFieldsResponses"] = fields
        data = await self._request("POST", "/bookings", version=BOOKINGS_API_VERSION, json=body)
        appt, uid = _appointment_from(
            data,
            attendee=request.attendee,
            service=request.service,
            notes=request.notes,
            duration_minutes=request.duration_min,
        )
        self._appointments[appt.id] = appt
        self._uid_by_id[appt.id] = uid
        self._done[("book", idem_key)] = appt
        return appt

    async def find_appointments(
        self,
        *,
        phone: str | None = None,
        email: str | None = None,
        after: datetime | None = None,
    ) -> list[Appointment]:
        number = _phone_or_invalid(phone)
        found = [
            a
            for a in self._appointments.values()
            if a.status == "booked"
            and ((number and a.attendee.phone == number) or _same_email(email, a.attendee.email))
            and (after is None or a.start >= after)
        ]
        return sorted(found, key=lambda a: a.start)

    async def reschedule(
        self,
        appointment_id: str,
        start: datetime,
        *,
        idem_key: str,
        reason: str | None = None,
    ) -> Appointment:
        _require_idem_key(idem_key)
        op = f"reschedule:{appointment_id}"
        if (cached := self._done.get((op, idem_key))) is not None:
            return cached
        appt = self._booked_or_404(appointment_id)
        length = appt.end - appt.start
        end = start + length
        if self._busy(start, end, ignore=appt.id):
            raise ConflictError("that time is already taken")
        body: dict[str, Any] = {
            "start": _iso(start),
            "lengthInMinutes": round(length.total_seconds() / 60),
        }
        if reason:
            body["reschedulingReason"] = reason
        data = await self._request(
            "POST",
            f"/bookings/{self._uid_by_id[appointment_id]}/reschedule",
            version=BOOKINGS_API_VERSION,
            json=body,
        )
        _, new_uid = _appointment_from(
            data,
            attendee=appt.attendee,
            service=appt.service,
            notes=appt.notes,
            duration_minutes=round(length.total_seconds() / 60),
        )
        moved = appt.model_copy(update={"start": start, "end": end, "status": "booked"})
        self._appointments[appointment_id] = moved
        self._uid_by_id[appointment_id] = new_uid
        self._done[(op, idem_key)] = moved
        return moved

    async def cancel(
        self, appointment_id: str, *, idem_key: str, reason: str | None = None
    ) -> Appointment:
        _require_idem_key(idem_key)
        op = f"cancel:{appointment_id}"
        if (cached := self._done.get((op, idem_key))) is not None:
            return cached
        appt = self._booked_or_404(appointment_id)
        body: dict[str, Any] = {}
        if reason:
            body["cancellationReason"] = reason
        await self._request(
            "POST",
            f"/bookings/{self._uid_by_id[appointment_id]}/cancel",
            version=BOOKINGS_API_VERSION,
            json=body,
        )
        cancelled = appt.model_copy(update={"status": "cancelled"})
        self._appointments[appointment_id] = cancelled
        self._done[(op, idem_key)] = cancelled
        return cancelled

    async def _booked_with_key(self, request: BookingRequest, idem_key: str) -> Appointment | None:
        """The booking an earlier `book` with `idem_key` made, found on Cal.com, or None."""
        params: dict[str, Any] = {
            # A minute either side, whatever Cal.com's bounds are (inclusive or not), and a
            # day of room at the end in case the event type fixed a different length.
            "afterStart": _iso(request.start - timedelta(minutes=1)),
            "beforeEnd": _iso(request.start + timedelta(days=1)),
            "limit": 100,
        }
        event_type = self._event_type_params()
        if "eventTypeId" in event_type:
            params["eventTypeId"] = event_type["eventTypeId"]
        if request.attendee.email:
            params["attendeeEmail"] = request.attendee.email
        for _ in range(LOOKUP_MAX_PAGES):
            payload = await self._request(
                "GET",
                "/bookings",
                version=BOOKINGS_LIST_API_VERSION,
                params=params,
                envelope=True,
            )
            data = payload.get("data") if isinstance(payload, dict) else None
            for item in data if isinstance(data, list) else []:
                metadata = item.get("metadata") if isinstance(item, dict) else None
                if isinstance(metadata, dict) and metadata.get(IDEM_METADATA_KEY) == idem_key:
                    appt, uid = _appointment_from(
                        item,
                        attendee=request.attendee,
                        service=request.service,
                        notes=request.notes,
                        duration_minutes=request.duration_min,
                    )
                    self._appointments[appt.id] = appt
                    self._uid_by_id[appt.id] = uid
                    self._done[("book", idem_key)] = appt
                    return appt
            pagination = payload.get("pagination") if isinstance(payload, dict) else None
            cursor = pagination.get("nextCursor") if isinstance(pagination, dict) else None
            if not (isinstance(pagination, dict) and pagination.get("hasMore") and cursor):
                return None
            params["cursor"] = cursor
        return None

    # ------------------------------------------------------------------ http

    def _busy(self, start: datetime, end: datetime, *, ignore: str | None = None) -> bool:
        return any(
            a.status == "booked" and a.id != ignore and a.start < end and start < a.end
            for a in self._appointments.values()
        )

    def _booked_or_404(self, appointment_id: str) -> Appointment:
        appt = self._appointments.get(appointment_id)
        if appt is None or appt.status != "booked":
            raise NotFoundError(f"no booked appointment {appointment_id!r}")
        return appt

    def _event_type_params(self) -> dict[str, Any]:
        if self._event_type_id:
            try:
                return {"eventTypeId": int(self._event_type_id)}
            except ValueError:
                raise ConfigError(
                    f"Cal.com event type id must be numeric, got {self._event_type_id!r}"
                ) from None
        if self._event_type_slug:
            if not (self._username or self._team_slug):
                raise ConfigError("a Cal.com event type slug needs a username or team_slug option")
            params: dict[str, Any] = {"eventTypeSlug": self._event_type_slug}
            if self._username:
                params["username"] = self._username
            if self._team_slug:
                params["teamSlug"] = self._team_slug
            if self._organization_slug:
                params["organizationSlug"] = self._organization_slug
            return params
        raise ConfigError(
            "no Cal.com event type configured: set event_type_id, or event_type_slug "
            "with username/team_slug"
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        version: str,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        envelope: bool = False,
    ) -> Any:
        """One Cal.com call; returns the `data` member of a success envelope, or the whole
        envelope when `envelope` (list endpoints put their pagination beside `data`)."""
        if not self._api_key:
            raise AuthError(
                "Cal.com API key is not set (pass api_key, or set "
                f"{DEFAULT_API_KEY_ENV}); create one in Cal.com settings under API Keys"
            )
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "cal-api-version": version,
            "Accept": "application/json",
        }
        try:
            response = await self._http.request(
                method, path, params=params, json=json, headers=headers
            )
        except httpx.HTTPError as e:
            raise UnavailableError(f"Cal.com request to {path} failed: {e}") from e
        try:
            payload: Any = response.json()
        except ValueError:
            payload = None
        if response.status_code >= 400:
            detail = _message_of(payload) or response.text.strip()[:500] or "no detail"
            raise _error_for_status(
                response.status_code,
                f"Cal.com {method} {path} failed with HTTP {response.status_code}: {detail}",
            )
        if isinstance(payload, dict) and payload.get("status") == "error":
            raise ConnectorError(
                _message_of(payload) or f"Cal.com {method} {path} returned an error"
            )
        if envelope:
            return payload
        if isinstance(payload, dict) and "data" in payload:
            return payload["data"]
        return payload


def _attendee_body(attendee: Attendee, timezone: str) -> dict[str, Any]:
    body: dict[str, Any] = {"name": attendee.name, "timeZone": timezone}
    if attendee.email:
        body["email"] = attendee.email
    if attendee.phone:
        body["phoneNumber"] = attendee.phone
    return body


def _slots_from(data: Any, *, duration_min: int) -> list[TimeSlot]:
    """Cal.com answers slots as `{date: [slot, ...]}` (older shapes nest it under `slots`).
    A slot is a time string, or an object with `start`/`time` and optionally `end`. Every
    returned slot is `duration_min` long: that is the length we will book with
    `lengthInMinutes`, whatever length the event type itself has."""
    if isinstance(data, dict) and isinstance(data.get("slots"), dict):
        data = data["slots"]
    if not isinstance(data, dict):
        raise ConnectorError(f"Cal.com slots response was not a map of days: {type(data).__name__}")
    length = timedelta(minutes=duration_min)
    slots: list[TimeSlot] = []
    for day in sorted(data):
        entries = data[day]
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, str):
                start = _parse_dt(entry)
            elif isinstance(entry, dict):
                raw = entry.get("start") or entry.get("time")
                if raw is None:
                    continue
                start = _parse_dt(raw)
                if entry.get("end"):
                    _parse_dt(entry["end"])  # validate the provider's end, then use ours
            else:
                continue
            slots.append(TimeSlot(start=start, end=start + length))
    slots.sort(key=lambda s: s.start)
    return slots


def _appointment_from(
    data: Any,
    *,
    attendee: Attendee,
    service: str | None,
    notes: str | None,
    duration_minutes: int,
) -> tuple[Appointment, str]:
    """Parse a Cal.com booking object into an `Appointment`, plus the provider uid.

    The uid is returned separately because a reschedule arrives with a new uid while the
    Ringbridge appointment id must stay stable (the SDK contract)."""
    if isinstance(data, list):  # recurring bookings come back as a list; we book single ones
        if not data:
            raise ConnectorError("Cal.com returned an empty booking list")
        data = data[0]
    if not isinstance(data, dict):
        raise ConnectorError(f"Cal.com booking response was not an object: {type(data).__name__}")
    uid = data.get("uid") or data.get("id")
    if uid is None:
        raise ConnectorError("Cal.com booking response has no uid or id")
    start_raw = data.get("start")
    if start_raw is None:
        raise ConnectorError("Cal.com booking response has no start time")
    start = _parse_dt(start_raw)
    end_raw = data.get("end")
    end = _parse_dt(end_raw) if end_raw else start + timedelta(minutes=duration_minutes)
    status = "cancelled" if str(data.get("status") or "").lower() == "cancelled" else "booked"
    appt = Appointment(
        id=str(uid),
        start=start,
        end=end,
        attendee=attendee,
        service=service,
        notes=notes,
        status=status,
    )
    return appt, str(uid)


# ---------------------------------------------------------------- factory


def _option(options: Mapping[str, Any], name: str) -> str | None:
    value = options.get(name)
    return str(value) if isinstance(value, str) and value else None


class CalComFactory(ConnectorFactory):
    """Builds `CalComCalendar` from a spec block: `provider: calcom` (ADR-0007)."""

    id = "calcom"
    kinds = frozenset({"calendar"})
    description = "Cal.com event types over API v2 (API key auth)"

    def options_schema(self, kind: Kind) -> dict[str, Any]:  # noqa: ARG002 - one kind only
        return {
            "type": "object",
            "properties": {
                "event_type_id": {"type": "string", "pattern": "^[0-9]+$"},
                "event_type_slug": {"type": "string", "minLength": 1},
                "username": {"type": "string", "minLength": 1},
                "team_slug": {"type": "string", "minLength": 1},
                "organization_slug": {"type": "string", "minLength": 1},
                "api_key_env": {"type": "string", "minLength": 1},
                "base_url": {"type": "string", "pattern": "^https?://"},
            },
            "additionalProperties": False,
        }

    def create(self, kind: Kind, ref: ConnectorRef, ctx: ConnectorContext) -> CalendarProvider:
        if kind != "calendar":
            raise ConfigError(
                f"connector 'calcom' is not a {kind} connector (it supports: calendar)"
            )
        api_key_env = _option(ref.options, "api_key_env") or DEFAULT_API_KEY_ENV
        return CalComCalendar(
            ctx.env.get(api_key_env, ""),
            event_type_id=_option(ref.options, "event_type_id"),
            event_type_slug=_option(ref.options, "event_type_slug"),
            username=_option(ref.options, "username"),
            team_slug=_option(ref.options, "team_slug"),
            organization_slug=_option(ref.options, "organization_slug"),
            timezone=ctx.timezone,
            base_url=_option(ref.options, "base_url") or DEFAULT_BASE_URL,
        )


CALCOM = CalComFactory()

# Shorter spelling used in a few docs and URLs; the class name above is the canonical one.
CalcomCalendar = CalComCalendar

__all__ = [
    "BOOKINGS_API_VERSION",
    "CALCOM",
    "SLOTS_API_VERSION",
    "CalComCalendar",
    "CalComFactory",
    "CalcomCalendar",
]
