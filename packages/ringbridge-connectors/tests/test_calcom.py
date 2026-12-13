"""Cal.com connector against a fake Cal.com (httpx MockTransport). No network, no key.

The fake speaks the API v2 shapes the connector claims to handle: `data` envelopes,
range-format slots, and booking uids that change on reschedule. The connector also runs
the SDK's shared `CalendarContract` suite against the fake. The live-account test at the
bottom is opt-in (RINGBRIDGE_CALCOM_LIVE=1) and skipped everywhere else.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from ringbridge_connectors.calcom import (
    BOOKINGS_API_VERSION,
    BOOKINGS_LIST_API_VERSION,
    CALCOM,
    SLOTS_API_VERSION,
    CalComCalendar,
)
from ringbridge_connectors.testing import CalendarContract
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
    InvalidRequestError,
    NotFoundError,
    Registry,
    TimeSlot,
    UnavailableError,
)
from ringbridge_core.spec.models import ConnectorRef

API_KEY = "cal_test_ringbridge"
ATTENDEE = Attendee(name="Asha Nair", email="asha@example.com", phone="+919876543210")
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
        self._next_number = 0
        # What GET /v2/bookings lists: every booking created, as Cal.com stores it.
        self.stored: list[dict[str, Any]] = []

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
            return httpx.Response(201, json={"status": "success", "data": self._booking(body)})
        if path == "/v2/bookings" and request.method == "GET":
            return httpx.Response(200, json=self._list(request))
        parts = path.split("/")
        if len(parts) == 5 and parts[2] == "bookings" and parts[4] == "reschedule":
            body = json.loads(request.content)
            return httpx.Response(201, json={"status": "success", "data": self._booking(body)})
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
                {"start": "2030-01-06T11:00:00.000Z", "end": "2030-01-06T11:30:00.000Z"},
                {"start": "2030-01-06T12:00:00.000Z", "end": "2030-01-06T12:30:00.000Z"},
            ],
            "2030-01-07": [
                {"start": "2030-01-07T10:00:00.000Z", "end": "2030-01-07T10:30:00.000Z"},
                {"start": "2030-01-07T11:00:00.000Z", "end": "2030-01-07T11:30:00.000Z"},
            ],
        }

    def _booking(self, body: dict[str, Any]) -> dict[str, Any]:
        # Every booking Cal.com creates gets a fresh uid, reschedules included.
        self._next_number += 1
        number = self._next_number
        start = datetime.fromisoformat(str(body["start"]).replace("Z", "+00:00"))
        booking: dict[str, Any] = {
            "id": 40 + number,
            "uid": f"uid-{number}",
            "title": "Ringbridge contract test",
            "status": "accepted",
            "start": body["start"],
            "end": (start + timedelta(minutes=30)).isoformat().replace("+00:00", "Z"),
            "eventTypeId": body.get("eventTypeId", 123),
            "location": "https://cal.com/video/ringbridge",
            "attendees": [],
            "metadata": body.get("metadata", {}),
        }
        self.stored.append(booking)
        return booking

    def _list(self, request: httpx.Request) -> dict[str, Any]:
        """GET /v2/bookings with the filters the connector uses, one booking per page so
        the connector's pagination is exercised."""
        q = request.url.params

        def at(value: str) -> datetime:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))

        def keep(b: dict[str, Any]) -> bool:
            if "eventTypeId" in q and str(b["eventTypeId"]) != q["eventTypeId"]:
                return False
            if "afterStart" in q and at(b["start"]) < at(q["afterStart"]):
                return False
            return not ("beforeEnd" in q and at(b["end"]) > at(q["beforeEnd"]))

        matching = [b for b in self.stored if keep(b)]
        offset = int(q.get("cursor", "0"))
        page = matching[offset : offset + 1]
        more = offset + 1 < len(matching)
        return {
            "status": "success",
            "data": page,
            "pagination": {"nextCursor": str(offset + 1) if more else None, "hasMore": more},
        }

    def count(self, method: str, suffix: str) -> int:
        return sum(1 for r in self.requests if r.method == method and r.url.path.endswith(suffix))


def _connector(fake: FakeCalCom, **kw: Any) -> CalComCalendar:
    kw.setdefault("event_type_id", "123")
    kw.setdefault("timezone", "Asia/Kolkata")
    return CalComCalendar(API_KEY, transport=httpx.MockTransport(fake), **kw)


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


# ---------------------------------------------------------------- the contract suite


class TestCalComContract(CalendarContract):
    @pytest.fixture
    def calendar(self) -> Iterator[CalendarProvider]:
        cal = _connector(FakeCalCom())
        yield cal
        asyncio.run(cal.aclose())

    @pytest.fixture
    def window(self) -> tuple[datetime, datetime]:
        return WINDOW_START, WINDOW_END


