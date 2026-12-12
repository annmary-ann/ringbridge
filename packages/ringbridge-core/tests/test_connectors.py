"""Calendar connector types (ADR-0007): the shapes every calendar connector exchanges."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from ringbridge_core.connectors import (
    Attendee,
    AvailabilityQuery,
    Booking,
    ConnectorError,
    EventTypeRef,
    Slot,
)

NOW = datetime(2030, 1, 6, 9, 0, tzinfo=UTC)


def test_attendee_needs_a_way_to_reach_them() -> None:
    with pytest.raises(ValidationError, match="email or a phone"):
        Attendee(name="Asha")
    assert Attendee(name="Asha", phone="+919876543210").time_zone == "UTC"


def test_event_type_ref_accepts_one_identification_path() -> None:
    assert EventTypeRef.by_id("123").id == "123"
    assert EventTypeRef.by_slug("intro", username="asha").slug == "intro"
    assert EventTypeRef.by_slug("intro", team_slug="acme").team_slug == "acme"
    with pytest.raises(ValidationError, match="not both"):
        EventTypeRef(id="123", slug="intro", username="asha")
    with pytest.raises(ValidationError, match="needs a username"):
        EventTypeRef(slug="intro")
    with pytest.raises(ValidationError, match="needs an id"):
        EventTypeRef()


def test_slot_and_window_must_be_ordered() -> None:
    assert Slot(start=NOW, end=NOW + timedelta(minutes=30)).end is not None
    with pytest.raises(ValidationError, match="end must be after"):
        Slot(start=NOW, end=NOW)
    with pytest.raises(ValidationError, match="end must be after"):
        AvailabilityQuery(event_type=EventTypeRef.by_id("1"), start=NOW, end=NOW)


def test_booking_defaults_to_accepted() -> None:
    booking = Booking(booking_id="uid-1", start=NOW)
    assert booking.status == "accepted"
    assert booking.end is None


@pytest.mark.parametrize(
    ("status", "retryable"),
    [(None, True), (408, True), (429, True), (503, True), (400, False), (404, False)],
)
def test_connector_error_retryability(status: int | None, retryable: bool) -> None:
    error = ConnectorError("nope", status_code=status)
    assert error.retryable is retryable
    assert str(error) == "nope"
