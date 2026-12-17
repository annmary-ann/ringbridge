"""Signed outgoing webhooks, delivered through the outbox (#31, ADR-0010; `outbox.py`).

Producers (call ingestion, and later the post-call workflow) call the `enqueue_*` helpers inside
the same transaction that writes the underlying fact, so an event and its deliveries are stored
together or not at all. One outbox row is written per subscribed endpoint, snapshotting the
destination URL and signing secret. The outbox dispatcher then calls `deliver` for each due
row: a POST signed with HMAC-SHA256 over `"{timestamp}." + body` (see
`ringbridge_core.webhooks`). Delivery is at-least-once: a crash mid-request leaves the row
claimed until its lease ends, and the retry carries the same envelope `id` and
`idempotency-key`, so receivers can deduplicate.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ringbridge_core.events import CallEnded, CallStarted, ToolResult
from ringbridge_core.webhooks import (
    WebhookEnvelope,
    canonical_body,
    new_envelope,
    signature_headers,
)
from ringbridge_server import egress
from ringbridge_server.models import Call, OutboxEvent, WebhookEndpoint
from ringbridge_server.outbox import Claimed, Context, DeliveryError

log = logging.getLogger("ringbridge.webhooks")

BOOKING_TOOL = "calendar.book"


# ------------------------------------------------------------------ payloads


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _call_data(call: Call) -> dict[str, Any]:
    return {
        "call_id": str(call.id),
        "direction": call.direction,
        "status": call.status,
        "from_number": call.from_number,
        "to_number": call.to_number,
        "livekit_room": call.livekit_room,
        "trace_id": call.trace_id,
        "agent_version_id": str(call.agent_version_id) if call.agent_version_id else None,
        "phone_number_id": str(call.phone_number_id) if call.phone_number_id else None,
        "started_at": _iso(call.started_at),
        "answered_at": _iso(call.answered_at),
        "ended_at": _iso(call.ended_at),
        "end_reason": call.end_reason,
    }


# ------------------------------------------------------------------ enqueue


async def enqueue_event(
    session: AsyncSession, envelope: WebhookEnvelope, *, aggregate_id: str | None = None
) -> int:
    """Write one outbox row per enabled endpoint subscribed to `envelope.type`.

    Returns how many rows were written. Re-enqueueing the same envelope for the same endpoint is
    a no-op (the idempotency key already exists), so producers may retry safely.
    """
    endpoints = list(
        await session.scalars(
            select(WebhookEndpoint).where(
                WebhookEndpoint.project_id == envelope.project_id,
                WebhookEndpoint.enabled.is_(True),
            )
        )
    )
    subscribed = [e for e in endpoints if not e.events or envelope.type in e.events]
    if not subscribed:
        return 0
    rows = [
        {
            "project_id": envelope.project_id,
            "aggregate_type": "call" if envelope.call_id is not None else "project",
            "aggregate_id": aggregate_id or (str(envelope.call_id) if envelope.call_id else None),
            "connector": "webhook",
            "event_type": envelope.type,
            "payload": envelope.model_dump(mode="json"),
            "url": endpoint.url,
            "signing_secret": endpoint.signing_secret,
            "idem_key": f"webhook:{endpoint.id}:{envelope.id}",
        }
        for endpoint in subscribed
    ]
    inserted = await session.scalars(
        insert(OutboxEvent)
        .values(rows)
        .on_conflict_do_nothing(index_elements=["idem_key"])
        .returning(OutboxEvent.id)
    )
    return len(list(inserted))


async def enqueue_call_started(session: AsyncSession, call: Call, event: CallStarted) -> int:
    """`call.started` for a call the worker just reported as answered."""
    envelope = new_envelope(
        type_="call.started",
        project_id=call.project_id,
        call_id=call.id,
        created_at=event.occurred_at,
        data=_call_data(call),
    )
    return await enqueue_event(session, envelope)


async def enqueue_call_ended(session: AsyncSession, call: Call, event: CallEnded) -> int:
    """`call.ended` for a call the worker just reported as finished."""
    data = _call_data(call) | {"reason": event.reason}
    envelope = new_envelope(
        type_="call.ended",
        project_id=call.project_id,
        call_id=call.id,
        created_at=event.occurred_at,
        data=data,
    )
    return await enqueue_event(session, envelope)


async def enqueue_call_ended_by_server(session: AsyncSession, call: Call) -> int:
    """`call.ended` when the server closed the call itself (e.g. a LiveKit webhook)."""
    envelope = new_envelope(
        type_="call.ended",
        project_id=call.project_id,
        call_id=call.id,
        created_at=call.ended_at,
        data=_call_data(call) | {"reason": call.end_reason},
    )
    return await enqueue_event(session, envelope)


def booking_of(result: ToolResult) -> dict[str, Any] | None:
    """The appointment a successful `calendar.book` tool result booked, or None."""
    if result.name != BOOKING_TOOL or not result.ok or not isinstance(result.result, dict):
        return None
    appointment = result.result.get("appointment")
    return appointment if isinstance(appointment, dict) else None


async def enqueue_booking_created(session: AsyncSession, call: Call, result: ToolResult) -> int:
    """`booking.created` for a booking a connector made on a call (#95).

    Only for a `calendar.book` result that carries the connector's appointment: the runtime
    reports a successful booking as `{"text": ..., "appointment": {...}}`. A plain-text result
    (the tool answering that it isn't connected) is not a booking.
    """
    data: dict[str, Any] = {
        "call_id": str(call.id),
        "tool_call_id": result.tool_call_id,
        "tool_name": result.name,
        "booking": booking_of(result),
    }
    envelope = new_envelope(
        type_="booking.created",
        project_id=call.project_id,
        call_id=call.id,
        created_at=result.occurred_at,
        data=data,
    )
    return await enqueue_event(session, envelope)


async def enqueue_call_analyzed(
    session: AsyncSession,
    call: Call,
    analysis: dict[str, Any],
    *,
    occurred_at: datetime | None = None,
) -> int:
    """`call.analyzed` once post-call extraction has written its outcome for a call.

    `postcall.py` calls this inside the transaction that stores the outcome, with the validated
    fields (summary, outcome, ...) as `analysis`.
    """
    data: dict[str, Any] = {"call_id": str(call.id), "analysis": analysis}
    envelope = new_envelope(
        type_="call.analyzed",
        project_id=call.project_id,
        call_id=call.id,
        created_at=occurred_at,
        data=data,
    )
    return await enqueue_event(session, envelope)


# ------------------------------------------------------------------ delivery


async def deliver(row: Claimed, ctx: Context) -> dict[str, Any]:
    """POST one webhook, signed. Retried by the outbox on a network error or a non-2xx reply;
    a destination the egress guard refuses is dead-lettered, since retrying can't help."""
    if row.url is None or row.signing_secret is None:  # pragma: no cover - a CHECK prevents it
        raise DeliveryError("webhook row without a URL or secret", retry=False)
    envelope = WebhookEnvelope.model_validate(row.payload)
    body = canonical_body(envelope)
    headers = signature_headers(
        row.signing_secret,
        body,
        envelope=envelope,
        idem_key=row.idem_key,
        timestamp=int(ctx.now.timestamp()),
    )
    try:
        response = await ctx.http.post(row.url, content=body, headers=headers)
    except egress.BlockedDestinationError as e:
        log.warning(
            "webhook destination blocked",
            extra={"event_id": envelope.id, "event_type": envelope.type, "error": str(e)},
        )
        raise DeliveryError(f"blocked destination: {e}", retry=False) from e
    except httpx.HTTPError as e:
        raise DeliveryError(f"{type(e).__name__}: {e}", retry=True) from e
    if not 200 <= response.status_code < 300:
        raise DeliveryError(f"HTTP {response.status_code}", retry=True)
    return {"status_code": response.status_code}
