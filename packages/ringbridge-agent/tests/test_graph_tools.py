"""Spec tools on connectors (#95): typed arguments in, speech-friendly outcomes out."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import jsonschema
import pytest
import yaml

from ringbridge_agent.graph import speech
from ringbridge_agent.graph.engine import GraphState
from ringbridge_agent.graph.tools import PARAMETERS, ConnectorBackend, ToolOutcome, parameters
from ringbridge_core.spec import BUILTIN_TOOLS, AgentSpec

pytestmark = pytest.mark.anyio

EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "dental-clinic" / "agent.yaml"
IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2027, 1, 4, 15, 0, tzinfo=IST)  # a Monday afternoon
PRIYA = "+919800000001"  # in the example's fake CRM
RAVI = "+919800000002"  # booked Tuesday 10:00 in the example's fake calendar


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def spec(**connectors: Any) -> AgentSpec:
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    for kind, block in connectors.items():
        data["spec"]["connectors"][kind] = block
    return AgentSpec.model_validate(data)


def backend(caller: str | None = PRIYA, **connectors: Any) -> ConnectorBackend:
    return ConnectorBackend.for_spec(
        spec(**connectors), call_id="call-1", caller=caller, now=lambda: NOW
    )


class Calls:
    """Numbers tool calls the way the call's event reporter does."""

    def __init__(self, tools: ConnectorBackend) -> None:
        self.tools = tools
        self.n = 0
        self.state = GraphState(spec().spec.graph)

    async def __call__(self, tool: str, /, **arguments: Any) -> ToolOutcome:
        self.n += 1
        return await self.tools.call(tool, arguments, self.state, f"tc{self.n}")


# ---------------------------------------------------------------- schemas and speech


def test_every_builtin_tool_has_a_typed_schema() -> None:
    assert set(PARAMETERS) == set(BUILTIN_TOOLS)
    for name in BUILTIN_TOOLS:
        jsonschema.Draft202012Validator.check_schema(parameters(name))
    book = parameters("calendar.book")
    assert book["required"] == ["date", "time", "name"]
    assert book["additionalProperties"] is False
    assert parameters("message.send")["properties"]["channel"]["enum"] == [
        "sms",
        "email",
        "whatsapp",
    ]


def test_times_are_said_the_way_people_say_them() -> None:
    assert speech.clock(datetime(2027, 1, 5, 10, 30, tzinfo=IST), IST) == "10:30 am"
    assert speech.clock(datetime(2027, 1, 5, 12, 0, tzinfo=IST), IST) == "12 pm"
    assert speech.clock(datetime(2027, 1, 5, 0, 15, tzinfo=IST), IST) == "12:15 am"
    today = date(2027, 1, 4)
    assert speech.day(today, today) == "today, Monday 4 January"
    assert speech.day(date(2027, 1, 5), today) == "tomorrow, Tuesday 5 January"
    assert speech.day(date(2028, 1, 5), today) == "Wednesday 5 January 2028"
    assert speech.week(today, 3) == (
        "Tuesday 5 January is 2027-01-05; Wednesday 6 January is 2027-01-06; "
        "Thursday 7 January is 2027-01-07"
    )
    assert speech.day(date(2027, 1, 7), today) == "Thursday 7 January"
    assert speech.day(date(2028, 1, 7), today) == "Friday 7 January 2028"
    # UTC in, business time out.
    utc = datetime(2027, 1, 5, 4, 0, tzinfo=ZoneInfo("UTC"))
    assert speech.when(utc, IST, NOW) == "tomorrow, Tuesday 5 January at 9:30 am"
    assert speech.exact(utc, IST) == "[date 2027-01-05, time 09:30]"
    line = speech.today_line(NOW, IST)
    assert "Monday 4 January 2027 (2027-01-04)" in line
    assert "Thursday 7 January is 2027-01-07" in line
    assert "Monday 11 January is 2027-01-11" in line  # a week ahead, not today again


# ---------------------------------------------------------------- calendar


async def test_availability_lists_free_times_in_words_and_exact_values() -> None:
    call = Calls(backend())
    out = await call("calendar.availability", date="2027-01-05", to_time="11:30")
    assert out.ok
    assert out.say.startswith(
        "Free times: tomorrow, Tuesday 5 January at 9 am [date 2027-01-05, time 09:00];"
    )
    assert "10 am" not in out.say  # Ravi has it
    assert "tomorrow, Tuesday 5 January at 10:30 am [date 2027-01-05, time 10:30]" in out.say
    assert out.data is not None
    assert len(out.data["slots"]) == 4  # 9:00, 9:30, 10:30, 11:00 (Ravi has 10:00)


