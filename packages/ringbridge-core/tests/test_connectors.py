from datetime import UTC, date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from ringbridge_core.connectors import (
    KINDS,
    AvailabilityQuery,
    BookingRequest,
    ConfigError,
    ConnectorContext,
    ConnectorFactory,
    ContactInput,
    Kind,
    OpeningHours,
    Registry,
    TimeSlot,
    UnavailableError,
    e164,
)
from ringbridge_core.connectors.errors import ConnectorError
from ringbridge_core.spec import load_text
from ringbridge_core.spec.models import ConnectorRef

KOCHI = ZoneInfo("Asia/Kolkata")


def test_e164_normalises_what_people_write() -> None:
    assert e164("+91 98765-43210") == "+919876543210"
    assert e164("0091 (98765) 43210") == "+919876543210"
    for bad in ("98765 43210", "+0123456789", "+1 555", "call me"):
        with pytest.raises(ValueError, match="international"):
            e164(bad)


def test_models_validate() -> None:
    now = datetime(2027, 1, 4, 9, tzinfo=UTC)
    with pytest.raises(ValidationError, match="end after"):
        TimeSlot(start=now, end=now)
    with pytest.raises(ValidationError, match="end must be after"):
        AvailabilityQuery(start=now, end=now)
    with pytest.raises(ValidationError, match="timezone"):
        AvailabilityQuery(start=datetime(2027, 1, 4), end=datetime(2027, 1, 5))
    with pytest.raises(ValidationError, match="phone number or an email"):
        ContactInput(name="Nobody")
    assert ContactInput(phone="+1 555 0100 111").phone == "+15550100111"
    req = BookingRequest(start=now, duration_min=45, attendee={"name": "A"})
    assert req.end.minute == 45
    assert TimeSlot(start=now, end=req.end).duration.seconds == 45 * 60


def test_opening_hours() -> None:
    h = OpeningHours.parse(
        {"mon-fri": "09:00-17:00", "fri": "09:00-13:00", "sat-sun": "closed"}, KOCHI
    )
    assert h.by_weekday[0] == (time(9), time(17))
    assert h.by_weekday[4] == (time(9), time(13))  # later keys win
    assert 5 not in h.by_weekday
    wrap = OpeningHours.parse({"sat-mon": "10:00-12:00"}, KOCHI)
    assert sorted(wrap.by_weekday) == [0, 5, 6]
    assert len(OpeningHours.parse({}, KOCHI).by_weekday) == 7  # default: open every day

    monday = datetime(2027, 1, 4, tzinfo=KOCHI)
    windows = list(h.windows(monday.replace(hour=12), monday.replace(day=9)))
    assert [(lo.date(), lo.hour, hi.hour) for lo, hi in windows] == [
        (date(2027, 1, 4), 12, 17),
        (date(2027, 1, 5), 9, 17),
        (date(2027, 1, 6), 9, 17),
        (date(2027, 1, 7), 9, 17),
        (date(2027, 1, 8), 9, 13),
    ]
    assert h.is_open(monday.replace(hour=9), monday.replace(hour=10))
    assert not h.is_open(monday.replace(hour=16, minute=30), monday.replace(hour=17, minute=30))


def test_errors_say_whether_to_retry() -> None:
    assert UnavailableError("down").retryable
    assert not ConnectorError("x").retryable


class Toy(ConnectorFactory):
    id = "toy"
    kinds = frozenset({"crm"})

    def __init__(self, returns: Any = None) -> None:
        self.returns = returns

    def create(self, kind: Kind, ref: ConnectorRef, ctx: ConnectorContext) -> Any:
        return self.returns


def test_registry_rejects_bad_factories() -> None:
    bad_id, no_kinds, unknown_kind = Toy(), Toy(), Toy()
    bad_id.id = "Toy!"
    no_kinds.kinds = frozenset()
    unknown_kind.kinds = frozenset({"fax"})  # type: ignore[arg-type]
    for f in (bad_id, no_kinds, unknown_kind):
        with pytest.raises(ConfigError):
            Registry([f])
    with pytest.raises(ConfigError, match="both called"):
        Registry([Toy(), Toy()])


def test_registry_checks_kind_options_and_protocol() -> None:
    reg = Registry([Toy(returns=object())])
    assert reg.ids() == ["toy"]
    assert reg.ids("calendar") == []
    ref = ConnectorRef(provider="toy")
    assert "not a calendar connector" in reg.problems("calendar", ref)[0]
    assert "no connector 'nope'" in reg.problems("crm", ConnectorRef(provider="nope"))[0]
    assert reg.problems("crm", ConnectorRef(provider="toy", options={"x": 1}))
    with pytest.raises(ConfigError, match="not a CRMProvider"):
        reg.build("crm", ref, ConnectorContext())


def test_discover_finds_the_builtin_fake() -> None:
    reg = Registry.discover()
    assert "fake" in reg.ids()
    assert {k for k in KINDS if "fake" in reg.ids(k)} == set(KINDS)
    assert [f.id for f in reg] == sorted(f.id for f in reg)


def test_context() -> None:
    c = ConnectorContext(env={"KEY": "v"}, timezone="Asia/Kolkata", hours={"mon": "09:00-10:00"})
    assert c.secret("KEY") == "v"
    with pytest.raises(ConfigError, match="MISSING"):
        c.secret("MISSING")
    assert c.tz == KOCHI
    assert list(c.opening_hours.by_weekday) == [0]
    assert c.now().tzinfo is not None


SPEC = """
apiVersion: ringbridge.dev/v1alpha1
kind: Agent
metadata: { name: shop }
spec:
  language: { default: en-IN }
  voice:
    stt: { provider: fake }
    llm: { provider: fake }
    tts: { provider: fake }
  persona: You are helpful.
  disclosures: { greeting: "Hi, I'm an AI assistant and this call is recorded." }
  business: { timezone: Asia/Kolkata, hours: { mon-sat: "09:00-18:00" } }
  CONNECTORS
  graph:
    start: book
    nodes:
      book:
        goal: Book them in.
        tools: [calendar.availability, calendar.book, crm.lookup_contact, call.end]
        guardrails: [{ confirm_before: calendar.book }]
"""


def test_spec_warns_about_tools_without_a_connector() -> None:
    report = load_text(SPEC.replace("CONNECTORS", ""))
    assert report.ok
    warned = [i.message for i in report.issues if "connector" in i.message]
    assert len(warned) == 3
    assert "spec.connectors.calendar" in warned[0]
    assert "spec.connectors.crm" in warned[2]


def test_spec_with_connectors_is_checked_against_the_registry() -> None:
    connectors = (
        "connectors: { calendar: { provider: fake, options: { slot_minutes: 15 } }, "
        "crm: { provider: hubspot } }"
    )
    report = load_text(SPEC.replace("CONNECTORS", connectors))
    assert report.ok
    assert report.spec is not None
    assert not [i for i in report.issues if "needs a" in i.message]
    ref = report.spec.spec.connectors.calendar
    assert ref is not None
    assert ref.options == {"slot_minutes": 15}
    ctx = ConnectorContext.for_spec(report.spec, env={})
    assert ctx.timezone == "Asia/Kolkata"
    assert ctx.hours == {"mon-sat": "09:00-18:00"}
    issues = Registry.discover().check_spec(report.spec)
    assert [(i.path, i.severity) for i in issues] == [(("spec", "connectors", "crm"), "error")]
    assert "no connector 'hubspot'" in issues[0].message
