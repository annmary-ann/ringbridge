from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from ringbridge_connectors.fake import FAKE, FakeCalendar, FakeCRM, FakeMessaging
from ringbridge_connectors.testing import CalendarContract, CRMContract, MessagingContract
from ringbridge_core.connectors import (
    Attendee,
    AvailabilityQuery,
    BookingRequest,
    CalendarProvider,
    ConfigError,
    ConflictError,
    ConnectorContext,
    ContactInput,
    CRMProvider,
    InvalidRequestError,
    Message,
    MessagingProvider,
    OpeningHours,
    Registry,
    UnavailableError,
)
from ringbridge_core.spec.models import ConnectorRef

KOCHI = ZoneInfo("Asia/Kolkata")
MONDAY = datetime(2027, 1, 4, tzinfo=KOCHI)  # 4 Jan 2027 is a Monday
HOURS = {"mon-fri": "09:00-17:00", "sat": "10:00-13:00", "sun": "closed"}


def clock(at: datetime) -> Any:
    return lambda: at


def ctx(**kw: Any) -> ConnectorContext:
    base: dict[str, Any] = {
        "timezone": "Asia/Kolkata",
        "hours": HOURS,
        "now": clock(MONDAY.replace(hour=8)),
    }
    return ConnectorContext(**(base | kw))


def build(kind: Any, **options: Any) -> Any:
    return Registry([FAKE]).build(kind, ConnectorRef(provider="fake", options=options), ctx())


# ---------------------------------------------------------------- the contract, on the fakes


class TestFakeCalendarContract(CalendarContract):
    @pytest.fixture
    def calendar(self) -> CalendarProvider:
        cal: CalendarProvider = build("calendar")
        return cal

    @pytest.fixture
    def window(self) -> tuple[datetime, datetime]:
        return MONDAY.replace(hour=9), MONDAY.replace(hour=12)


class TestFakeCRMContract(CRMContract):
    @pytest.fixture
    def crm(self) -> CRMProvider:
        crm: CRMProvider = build("crm")
        return crm


class TestFakeMessagingContract(MessagingContract):
    @pytest.fixture
    def messaging(self) -> MessagingProvider:
        m: MessagingProvider = build("messaging", channels=["sms", "email"])
        return m


# ---------------------------------------------------------------- fake-specific behaviour


def query(start: datetime, end: datetime, **kw: Any) -> AvailabilityQuery:
    return AvailabilityQuery(start=start, end=end, **kw)


@pytest.mark.anyio
async def test_slots_follow_opening_hours_and_the_grid() -> None:
    cal = FakeCalendar(OpeningHours.parse(HOURS, KOCHI), clock(MONDAY), slot_minutes=30)
    saturday = MONDAY + timedelta(days=5)
    found = await cal.availability(query(saturday, saturday + timedelta(days=2), limit=50))
    assert [s.start.strftime("%a %H:%M") for s in found] == [
        "Sat 10:00", "Sat 10:30", "Sat 11:00", "Sat 11:30", "Sat 12:00", "Sat 12:30",
    ]  # fmt: skip
    # A window starting off the grid starts at the next grid line; an hour-long slot fits the day.
    odd = MONDAY.replace(hour=16, minute=10)
    hour = await cal.availability(query(odd, odd + timedelta(hours=3), duration_min=30))
    assert [s.start.strftime("%H:%M") for s in hour] == ["16:30"]


@pytest.mark.anyio
async def test_no_slots_in_the_past_and_no_bookings_there() -> None:
    now = MONDAY.replace(hour=11, minute=5)
    cal = FakeCalendar(OpeningHours.parse(HOURS, KOCHI), clock(now))
    found = await cal.availability(query(MONDAY.replace(hour=9), MONDAY.replace(hour=12)))
    assert [s.start.strftime("%H:%M") for s in found] == ["11:30"]
    past = BookingRequest(start=MONDAY.replace(hour=9), attendee=Attendee(name="A"))
    with pytest.raises(ConflictError, match="passed"):
        await cal.book(past, idem_key="k")
    closed = BookingRequest(start=MONDAY.replace(hour=18), attendee=Attendee(name="A"))
    with pytest.raises(ConflictError, match="closed"):
        await cal.book(closed, idem_key="k2")


@pytest.mark.anyio
async def test_seeded_appointments_are_busy_and_findable() -> None:
    cal: FakeCalendar = build(
        "calendar",
        slot_minutes=60,
        appointments=[
            {"start": "2027-01-04T10:00:00+05:30", "name": "Ravi", "phone": "+91 98000 00002"},
        ],
    )
    found = await cal.availability(query(MONDAY.replace(hour=9), MONDAY.replace(hour=12)))
    assert [s.start.hour for s in found] == [9, 11]
    (appt,) = await cal.find_appointments(phone="+919800000002")
    assert appt.id == "seeded-1"
    assert appt.end - appt.start == timedelta(minutes=30)


@pytest.mark.anyio
async def test_seeded_contacts_and_lookup_by_bad_number() -> None:
    crm: FakeCRM = build("crm", contacts=[{"name": "Priya", "phone": "+919800000001"}])
    found = await crm.find_contact(phone="0091 98000 00001")
    assert found is not None
    assert found.name == "Priya"
    with pytest.raises(InvalidRequestError, match="international"):
        await crm.find_contact(phone="12")


@pytest.mark.anyio
async def test_fail_makes_every_call_unavailable() -> None:
    cal = build("calendar", fail=True)
    with pytest.raises(UnavailableError) as e:
        await cal.availability(query(MONDAY, MONDAY + timedelta(hours=1)))
    assert e.value.retryable
    crm = build("crm", fail=True)
    with pytest.raises(UnavailableError):
        await crm.upsert_contact(ContactInput(phone="+15550100111"), idem_key="k")
    m = build("messaging", fail=True)
    with pytest.raises(UnavailableError):
        await m.send(Message(channel="sms", to="+15550100111", body="hi"), idem_key="k")


@pytest.mark.anyio
async def test_messages_are_kept_for_inspection() -> None:
    m: FakeMessaging = build("messaging")
    assert m.channels == {"sms", "email", "whatsapp"}
    msg = Message(channel="whatsapp", to="+15550100111", body="See you at 10")
    result = await m.send(msg, idem_key="k")
    assert m.sent == [(result.id, msg)]
    await m.aclose()


def test_options_are_validated() -> None:
    reg = Registry([FAKE])
    bad = ConnectorRef(provider="fake", options={"slot_minutes": 1, "colour": "red"})
    problems = reg.problems("calendar", bad)
    assert any("slot_minutes" in p for p in problems)
    assert any("colour" in p for p in problems)
    with pytest.raises(ConfigError, match=r"connectors\.calendar"):
        reg.build("calendar", bad, ctx())
    channels = ConnectorRef(provider="fake", options={"channels": ["fax"]})
    assert reg.problems("messaging", channels)