async def test_availability_on_a_closed_day_offers_another() -> None:
    out = await Calls(backend())("calendar.availability", date="2027-01-10")  # a Sunday
    assert out.ok
    assert out.say.startswith("Nothing is free between")


async def test_availability_in_the_past_asks_again() -> None:
    out = await Calls(backend())("calendar.availability", date="2027-01-04", to_time="12:00")
    assert not out.ok
    assert "already passed" in out.say


async def test_book_uses_the_caller_id_and_reports_the_appointment() -> None:
    tools = backend()
    out = await Calls(tools)(
        "calendar.book", date="2027-01-05", time="10:30", name="Priya Nair", service="cleaning"
    )
    assert out.ok
    assert (
        out.say == "Booked for Priya Nair, tomorrow, Tuesday 5 January at 10:30 am. "
        "Tell the caller it is confirmed."
    )
    assert out.data is not None
    appt = out.data["appointment"]
    assert appt["attendee"]["phone"] == PRIYA
    assert appt["start"] == "2027-01-05T10:30:00+05:30"
    assert appt["service"] == "cleaning"
    found = await calendar_of(tools).find_appointments(phone=PRIYA)
    assert [a.id for a in found] == [appt["id"]]


async def test_book_with_no_caller_id_needs_a_number_or_email() -> None:
    tools = backend(caller=None)
    call = Calls(tools)
    out = await call("calendar.book", date="2027-01-05", time="10:30", name="Sanjay Kumar")
    assert not out.ok
    assert out.say.startswith("There is no caller ID. Ask for their phone number and pass it.")
    booked = await calendar_of(tools).find_appointments(after=NOW)
    assert all(a.attendee.name != "Sanjay Kumar" for a in booked)
    given = await call(
        "calendar.book",
        date="2027-01-05",
        time="10:30",
        name="Sanjay Kumar",
        phone="+91 98222 23333",
    )
    assert given.ok
    assert given.data is not None
    assert given.data["appointment"]["attendee"]["phone"] == "+919822223333"


async def test_a_taken_time_comes_back_with_the_nearest_free_ones() -> None:
    out = await Calls(backend())("calendar.book", date="2027-01-05", time="10:00", name="Priya")
    assert not out.ok
    assert out.say.startswith(
        "tomorrow, Tuesday 5 January at 10 am is not free. The nearest free times are:"
    )
    assert "[date 2027-01-05, time 10:30]" in out.say
    assert "book only after the caller picks one" in out.say


async def test_booking_the_same_time_twice_in_a_call_is_not_a_clash() -> None:
    """The LLM may call book again for one confirmation, with a new tool call id."""
    tools = backend()
    call = Calls(tools)
    first = await call("calendar.book", date="2027-01-05", time="11:00", name="Priya Nair")
    again = await call("calendar.book", date="2027-01-05", time="11:00", name="Priya Nair")
    assert first.ok
    assert again.ok
    assert first.data == again.data
    assert len(await calendar_of(tools).find_appointments(phone=PRIYA)) == 1


async def test_the_idempotency_key_is_call_id_and_tool_call_id() -> None:
    tools = backend()
    state = GraphState(spec().spec.graph)
    args = {"date": "2027-01-05", "time": "11:00", "name": "Priya Nair"}
    first = await tools.call("calendar.book", args, state, "tc7")
    replay = await tools.call("calendar.book", args | {"time": "12:00"}, state, "tc7")
    # The same key returns the first result: a replayed tool call never books twice.
    assert replay.data == first.data


async def test_bad_arguments_are_sent_back_to_ask_the_caller() -> None:
    call = Calls(backend(caller=None))
    by_email = await call(
        "calendar.book", date="2027-01-05", time="11:00", name="Priya", email="p@example.com"
    )
    assert by_email.ok  # with no caller ID, a number or an email is enough
    bad_date = await call("calendar.book", date="next Tuesday", time="11:00", name="Priya")
    assert not bad_date.ok
    assert "'next Tuesday' is not a date as YYYY-MM-DD." in bad_date.say
    bad_phone = await call(
        "calendar.book", date="2027-01-05", time="11:30", name="Priya", phone="98000"
    )
    assert not bad_phone.ok
    assert "country code" in bad_phone.say
    missing = await call("calendar.book", date="2027-01-05", name="Priya")
    assert not missing.ok
    assert "The time is missing." in missing.say


