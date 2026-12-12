"""Cal.com connector against a fake Cal.com (httpx MockTransport). No network, no key.

The fake speaks the API v2 shapes the connector claims to handle: `data` envelopes,
range-format slots, and booking uids that change on reschedule. The live-account test at
the bottom is opt-in (RINGBRIDGE_CALCOM_LIVE=1) and skipped everywhere else.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from ringbridge_connectors.calcom import BOOKINGS_API_VERSION, SLOTS_API_VERSION, CalComCalendar
from ringbridge_connectors.testing import CalendarContractError, check_calendar_contract
from ringbridge_core.connectors import (
    Attendee,
    AvailabilityQuery,
    Booking,
    BookingRequest,
    CalendarProvider,
    ConnectorError,
    EventTypeRef,
    Slot,
)

API_KEY = "cal_test_ringbridge"
EVENT_TYPE = EventTypeRef.by_id("123")
ATTENDEE = Attendee(
    name="Asha Nair",
    email="asha@example.com",
    phone="+919876543210",
    time_zone="Asia/Kolkata",
    language="en-IN",
)
WINDOW_START = datetime(2030, 1, 6, tzinfo=UTC)
WINDOW_END = datetime(2030, 1, 7, 23, 59, tzinfo=UTC)
BOOK_START = datetime(2030, 1, 6, 9, 0, tzinfo=UTC)
RESCHEDULE_START = datetime(2030, 1, 7, 10, 0, tzinfo=UTC)


class FakeCalCom:
    """A minimal in-memory Cal.com API v2."""

    def __init__(self, *, slot_shape: str = "range", fail_status: int | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.slot_shape = slot_shape
        self.fail_status = fail_status
        self.bookings_made = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if self.fail_status is not None and path.startswith("/v2/bookings"):
            return httpx.Response(
                self.fail_status, json={"status": "error", "message": "cal.com says no"}
            )
        if path == "/v2/slots":
            return httpx.Response(200, json={"status": "success", "data": self._slots()})
        if path == "/v2/bookings" and request.method == "POST":
            self.bookings_made += 1
            body = json.loads(request.content)
            return httpx.Response(201, json={"status": "success", "data": self._booking(body, 1)})
        parts = path.split("/")
        if len(parts) == 5 and parts[2] == "bookings" and parts[4] == "reschedule":
            body = json.loads(request.content)
            return httpx.Response(201, json={"status": "success", "data": self._booking(body, 2)})
        if len(parts) == 5 and parts[2] == "bookings" and parts[4] == "cancel":
            uid = parts[3]
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {
                        "id": 7,
                        "uid": uid,
                        "title": "Ringbridge contract test",
                        "status": "cancelled",
                        "start": "2030-01-07T10:00:00.000Z",
                        "end": "2030-01-07T10:30:00.000Z",
                        "eventTypeId": 123,
                    },
                },
            )
        return httpx.Response(404, json={"status": "error", "message": f"no route {path}"})

    def _slots(self) -> dict[str, Any]:
        if self.slot_shape == "strings":  # older shape: plain time strings, day-keyed
            return {"2030-01-06": ["2030-01-06T09:00:00.000Z", "2030-01-06T10:00:00.000Z"]}
        if self.slot_shape == "nested":  # oldest shape: nested under a "slots" member
            return {"slots": {"2030-01-06": [{"time": "2030-01-06T09:00:00.000Z"}]}}
        return {
            "2030-01-06": [
                {"start": "2030-01-06T09:00:00.000Z", "end": "2030-01-06T09:30:00.000Z"},
                {"start": "2030-01-06T10:00:00.000Z", "end": "2030-01-06T10:30:00.000Z"},
            ],
            "2030-01-07": [
                {"start": "2030-01-07T10:00:00.000Z", "end": "2030-01-07T10:30:00.000Z"}
            ],
        }

    def _booking(self, body: dict[str, Any], number: int) -> dict[str, Any]:
        start = datetime.fromisoformat(str(body["start"]).replace("Z", "+00:00"))
        return {
            "id": 40 + number,
            "uid": f"uid-{number}",
            "title": "Ringbridge contract test",
            "status": "accepted",
            "start": body["start"],
            "end": (start + timedelta(minutes=30)).isoformat().replace("+00:00", "Z"),
            "eventTypeId": body.get("eventTypeId", 123),
            "location": "https://cal.com/video/ringbridge",
            "attendees": [],
        }

    def count(self, method: str, suffix: str) -> int:
        return sum(1 for r in self.requests if r.method == method and r.url.path.endswith(suffix))


def _connector(fake: FakeCalCom) -> CalComCalendar:
    return CalComCalendar(API_KEY, transport=httpx.MockTransport(fake))


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_connector_implements_the_calendar_protocol() -> None:
    assert isinstance(_connector(FakeCalCom()), CalendarProvider)


def test_availability_sends_api_key_auth_and_parses_range_slots() -> None:
    fake = FakeCalCom()

    async def main() -> list[Slot]:
        cal = _connector(fake)
        try:
            return await cal.availability(
                AvailabilityQuery(
                    event_type=EVENT_TYPE,
                    start=WINDOW_START,
                    end=WINDOW_END,
                    time_zone="Asia/Kolkata",
                )
            )
        finally:
            await cal.aclose()

    slots = _run(main())
    assert [s.start for s in slots] == [
        datetime(2030, 1, 6, 9, 0, tzinfo=UTC),
        datetime(2030, 1, 6, 10, 0, tzinfo=UTC),
        datetime(2030, 1, 7, 10, 0, tzinfo=UTC),
    ]
    assert slots[0].end == datetime(2030, 1, 6, 9, 30, tzinfo=UTC)
    (request,) = fake.requests
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    assert request.headers["cal-api-version"] == SLOTS_API_VERSION
    params = request.url.params
    assert params["eventTypeId"] == "123"
    assert params["timeZone"] == "Asia/Kolkata"
    assert params["start"] == "2030-01-06T00:00:00Z"
    assert params["format"] == "range"


@pytest.mark.parametrize("shape", ["strings", "nested"])
def test_availability_accepts_older_slot_shapes(shape: str) -> None:
    fake = FakeCalCom(slot_shape=shape)

    async def main() -> list[Slot]:
        cal = _connector(fake)
        try:
            return await cal.availability(
                AvailabilityQuery(event_type=EVENT_TYPE, start=WINDOW_START, end=WINDOW_END)
            )
        finally:
            await cal.aclose()

    slots = _run(main())
    assert slots[0].start == datetime(2030, 1, 6, 9, 0, tzinfo=UTC)
    assert slots[0].end is None


def test_book_posts_attendee_event_type_and_idem_metadata() -> None:
    fake = FakeCalCom()

    async def main() -> Booking:
        cal = _connector(fake)
        try:
            return await cal.book(
                BookingRequest(
                    event_type=EventTypeRef.by_slug("intro-call", username="asha"),
                    start=BOOK_START,
                    attendee=ATTENDEE,
                    booking_fields={"notes": "first visit"},
                    guests=["guest@example.com"],
                ),
                idem_key="call-42:book",
            )
        finally:
            await cal.aclose()

    booking = _run(main())
    assert booking.booking_id == "uid-1"
    assert booking.event_type_id == "123"
    assert booking.meeting_url == "https://cal.com/video/ringbridge"
    (request,) = fake.requests
    assert request.headers["cal-api-version"] == BOOKINGS_API_VERSION
    body = json.loads(request.content)
    assert body["start"] == "2030-01-06T09:00:00Z"
    assert body["eventTypeSlug"] == "intro-call"
    assert body["username"] == "asha"
    assert body["attendee"] == {
        "name": "Asha Nair",
        "timeZone": "Asia/Kolkata",
        "email": "asha@example.com",
        "phoneNumber": "+919876543210",
        "language": "en",
    }
    assert body["bookingFieldsResponses"] == {"notes": "first visit"}
    assert body["guests"] == ["guest@example.com"]
    assert body["metadata"]["ringbridge_idem_key"] == "call-42:book"


def test_idempotent_replays_do_not_call_calcom_twice() -> None:
    fake = FakeCalCom()

    async def main() -> None:
        cal = _connector(fake)
        try:
            request = BookingRequest(event_type=EVENT_TYPE, start=BOOK_START, attendee=ATTENDEE)
            first = await cal.book(request, idem_key="k-book")
            again = await cal.book(request, idem_key="k-book")
            assert again.booking_id == first.booking_id
            moved = await cal.reschedule(
                first.booking_id, Slot(start=RESCHEDULE_START), idem_key="k-move", reason="busy"
            )
            moved_again = await cal.reschedule(
                first.booking_id, Slot(start=RESCHEDULE_START), idem_key="k-move", reason="busy"
            )
            assert moved_again.booking_id == moved.booking_id
            await cal.cancel(moved.booking_id, idem_key="k-cancel", reason="done")
            await cal.cancel(moved.booking_id, idem_key="k-cancel", reason="done")
        finally:
            await cal.aclose()

    _run(main())
    assert fake.count("POST", "/bookings") == 1
    assert fake.count("POST", "/reschedule") == 1
    assert fake.count("POST", "/cancel") == 1


def test_empty_idem_key_is_rejected_without_a_request() -> None:
    fake = FakeCalCom()

    async def main() -> None:
        cal = _connector(fake)
        try:
            with pytest.raises(ValueError, match="idem_key"):
                await cal.book(
                    BookingRequest(event_type=EVENT_TYPE, start=BOOK_START, attendee=ATTENDEE),
                    idem_key="  ",
                )
            with pytest.raises(ValueError, match="idem_key"):
                await cal.cancel("uid-1", idem_key="")
        finally:
            await cal.aclose()

    _run(main())
    assert fake.requests == []


def test_missing_api_key_fails_before_any_request() -> None:
    fake = FakeCalCom()

    async def main() -> None:
        cal = CalComCalendar("", transport=httpx.MockTransport(fake))
        try:
            with pytest.raises(ConnectorError, match="API key is not set"):
                await cal.availability(
                    AvailabilityQuery(event_type=EVENT_TYPE, start=WINDOW_START, end=WINDOW_END)
                )
        finally:
            await cal.aclose()

    _run(main())
    assert fake.requests == []


def test_non_numeric_event_type_id_is_rejected() -> None:
    fake = FakeCalCom()

    async def main() -> None:
        cal = _connector(fake)
        try:
            with pytest.raises(ConnectorError, match="must be numeric"):
                await cal.availability(
                    AvailabilityQuery(
                        event_type=EventTypeRef.by_id("not-a-number"),
                        start=WINDOW_START,
                        end=WINDOW_END,
                    )
                )
        finally:
            await cal.aclose()

    _run(main())
    assert fake.requests == []


@pytest.mark.parametrize(("status", "retryable"), [(500, True), (429, True), (400, False)])
def test_http_errors_surface_status_and_retryability(status: int, retryable: bool) -> None:
    fake = FakeCalCom(fail_status=status)

    async def main() -> None:
        cal = _connector(fake)
        try:
            with pytest.raises(ConnectorError) as caught:
                await cal.book(
                    BookingRequest(event_type=EVENT_TYPE, start=BOOK_START, attendee=ATTENDEE),
                    idem_key="k-err",
                )
            assert caught.value.status_code == status
            assert caught.value.retryable is retryable
            assert "cal.com says no" in str(caught.value)
        finally:
            await cal.aclose()

    _run(main())


def test_calcom_passes_the_calendar_contract() -> None:
    fake = FakeCalCom()

    async def main() -> None:
        cal = _connector(fake)
        try:
            await check_calendar_contract(
                cal,
                event_type=EVENT_TYPE,
                attendee=ATTENDEE,
                window_start=WINDOW_START,
                window_end=WINDOW_END,
                book_start=BOOK_START,
                reschedule_start=RESCHEDULE_START,
                idem_prefix="test-calcom",
            )
        finally:
            await cal.aclose()

    _run(main())
    # The contract cancels what it booked, through the rescheduled uid.
    assert fake.count("POST", "/cancel") == 1
    assert fake.requests[-1].url.path == "/v2/bookings/uid-2/cancel"


class SloppyCalendar:
    """Accepts an empty idem_key and invents a fresh booking every time: contract bait."""

    async def availability(self, query: AvailabilityQuery) -> list[Slot]:
        return [Slot(start=query.start)]

    async def book(self, request: BookingRequest, *, idem_key: str) -> Booking:
        return Booking(
            booking_id=f"uid-{request.start.isoformat()}-{idem_key}", start=request.start
        )

    async def reschedule(
        self, booking_id: str, slot: Slot, *, idem_key: str, reason: str | None = None
    ) -> Booking:
        return Booking(booking_id=f"moved-{idem_key}", start=slot.start)

    async def cancel(self, booking_id: str, *, idem_key: str, reason: str | None = None) -> None:
        return None


def test_contract_catches_a_connector_that_accepts_anything() -> None:
    async def main() -> None:
        with pytest.raises(CalendarContractError, match="empty idem_key"):
            await check_calendar_contract(
                SloppyCalendar(),
                event_type=EVENT_TYPE,
                attendee=ATTENDEE,
                window_start=WINDOW_START,
                window_end=WINDOW_END,
                book_start=BOOK_START,
                reschedule_start=RESCHEDULE_START,
            )

    _run(main())


def test_from_env_reads_the_named_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MY_CAL_KEY", API_KEY)
    cal = CalComCalendar.from_env(
        api_key_env="MY_CAL_KEY", transport=httpx.MockTransport(FakeCalCom())
    )
    assert cal._api_key == API_KEY


@pytest.mark.skipif(
    os.environ.get("RINGBRIDGE_CALCOM_LIVE") != "1",
    reason="live Cal.com test account: set RINGBRIDGE_CALCOM_LIVE=1, "
    "RINGBRIDGE_CALCOM_API_KEY and RINGBRIDGE_CALCOM_EVENT_TYPE_ID",
)
def test_live_calcom_account_contract() -> None:
    """The issue's done-when: the contract suite green against a real Cal.com test account.

    Books the first free slot in the next 14 days, reschedules to the second (if any),
    then cancels. Needs a test-account API key (`cal_...`) and an event type id by env.
    """

    async def main() -> None:
        cal = CalComCalendar.from_env()
        try:
            event_type = EventTypeRef.by_id(os.environ["RINGBRIDGE_CALCOM_EVENT_TYPE_ID"])
            now = datetime.now(UTC)
            slots = await cal.availability(
                AvailabilityQuery(
                    event_type=event_type,
                    start=now + timedelta(days=1),
                    end=now + timedelta(days=14),
                    time_zone=ATTENDEE.time_zone,
                )
            )
            if len(slots) < 1:
                pytest.skip("live event type offered no slots in the next 14 days")
            await check_calendar_contract(
                cal,
                event_type=event_type,
                attendee=ATTENDEE,
                window_start=now + timedelta(days=1),
                window_end=now + timedelta(days=14),
                book_start=slots[0].start,
                reschedule_start=slots[-1].start if len(slots) > 1 else slots[0].start,
                idem_prefix=f"live-{now.date().isoformat()}",
            )
        finally:
            await cal.aclose()

    _run(main())
