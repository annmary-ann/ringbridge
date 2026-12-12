"""Signing and verifying outgoing webhooks (#31), by a sample receiver."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from ringbridge_core.webhooks import (
    SIGNATURE_HEADER,
    SIGNATURE_TOLERANCE_S,
    WebhookEnvelope,
    canonical_body,
    new_envelope,
    parse_signature_header,
    sign,
    signature_headers,
    verify,
)

SECRET = "test-signing-secret"
T0 = int(datetime(2026, 12, 12, 10, 0, tzinfo=UTC).timestamp())
PROJECT = uuid.UUID("00000000-0000-0000-0000-000000000001")


def envelope(type_: str = "call.started", **data: Any) -> WebhookEnvelope:
    return new_envelope(
        type_=type_,  # type: ignore[arg-type]
        project_id=PROJECT,
        call_id=uuid.UUID(int=7),
        created_at=datetime(2026, 12, 12, 10, 0, tzinfo=UTC),
        data=data or {"status": "in_progress"},
    )


class Receiver:
    """The sample receiver from docs/webhooks.md: verify first, then act on the event."""

    def __init__(self, secret: str) -> None:
        self.secret = secret
        self.events: list[dict[str, Any]] = []

    def handle(self, headers: dict[str, str], body: bytes, *, now: int) -> bool:
        if not verify(self.secret, headers.get(SIGNATURE_HEADER), body, now=now):
            return False
        self.events.append(json.loads(body))
        return True


def test_signed_body_verifies_at_a_sample_receiver() -> None:
    env = envelope()
    body = canonical_body(env)
    headers = signature_headers(SECRET, body, envelope=env, timestamp=T0)
    receiver = Receiver(SECRET)
    assert receiver.handle(headers, body, now=T0)
    assert receiver.events[0]["type"] == "call.started"
    assert receiver.events[0]["id"] == env.id
    assert headers["ringbridge-event"] == "call.started"


def test_every_event_type_round_trips() -> None:
    for type_ in ("call.started", "call.ended", "call.analyzed", "booking.created"):
        env = new_envelope(
            type_=type_,
            project_id=PROJECT,
            created_at=datetime(2026, 12, 12, 10, 0, tzinfo=UTC),
            data={"k": type_},
        )
        body = canonical_body(env)
        assert verify(SECRET, sign(SECRET, T0, body), body, now=T0)
        parsed = WebhookEnvelope.model_validate_json(body)
        assert parsed.type == type_


def test_tampered_body_wrong_secret_and_missing_header_are_refused() -> None:
    body = canonical_body(envelope())
    header = sign(SECRET, T0, body)
    assert verify(SECRET, header, body, now=T0)
    assert not verify(SECRET, header, body + b" ", now=T0)
    assert not verify("other-secret", header, body, now=T0)
    assert not verify(SECRET, None, body, now=T0)
    assert not verify(SECRET, "", body, now=T0)
    assert not verify(SECRET, "t=soon,v1=abc", body, now=T0)
    assert not verify(SECRET, "garbage", body, now=T0)


def test_stale_and_future_signatures_are_refused() -> None:
    body = canonical_body(envelope())
    stale = sign(SECRET, T0, body)
    assert not verify(SECRET, stale, body, now=T0 + SIGNATURE_TOLERANCE_S + 1)
    future = sign(SECRET, T0 + SIGNATURE_TOLERANCE_S + 1, body)
    assert not verify(SECRET, future, body, now=T0)
    # Exactly at the tolerance boundary still verifies.
    assert verify(SECRET, stale, body, now=T0 + SIGNATURE_TOLERANCE_S)


def test_signature_depends_on_timestamp_and_body_not_dict_order() -> None:
    a = envelope(b=2, a=1)
    b = envelope(b=2, a=1)
    assert canonical_body(a).replace(a.id.encode(), b"") == canonical_body(b).replace(
        b.id.encode(), b""
    )
    body = canonical_body(a)
    assert sign(SECRET, T0, body) != sign(SECRET, T0 + 1, body)
    timestamp, digest = parse_signature_header(sign(SECRET, T0, body))
    assert timestamp == T0
    assert len(digest) == 64


def test_parse_signature_header_rejects_malformed_values() -> None:
    with pytest.raises(ValueError, match="signature header"):
        parse_signature_header("v1=abc")
    with pytest.raises(ValueError, match="signature header"):
        parse_signature_header("t=notanumber,v1=abc")