async def test_reschedule_and_cancel_find_the_callers_appointment() -> None:
    tools = backend(caller=RAVI)
    call = Calls(tools)
    moved = await call("calendar.reschedule", new_date="2027-01-06", new_time="11:00")
    assert moved.ok
    assert moved.say == (
        "Moved from tomorrow, Tuesday 5 January at 10 am "
        "to Wednesday 6 January at 11 am. Tell the caller."
    )
    cancelled = await call("calendar.cancel")
    assert cancelled.ok
    assert cancelled.say.startswith("Cancelled the appointment Wednesday 6 January at 11 am")
    assert await calendar_of(tools).find_appointments(phone=RAVI) == []


async def test_reschedule_without_an_appointment_or_with_several() -> None:
    call = Calls(backend(caller=PRIYA))
    none = await call("calendar.reschedule", new_date="2027-01-06", new_time="11:00")
    assert not none.ok
    assert "No upcoming appointment was found under the number +919800000001" in none.say

    await call("calendar.book", date="2027-01-05", time="11:00", name="Priya Nair")
    await call("calendar.book", date="2027-01-07", time="11:00", name="Priya Nair")
    several = await call("calendar.cancel")
    assert not several.ok
    assert "more than one upcoming appointment" in several.say
    which = await call("calendar.cancel", date="2027-01-07")
    assert which.ok


async def test_an_unavailable_calendar_apologises_and_offers_a_call_back() -> None:
    call = Calls(backend(calendar={"provider": "fake", "options": {"fail": True}}))
    out = await call("calendar.availability", date="2027-01-05")
    assert not out.ok
    assert out.say == (
        "The booking system isn't responding right now. Apologise, do not say it was done, "
        "and offer that the team will call them back."
    )


# ---------------------------------------------------------------- CRM and messaging


async def test_lookup_contact_by_caller_id() -> None:
    found = await Calls(backend())("crm.lookup_contact")
    assert found.ok
    assert found.say == "Found: Priya Nair. Greet them by name."
    assert found.data is not None
    assert found.data["contact"]["email"] == "priya@example.com"

    unknown = await Calls(backend(caller="+919811111111"))("crm.lookup_contact")
    assert unknown.ok
    assert unknown.say.startswith("No record for them")

    hidden = await Calls(backend(caller="anonymous"))("crm.lookup_contact")
    assert not hidden.ok
    assert "no caller ID" in hidden.say


async def test_message_send_texts_the_caller_by_default() -> None:
    tools = backend()
    call = Calls(tools)
    sent = await call("message.send", channel="sms", body="See you tomorrow at 10:30 am.")
    assert sent.ok
    assert sent.say == "Sent by sms. Tell the caller it is on its way."
    messaging: Any = tools.providers["messaging"]
    assert [m.to for _, m in messaging.sent] == [PRIYA]

    no_address = await call("message.send", channel="email", body="Hi")
    assert not no_address.ok
    assert "email address" in no_address.say


async def test_a_channel_the_business_lacks_is_refused() -> None:
    call = Calls(backend(messaging={"provider": "fake", "options": {"channels": ["sms"]}}))
    out = await call("message.send", channel="whatsapp", body="Hi")
    assert not out.ok
    assert out.say == "Can't send by whatsapp; this business can send by sms."


# ---------------------------------------------------------------- not connected


async def test_tools_without_a_connector_say_so_honestly() -> None:
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    del data["spec"]["connectors"]
    tools = ConnectorBackend.for_spec(AgentSpec.model_validate(data), call_id="c")
    out = await Calls(tools)("calendar.book", date="2027-01-05", time="10:30", name="Priya")
    assert out.ok
    assert out.say.startswith("The calendar.book tool is not connected yet. Do not claim")
    assert out.data is None


async def test_a_connector_that_fails_to_build_leaves_only_its_tools_unconnected(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tools = backend(calendar={"provider": "no-such-connector"})
    assert set(tools.providers) == {"crm", "messaging"}
    assert "connector not built" in caplog.text
    call = Calls(tools)
    assert "not connected" in (await call("calendar.availability", date="2027-01-05")).say
    assert (await call("crm.lookup_contact")).say.startswith("Found: Priya Nair")
    await tools.aclose()


def calendar_of(tools: ConnectorBackend) -> Any:
    return tools.providers["calendar"]