# ---------------------------------------------------------------- Cal.com-specific behaviour


def test_connector_implements_the_calendar_protocol() -> None:
    assert isinstance(_connector(FakeCalCom()), CalendarProvider)


def test_availability_sends_api_key_auth_and_parses_range_slots() -> None:
    fake = FakeCalCom()

    async def main() -> list[TimeSlot]:
        cal = _connector(fake)
        try:
            return await cal.availability(
                AvailabilityQuery(start=WINDOW_START, end=WINDOW_END, duration_min=30)
            )
        finally:
            await cal.aclose()

    slots = _run(main())
    assert [s.start for s in slots] == [
        datetime(2030, 1, 6, 9, 0, tzinfo=UTC),
        datetime(2030, 1, 6, 10, 0, tzinfo=UTC),
        datetime(2030, 1, 6, 11, 0, tzinfo=UTC),
        datetime(2030, 1, 6, 12, 0, tzinfo=UTC),
        datetime(2030, 1, 7, 10, 0, tzinfo=UTC),
        datetime(2030, 1, 7, 11, 0, tzinfo=UTC),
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
    assert params["duration"] == "30"


@pytest.mark.parametrize("shape", ["strings", "nested"])
def test_availability_accepts_older_slot_shapes(shape: str) -> None:
    fake = FakeCalCom(slot_shape=shape)

    async def main() -> list[TimeSlot]:
        cal = _connector(fake)
        try:
            return await cal.availability(
                AvailabilityQuery(start=WINDOW_START, end=WINDOW_END, duration_min=30)
            )
        finally:
            await cal.aclose()

    slots = _run(main())
    assert slots[0].start == datetime(2030, 1, 6, 9, 0, tzinfo=UTC)
    # No end was offered, so the asked-for duration is the slot's length.
    assert slots[0].end == datetime(2030, 1, 6, 9, 30, tzinfo=UTC)


def test_book_posts_attendee_event_type_and_idem_metadata() -> None:
    fake = FakeCalCom()

    async def main() -> Appointment:
        cal = _connector(
            fake,
            event_type_id=None,
            event_type_slug="intro-call",
            username="asha",
        )
        try:
            return await cal.book(
                BookingRequest(
                    start=BOOK_START,
                    duration_min=30,
                    attendee=ATTENDEE,
                    service="Intro call",
                    notes="first visit",
                ),
                idem_key="call-42:book",
            )
        finally:
            await cal.aclose()

    appt = _run(main())
    assert appt.id == "uid-1"
    assert appt.status == "booked"
    assert (appt.service, appt.notes) == ("Intro call", "first visit")
    lookup, request = fake.requests
    assert lookup.method == "GET"
    assert lookup.headers["cal-api-version"] == BOOKINGS_LIST_API_VERSION
    assert lookup.url.params["attendeeEmail"] == "asha@example.com"
    assert "eventTypeId" not in lookup.url.params  # a slug-configured event type
    assert request.method == "POST"
    assert request.headers["cal-api-version"] == BOOKINGS_API_VERSION
    body = json.loads(request.content)
    assert body["start"] == "2030-01-06T09:00:00Z"
    assert body["eventTypeSlug"] == "intro-call"
    assert body["username"] == "asha"
    assert body["lengthInMinutes"] == 30
    assert body["attendee"] == {
        "name": "Asha Nair",
        "timeZone": "Asia/Kolkata",
        "email": "asha@example.com",
        "phoneNumber": "+919876543210",
    }
    assert body["bookingFieldsResponses"] == {"service": "Intro call", "notes": "first visit"}
    assert body["metadata"]["ringbridge_idem_key"] == "call-42:book"


def test_idempotent_replays_do_not_call_calcom_twice() -> None:
    fake = FakeCalCom()

    async def main() -> None:
        cal = _connector(fake)
        try:
            request = BookingRequest(start=BOOK_START, duration_min=30, attendee=ATTENDEE)
            first = await cal.book(request, idem_key="k-book")
            again = await cal.book(request, idem_key="k-book")
            assert again.id == first.id
            moved = await cal.reschedule(first.id, RESCHEDULE_START, idem_key="k-move")
            # Cal.com minted a new booking (uid-2); the Ringbridge id stays first.id.
            assert moved.id == first.id
            assert (moved.start, moved.end) == (
                RESCHEDULE_START,
                RESCHEDULE_START + timedelta(minutes=30),
            )
            moved_again = await cal.reschedule(first.id, RESCHEDULE_START, idem_key="k-move")
            assert moved_again.id == moved.id
            cancelled = await cal.cancel(moved.id, idem_key="k-cancel")
            assert cancelled.status == "cancelled"
            assert (await cal.cancel(moved.id, idem_key="k-cancel")).status == "cancelled"
        finally:
            await cal.aclose()

    _run(main())
    assert fake.count("POST", "/bookings") == 1
    assert fake.count("POST", "/reschedule") == 1
    assert fake.count("POST", "/cancel") == 1
    # The cancel targeted the rescheduled Cal.com booking, not the original uid.
    assert fake.requests[-1].url.path == "/v2/bookings/uid-2/cancel"


def test_a_book_retried_after_a_restart_finds_the_first_booking() -> None:
    """A new connector (a restarted worker) has no memory, but Cal.com has the key."""
    fake = FakeCalCom()
    other = BookingRequest(
        start=BOOK_START + timedelta(hours=1),
        duration_min=30,
        attendee=Attendee(name="Ravi Menon", phone="+919812345678"),
    )
    request = BookingRequest(start=BOOK_START, duration_min=30, attendee=ATTENDEE)

    async def book(req: BookingRequest, key: str) -> Appointment:
        cal = _connector(fake)
        try:
            return await cal.book(req, idem_key=key)
        finally:
            await cal.aclose()

    async def main() -> None:
        await book(other, "call-1:book")  # someone else, same day
        first = await book(request, "call-2:book")
        retried = await book(request, "call-2:book")  # fresh connector, same key
        assert retried.id == first.id
        assert retried.start == first.start
        fresh = await book(  # same person and slot, a different key: a new booking
            request.model_copy(update={"start": BOOK_START + timedelta(hours=2)}), "call-3:book"
        )
        assert fresh.id not in (first.id, retried.id)

    _run(main())
    assert fake.bookings_made == 3
    looked_up = [r for r in fake.requests if r.method == "GET"]
    assert all(r.url.params["eventTypeId"] == "123" for r in looked_up)
    # The fake lists one booking per page; the retry walked the pages to find its key.
    assert any("cursor" in r.url.params for r in looked_up)


def test_a_second_booking_of_a_taken_time_conflicts_without_booking() -> None:
    fake = FakeCalCom()

    async def main() -> None:
        cal = _connector(fake)
        try:
            request = BookingRequest(start=BOOK_START, duration_min=30, attendee=ATTENDEE)
            await cal.book(request, idem_key="k-first")
            with pytest.raises(ConflictError, match="already taken"):
                await cal.book(request, idem_key="k-second")
            slots = await cal.availability(
                AvailabilityQuery(start=WINDOW_START, end=WINDOW_END, duration_min=30)
            )
            assert BOOK_START not in [s.start for s in slots]
        finally:
            await cal.aclose()

    _run(main())
    assert fake.bookings_made == 1


def test_find_appointments_answers_from_bookings_made_here() -> None:
    fake = FakeCalCom()

    async def main() -> None:
        cal = _connector(fake)
        try:
            appt = await cal.book(
                BookingRequest(start=BOOK_START, duration_min=30, attendee=ATTENDEE),
                idem_key="k-book",
            )
            assert [a.id for a in await cal.find_appointments(phone="+91 98765 43210")] == [appt.id]
            assert [a.id for a in await cal.find_appointments(email="ASHA@example.com")] == [
                appt.id
            ]
            assert await cal.find_appointments(phone="+919876543210", after=BOOK_START) == [appt]
            assert await cal.find_appointments(phone="+15550100111") == []
            await cal.cancel(appt.id, idem_key="k-cancel")
            assert await cal.find_appointments(phone="+919876543210") == []
        finally:
            await cal.aclose()

    _run(main())


def test_unknown_appointments_are_not_found_without_a_request() -> None:
    fake = FakeCalCom()

    async def main() -> None:
        cal = _connector(fake)
        try:
            with pytest.raises(NotFoundError):
                await cal.cancel("no-such-appointment", idem_key="k-cancel")
            with pytest.raises(NotFoundError):
                await cal.reschedule("no-such-appointment", RESCHEDULE_START, idem_key="k-move")
        finally:
            await cal.aclose()

    _run(main())
    assert fake.requests == []


def test_empty_idem_key_is_rejected_without_a_request() -> None:
    fake = FakeCalCom()

    async def main() -> None:
        cal = _connector(fake)
        try:
            with pytest.raises(InvalidRequestError, match="idem_key"):
                await cal.book(
                    BookingRequest(start=BOOK_START, duration_min=30, attendee=ATTENDEE),
                    idem_key="  ",
                )
            with pytest.raises(InvalidRequestError, match="idem_key"):
                await cal.cancel("uid-1", idem_key="")
        finally:
            await cal.aclose()

    _run(main())
    assert fake.requests == []


def test_missing_api_key_fails_before_any_request() -> None:
    fake = FakeCalCom()

    async def main() -> None:
        cal = CalComCalendar("", event_type_id="123", transport=httpx.MockTransport(fake))
        try:
            with pytest.raises(AuthError, match="API key is not set"):
                await cal.availability(
                    AvailabilityQuery(start=WINDOW_START, end=WINDOW_END, duration_min=30)
                )
        finally:
            await cal.aclose()

    _run(main())
    assert fake.requests == []


def test_non_numeric_event_type_id_is_rejected() -> None:
    fake = FakeCalCom()

    async def main() -> None:
        cal = _connector(fake, event_type_id="not-a-number")
        try:
            with pytest.raises(ConfigError, match="must be numeric"):
                await cal.availability(
                    AvailabilityQuery(start=WINDOW_START, end=WINDOW_END, duration_min=30)
                )
        finally:
            await cal.aclose()

    _run(main())
    assert fake.requests == []


def test_no_event_type_configured_is_a_config_error() -> None:
    fake = FakeCalCom()

    async def main() -> None:
        cal = _connector(fake, event_type_id=None)
        try:
            with pytest.raises(ConfigError, match=r"no Cal\.com event type"):
                await cal.availability(
                    AvailabilityQuery(start=WINDOW_START, end=WINDOW_END, duration_min=30)
                )
        finally:
            await cal.aclose()

    _run(main())
    assert fake.requests == []


@pytest.mark.parametrize(
    ("status", "error", "retryable"),
    [
        (500, UnavailableError, True),
        (429, UnavailableError, True),
        (408, UnavailableError, True),
        (400, InvalidRequestError, False),
        (401, AuthError, False),
        (404, NotFoundError, False),
    ],
)
def test_http_errors_map_to_sdk_errors(
    status: int, error: type[ConnectorError], retryable: bool
) -> None:
    fake = FakeCalCom(fail_status=status)

    async def main() -> None:
        cal = _connector(fake)
        try:
            with pytest.raises(error) as caught:
                await cal.book(
                    BookingRequest(start=BOOK_START, duration_min=30, attendee=ATTENDEE),
                    idem_key="k-err",
                )
            assert caught.value.retryable is retryable
            assert "cal.com says no" in str(caught.value)
        finally:
            await cal.aclose()

    _run(main())


def test_factory_builds_a_calendar_from_a_spec_block() -> None:
    reg = Registry([CALCOM])
    assert reg.ids("calendar") == ["calcom"]
    ref = ConnectorRef(provider="calcom", options={"event_type_id": "123"})
    ctx = ConnectorContext(env={"RINGBRIDGE_CALCOM_API_KEY": API_KEY}, timezone="Asia/Kolkata")
    cal = reg.build("calendar", ref, ctx)
    assert isinstance(cal, CalendarProvider)
    assert isinstance(cal, CalComCalendar)
    assert cal._api_key == API_KEY
    assert cal._timezone == "Asia/Kolkata"
    bad = ConnectorRef(provider="calcom", options={"event_type_id": "not-numeric", "colour": 1})
    problems = reg.problems("calendar", bad)
    assert any("event_type_id" in p for p in problems)
    assert any("colour" in p for p in problems)


def test_it_is_discovered_once_installed() -> None:
    assert "calcom" in Registry.discover().ids("calendar")


def test_from_env_reads_the_named_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MY_CAL_KEY", API_KEY)
    cal = CalComCalendar.from_env(
        api_key_env="MY_CAL_KEY",
        event_type_id="123",
        transport=httpx.MockTransport(FakeCalCom()),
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
        cal = CalComCalendar.from_env(event_type_id=os.environ["RINGBRIDGE_CALCOM_EVENT_TYPE_ID"])
        try:
            now = datetime.now(UTC)
            slots = await cal.availability(
                AvailabilityQuery(
                    start=now + timedelta(days=1),
                    end=now + timedelta(days=14),
                    duration_min=30,
                    limit=50,
                )
            )
            if len(slots) < 2:
                pytest.skip("live event type offered fewer than 2 slots in the next 14 days")
            appt = await cal.book(
                BookingRequest(start=slots[0].start, duration_min=30, attendee=ATTENDEE),
                idem_key=f"live-{now.date().isoformat()}:book",
            )
            moved = await cal.reschedule(
                appt.id,
                slots[1].start,
                idem_key=f"live-{now.date().isoformat()}:move",
            )
            assert moved.id == appt.id
            cancelled = await cal.cancel(appt.id, idem_key=f"live-{now.date().isoformat()}:cancel")
            assert cancelled.status == "cancelled"
        finally:
            await cal.aclose()

    _run(main())
