"""Cal.com calendar connector (issue #20, ADR-0007).

Talks to the Cal.com API v2 with an API key (`Authorization: Bearer cal_...`, minted in
Cal.com settings under API Keys; `cal_` keys are test keys, `cal_live_` are live). Each
endpoint family pins its own `cal-api-version` header: slots `2024-09-04`, bookings
`2026-02-25`. Sending the wrong one silently falls back to an older contract, so the
versions live here as constants, not config.

    cal = CalComCalendar(api_key="cal_...")          # or CalComCalendar.from_env()
    slots = await cal.availability(AvailabilityQuery(
        event_type=EventTypeRef.by_id("123"), start=..., end=..., time_zone="Asia/Kolkata"))
    booking = await cal.book(BookingRequest(...), idem_key=call_id + ":book")

Cal.com has no idempotency-key support, so this connector deduplicates side effects itself:
a repeat `book`/`reschedule`/`cancel` with the same `idem_key` in this process returns the
first result without calling Cal.com again, and the key is also stored in the booking's
Cal.com `metadata` so a duplicate created another way is recognisable in the Cal.com UI.
That covers the outbox dispatcher's retry-within-a-process case (ADR-0010); a dispatcher
that restarts between retries can still double-book, which is a Cal.com limitation, not
one we can paper over here.

Rescheduling through Cal.com cancels the old booking and creates a new one: the returned
`Booking.booking_id` is the new booking's uid, as is every later cancel/reschedule target.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any

import httpx

from ringbridge_core.connectors import (
    Attendee,
    AvailabilityQuery,
    Booking,
    BookingRequest,
    ConnectorError,
    EventTypeRef,
    Slot,
)

DEFAULT_BASE_URL = "https://api.cal.com/v2"
SLOTS_API_VERSION = "2024-09-04"
BOOKINGS_API_VERSION = "2026-02-25"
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


class CalComCalendar:
    """A `CalendarProvider` backed by one Cal.com API key."""

    id = "calcom"
    description = "Cal.com event types over API v2 (API key auth)"

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout_s: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        # An empty key is allowed at construction (listing connectors needs no credentials,
        # the same way providers build without connecting); the first call fails clearly.
        self._api_key = api_key if api_key is not None else os.environ.get(DEFAULT_API_KEY_ENV, "")
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"), timeout=timeout_s, transport=transport
        )
        # idem_key -> result, per process. See the module docstring for the limits.
        self._booked: dict[str, Booking] = {}
        self._cancelled: set[str] = set()

    @classmethod
    def from_env(
        cls,
        *,
        api_key_env: str = DEFAULT_API_KEY_ENV,
        base_url: str = DEFAULT_BASE_URL,
        timeout_s: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> CalComCalendar:
        """Build from an environment variable, the way the server resolves install secrets."""
        return cls(
            os.environ.get(api_key_env, ""),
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

    async def availability(self, query: AvailabilityQuery) -> list[Slot]:
        params: dict[str, Any] = {
            "start": _iso(query.start),
            "end": _iso(query.end),
            "timeZone": query.time_zone,
            "format": "range",
            **self._event_type_params(query.event_type),
        }
        if query.duration_minutes is not None:
            params["duration"] = query.duration_minutes
        if query.reschedule_booking_id:
            params["bookingUidToReschedule"] = query.reschedule_booking_id
        data = await self._request("GET", "/slots", version=SLOTS_API_VERSION, params=params)
        return _slots_from(data)

    async def book(self, request: BookingRequest, *, idem_key: str) -> Booking:
        _require_idem_key(idem_key)
        cache_key = f"book:{idem_key}"
        if cache_key in self._booked:
            return self._booked[cache_key]
        body: dict[str, Any] = {
            "start": _iso(request.start),
            "attendee": _attendee_body(request.attendee),
            "metadata": {**request.metadata, "ringbridge_idem_key": idem_key},
            **self._event_type_params(request.event_type),
        }
        if request.duration_minutes is not None:
            body["lengthInMinutes"] = request.duration_minutes
        if request.booking_fields:
            body["bookingFieldsResponses"] = request.booking_fields
        if request.guests:
            body["guests"] = request.guests
        data = await self._request("POST", "/bookings", version=BOOKINGS_API_VERSION, json=body)
        booking = _booking_from(data)
        self._booked[cache_key] = booking
        return booking

    async def reschedule(
        self, booking_id: str, slot: Slot, *, idem_key: str, reason: str | None = None
    ) -> Booking:
        _require_idem_key(idem_key)
        cache_key = f"reschedule:{idem_key}"
        if cache_key in self._booked:
            return self._booked[cache_key]
        body: dict[str, Any] = {"start": _iso(slot.start)}
        if slot.end is not None:
            body["lengthInMinutes"] = round((slot.end - slot.start).total_seconds() / 60)
        if reason:
            body["reschedulingReason"] = reason
        data = await self._request(
            "POST", f"/bookings/{booking_id}/reschedule", version=BOOKINGS_API_VERSION, json=body
        )
        booking = _booking_from(data)
        self._booked[cache_key] = booking
        return booking

    async def cancel(self, booking_id: str, *, idem_key: str, reason: str | None = None) -> None:
        _require_idem_key(idem_key)
        cache_key = f"cancel:{idem_key}"
        if cache_key in self._cancelled:
            return
        body: dict[str, Any] = {}
        if reason:
            body["cancellationReason"] = reason
        await self._request(
            "POST", f"/bookings/{booking_id}/cancel", version=BOOKINGS_API_VERSION, json=body
        )
        self._cancelled.add(cache_key)

    # ------------------------------------------------------------------ http

    def _event_type_params(self, ref: EventTypeRef) -> dict[str, Any]:
        if ref.id is not None:
            try:
                return {"eventTypeId": int(ref.id)}
            except ValueError:
                raise ConnectorError(
                    f"Cal.com event type id must be numeric, got {ref.id!r}"
                ) from None
        params: dict[str, Any] = {"eventTypeSlug": ref.slug}
        if ref.username:
            params["username"] = ref.username
        if ref.team_slug:
            params["teamSlug"] = ref.team_slug
        if ref.organization_slug:
            params["organizationSlug"] = ref.organization_slug
        return params

    async def _request(
        self,
        method: str,
        path: str,
        *,
        version: str,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> Any:
        """One Cal.com call; returns the `data` member of a success envelope."""
        if not self._api_key:
            raise ConnectorError(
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
            raise ConnectorError(f"Cal.com request to {path} failed: {e}") from e
        try:
            payload: Any = response.json()
        except ValueError:
            payload = None
        if response.status_code >= 400:
            detail = _message_of(payload) or response.text.strip()[:500] or "no detail"
            raise ConnectorError(
                f"Cal.com {method} {path} failed with HTTP {response.status_code}: {detail}",
                status_code=response.status_code,
            )
        if isinstance(payload, dict) and payload.get("status") == "error":
            raise ConnectorError(
                _message_of(payload) or f"Cal.com {method} {path} returned an error",
                status_code=response.status_code,
            )
        if isinstance(payload, dict) and "data" in payload:
            return payload["data"]
        return payload


def _require_idem_key(idem_key: str) -> None:
    if not idem_key or not idem_key.strip():
        raise ValueError("idem_key must be a non-empty string")


def _attendee_body(attendee: Attendee) -> dict[str, Any]:
    body: dict[str, Any] = {"name": attendee.name, "timeZone": attendee.time_zone}
    if attendee.email:
        body["email"] = attendee.email
    if attendee.phone:
        body["phoneNumber"] = attendee.phone
    if attendee.language:
        # Cal.com takes primary language tags ("en"), not locales ("en-IN").
        body["language"] = attendee.language.replace("_", "-").split("-")[0].lower()
    return body


def _slots_from(data: Any) -> list[Slot]:
    """Cal.com answers slots as `{date: [slot, ...]}` (older shapes nest it under `slots`).
    A slot is a time string, or an object with `start`/`time` and optionally `end`."""
    if isinstance(data, dict) and isinstance(data.get("slots"), dict):
        data = data["slots"]
    if not isinstance(data, dict):
        raise ConnectorError(f"Cal.com slots response was not a map of days: {type(data).__name__}")
    slots: list[Slot] = []
    for day in sorted(data):
        entries = data[day]
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, str):
                slots.append(Slot(start=_parse_dt(entry)))
            elif isinstance(entry, dict):
                start = entry.get("start") or entry.get("time")
                if start is None:
                    continue
                end = entry.get("end")
                slots.append(Slot(start=_parse_dt(start), end=_parse_dt(end) if end else None))
    slots.sort(key=lambda s: s.start)
    return slots


def _booking_from(data: Any) -> Booking:
    if isinstance(data, list):  # recurring bookings come back as a list; we book single ones
        if not data:
            raise ConnectorError("Cal.com returned an empty booking list")
        data = data[0]
    if not isinstance(data, dict):
        raise ConnectorError(f"Cal.com booking response was not an object: {type(data).__name__}")
    booking_id = data.get("uid") or data.get("id")
    if booking_id is None:
        raise ConnectorError("Cal.com booking response has no uid or id")
    event_type = data.get("eventType")
    event_type_id = data.get("eventTypeId")
    if event_type_id is None and isinstance(event_type, dict):
        event_type_id = event_type.get("id")
    start = data.get("start")
    if start is None:
        raise ConnectorError("Cal.com booking response has no start time")
    end = data.get("end")
    return Booking(
        booking_id=str(booking_id),
        event_type_id=str(event_type_id) if event_type_id is not None else None,
        title=data.get("title"),
        start=_parse_dt(start),
        end=_parse_dt(end) if end else None,
        status=str(data.get("status") or "accepted").lower(),
        meeting_url=data.get("location") or data.get("meetingUrl"),
    )


# Shorter spelling used in a few docs and URLs; the class name above is the canonical one.
CalcomCalendar = CalComCalendar

__all__ = ["BOOKINGS_API_VERSION", "SLOTS_API_VERSION", "CalComCalendar", "CalcomCalendar"]
