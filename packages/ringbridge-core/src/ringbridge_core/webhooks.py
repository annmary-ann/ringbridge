"""Outgoing webhook events and their signatures (#31).

The control plane POSTs a JSON envelope to each subscribed endpoint. The raw body is signed with
HMAC-SHA256 over `"{timestamp}." + body`, and the signature travels in the `ringbridge-signature`
header as `t=<unix seconds>,v1=<hex digest>`. Receivers verify the header against the raw body
they received (before parsing JSON), which proves the request came from this deployment and was
not altered in transit; the timestamp bounds how long a captured request stays valid. Delivery
is at-least-once, so receivers deduplicate on the envelope `id`.

The signing helpers live here, not in the server, so a receiver can use the same code the sender
used: `ringbridge_core.webhooks.verify(secret, header, raw_body)`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

WebhookEventType = Literal[
    "call.started", "call.ended", "call.analyzed", "booking.created", "callback.requested"
]

#: Every event type a webhook endpoint may subscribe to.
WEBHOOK_EVENT_TYPES: tuple[str, ...] = (
    "call.started",
    "call.ended",
    "call.analyzed",
    "booking.created",
    "callback.requested",
)

SIGNATURE_HEADER = "ringbridge-signature"
EVENT_HEADER = "ringbridge-event"
EVENT_ID_HEADER = "ringbridge-event-id"
IDEMPOTENCY_HEADER = "idempotency-key"

#: A signature older (or newer) than this many seconds is refused, so a captured request
#: cannot be replayed later.
SIGNATURE_TOLERANCE_S = 300


class WebhookEnvelope(BaseModel):
    """One webhook delivery's body: what happened, about which call, and the event's data."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(description="Unique per event; receivers deduplicate on this")
    type: WebhookEventType
    project_id: uuid.UUID
    call_id: uuid.UUID | None = None
    created_at: AwareDatetime
    data: dict[str, Any] = Field(default_factory=dict)


def new_envelope(
    *,
    type_: WebhookEventType,
    project_id: uuid.UUID,
    data: dict[str, Any],
    call_id: uuid.UUID | None = None,
    created_at: datetime | None = None,
) -> WebhookEnvelope:
    """An envelope for a fresh event, stamped now unless the caller knows when it happened."""
    return WebhookEnvelope(
        id=f"evt_{uuid.uuid4().hex}",
        type=type_,
        project_id=project_id,
        call_id=call_id,
        created_at=created_at or datetime.now(UTC),
        data=data,
    )


def canonical_body(envelope: WebhookEnvelope) -> bytes:
    """The exact bytes that are sent and signed: compact JSON with sorted keys."""
    raw = json.dumps(
        envelope.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return raw.encode("utf-8")


def _to_bytes(secret: str | bytes) -> bytes:
    return secret.encode("utf-8") if isinstance(secret, str) else secret


def sign(secret: str | bytes, timestamp: int, body: bytes) -> str:
    """The `ringbridge-signature` header value for `body` at `timestamp` (unix seconds)."""
    signed = f"{timestamp}.".encode() + body
    digest = hmac.new(_to_bytes(secret), signed, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def parse_signature_header(header: str) -> tuple[int, str]:
    """Split a signature header into `(timestamp, hex digest)`. Raises ValueError if malformed."""
    parts = dict(part.split("=", 1) for part in header.split(",") if "=" in part)
    timestamp = parts.get("t", "")
    digest = parts.get("v1", "")
    if not timestamp.isdigit() or not digest:
        raise ValueError("signature header must look like 't=<unix seconds>,v1=<hex digest>'")
    return int(timestamp), digest


def verify(
    secret: str | bytes,
    header: str | None,
    body: bytes,
    *,
    now: int | None = None,
    tolerance_s: int = SIGNATURE_TOLERANCE_S,
) -> bool:
    """True when `header` is a fresh, valid signature of `body` under `secret`.

    `body` must be the raw request bytes, exactly as received: re-serialising parsed JSON would
    change the bytes and fail the check.
    """
    if not header:
        return False
    try:
        timestamp, expected = parse_signature_header(header)
    except ValueError:
        return False
    current = int(time.time()) if now is None else now
    if abs(current - timestamp) > tolerance_s:
        return False
    signed = f"{timestamp}.".encode() + body
    actual = hmac.new(_to_bytes(secret), signed, hashlib.sha256).hexdigest()
    return hmac.compare_digest(actual, expected)


def signature_headers(
    secret: str | bytes,
    body: bytes,
    *,
    envelope: WebhookEnvelope | None = None,
    idem_key: str | None = None,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Headers for one delivery attempt: signature, event identification and idempotency."""
    headers = {
        "content-type": "application/json",
        SIGNATURE_HEADER: sign(secret, int(time.time()) if timestamp is None else timestamp, body),
    }
    if envelope is not None:
        headers[EVENT_HEADER] = envelope.type
        headers[EVENT_ID_HEADER] = envelope.id
    if idem_key is not None:
        headers[IDEMPOTENCY_HEADER] = idem_key
    return headers
