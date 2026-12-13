"""Signed outgoing webhooks, delivered through the outbox (#31, ADR-0010).

Producers (call ingestion, and later the post-call workflow) call the `enqueue_*` helpers inside
the same transaction that writes the underlying fact, so an event and its deliveries are stored
together or not at all. One outbox row is written per subscribed endpoint, snapshotting the
destination URL and signing secret. The dispatcher then POSTs each due row, signed with
HMAC-SHA256 over `"{timestamp}." + body` (see `ringbridge_core.webhooks`), retrying with
exponential backoff and dead-lettering after `max_attempts`. Delivery is at-least-once: a crash
mid-request leaves the row pending, and the retry carries the same envelope `id` and
`idempotency-key`, so receivers can deduplicate.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ringbridge_core.events import CallEnded, CallStarted, ToolResult
from ringbridge_core.webhooks import (
    WebhookEnvelope,
    canonical_body,
    new_envelope,
    signature_headers,
)
from ringbridge_server import egress
from ringbridge_server.models import Call, OutboxEvent, WebhookEndpoint

log = logging.getLogger("ringbridge.webhooks")

BOOKING_TOOL = "calendar.book"

DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_TIMEOUT_S = 10.0
DEFAULT_BACKOFF_BASE_S = 30.0
BACKOFF_CAP_S = 3600.0
BATCH_SIZE = 50


@dataclass
class DispatchReport:
    delivered: int = 0
    retried: int = 0
    dead: int = 0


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

    The post-call workflow does not exist yet; when it lands it calls this inside the same
    transaction that stores the outcome, with the extracted fields (summary, outcome, ...) as
    `analysis`.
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


# ------------------------------------------------------------------ dispatch


def _backoff_s(attempts: int, base_s: float) -> float:
    return float(min(BACKOFF_CAP_S, base_s * 2 ** max(attempts - 1, 0)))


async def dispatch_pending(
    maker: async_sessionmaker[AsyncSession],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    now: datetime | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    backoff_base_s: float = DEFAULT_BACKOFF_BASE_S,
    batch_size: int = BATCH_SIZE,
    allow_private: bool = False,
) -> DispatchReport:
    """Deliver every due outbox row once. Rows are claimed with `FOR UPDATE SKIP LOCKED`, so
    several dispatchers can run at once without delivering the same row twice concurrently.

    Without a `transport`, deliveries go through `egress.guarded_transport`, which refuses
    non-public destinations unless `allow_private`; a refused row is dead-lettered at once."""
    current = now or datetime.now(UTC)
    report = DispatchReport()
    async with maker() as session, session.begin():
        rows = list(
            await session.scalars(
                select(OutboxEvent)
                .where(
                    OutboxEvent.status == "pending",
                    OutboxEvent.next_attempt_at <= current,
                )
                .order_by(OutboxEvent.next_attempt_at, OutboxEvent.created_at)
                .limit(batch_size)
                .with_for_update(skip_locked=True)
            )
        )
        if not rows:
            return report
        if transport is None:
            transport = egress.guarded_transport(allow_private=allow_private)
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
            for row in rows:
                await _deliver(client, row, current, report, max_attempts, backoff_base_s)
    log.info(
        "webhook dispatch",
        extra={"delivered": report.delivered, "retried": report.retried, "dead": report.dead},
    )
    return report


async def _deliver(
    client: httpx.AsyncClient,
    row: OutboxEvent,
    now: datetime,
    report: DispatchReport,
    max_attempts: int,
    backoff_base_s: float,
) -> None:
    envelope = WebhookEnvelope.model_validate(row.payload)
    body = canonical_body(envelope)
    headers = signature_headers(
        row.signing_secret,
        body,
        envelope=envelope,
        idem_key=row.idem_key,
        timestamp=int(now.timestamp()),
    )
    error: str | None = None
    try:
        response = await client.post(row.url, content=body, headers=headers)
        if 200 <= response.status_code < 300:
            row.status = "delivered"
            row.delivered_at = now
            row.last_error = None
            row.attempts += 1
            report.delivered += 1
            return
        error = f"HTTP {response.status_code}"
    except httpx.HTTPError as e:
        error = f"{type(e).__name__}: {e}"
    except egress.BlockedDestinationError as e:
        # Retrying cannot help: the destination is refused, not unreachable.
        row.attempts += 1
        row.last_error = f"blocked destination: {e}"[:2000]
        row.status = "dead"
        report.dead += 1
        log.warning(
            "webhook destination blocked",
            extra={"event_id": envelope.id, "event_type": envelope.type, "error": str(e)},
        )
        return
    row.attempts += 1
    row.last_error = error[:2000] if error else None
    if row.attempts >= max_attempts:
        row.status = "dead"
        report.dead += 1
        log.warning(
            "webhook delivery dead-lettered",
            extra={
                "event_id": envelope.id,
                "event_type": envelope.type,
                "attempts": row.attempts,
                "error": row.last_error,
            },
        )
    else:
        row.status = "pending"
        row.next_attempt_at = now + timedelta(seconds=_backoff_s(row.attempts, backoff_base_s))
        report.retried += 1


async def run_forever(
    maker: async_sessionmaker[AsyncSession],
    interval_s: float,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    backoff_base_s: float = DEFAULT_BACKOFF_BASE_S,
    allow_private: bool = False,
) -> None:
    """Dispatch now, then every `interval_s`. Failures are logged; the loop keeps going."""
    while True:
        try:
            await dispatch_pending(
                maker,
                max_attempts=max_attempts,
                timeout_s=timeout_s,
                backoff_base_s=backoff_base_s,
                allow_private=allow_private,
            )
        except Exception:
            log.exception("webhook dispatch failed")
        await asyncio.sleep(interval_s)
