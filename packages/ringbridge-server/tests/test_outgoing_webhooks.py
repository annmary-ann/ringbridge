"""Signed outgoing webhooks (#31): events land in the outbox and reach a sample receiver.

The sample receiver is an httpx MockTransport handler that does what docs/webhooks.md tells
users to do: verify the HMAC signature over the raw body before trusting the event. A delivery
only counts in these tests when the receiver accepted the signature.
"""

from __future__ import annotations

import base64
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from google.protobuf.json_format import MessageToJson
from livekit import api
from livekit.protocol.models import Room
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from ringbridge_core.webhooks import SIGNATURE_HEADER, verify
from ringbridge_server import outbox, webhooks, worker_auth
from ringbridge_server.db import make_sessionmaker
from ringbridge_server.models import Call, OutboxEvent

pytestmark = [pytest.mark.anyio, pytest.mark.integration]

AUTH = {"authorization": f"Bearer {worker_auth.issue('test-worker-token', 3600).token}"}
SECRET = "receiver-signing-secret"
URL = "https://receiver.example/webhooks"
T0 = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
LIVEKIT_SECRET = "devsecret-devsecret-devsecret-devsecret"


class Receiver:
    """Verifies signatures like a real receiver; `status` is what it answers when signed."""

    def __init__(self, secret: str = SECRET) -> None:
        self.secret = secret
        self.status = 200
        self.requests: list[httpx.Request] = []
        self.events: list[dict[str, Any]] = []
        self.rejected = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not verify(self.secret, request.headers.get(SIGNATURE_HEADER), request.content):
            self.rejected += 1
            return httpx.Response(400, json={"error": "bad signature"})
        self.events.append(json.loads(request.content))
        return httpx.Response(self.status, json={})


async def _endpoint(client: httpx.AsyncClient, **overrides: Any) -> dict[str, Any]:
    body = {"url": URL, "secret": SECRET} | overrides
    r = await client.post("/v1/webhook-endpoints", json=body)
    assert r.status_code == 201, r.text
    created: dict[str, Any] = r.json()
    return created


async def _call(client: httpx.AsyncClient, room: str = "room-1") -> str:
    r = await client.post(
        "/internal/calls", json={"direction": "inbound", "livekit_room": room}, headers=AUTH
    )
    assert r.status_code in (200, 201), r.text
    return str(r.json()["id"])


def _at(seconds: float) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat()


async def _send(client: httpx.AsyncClient, call_id: str, *events: dict[str, Any]) -> Any:
    r = await client.post(
        f"/internal/calls/{call_id}/events", json={"events": list(events)}, headers=AUTH
    )
    assert r.status_code == 200, r.text
    return r.json()


def _ev(event_id: str, seq: int, seconds: float, type_: str, **fields: Any) -> dict[str, Any]:
    return {"event_id": event_id, "seq": seq, "occurred_at": _at(seconds), "type": type_} | fields


async def _dispatch(engine: AsyncEngine, receiver: Receiver, **kwargs: Any) -> Any:
    return await outbox.dispatch_pending(
        make_sessionmaker(engine), transport=httpx.MockTransport(receiver), **kwargs
    )


async def _outbox(engine: AsyncEngine) -> list[OutboxEvent]:
    maker: async_sessionmaker[Any] = make_sessionmaker(engine)
    async with maker() as session:
        return list(await session.scalars(select(OutboxEvent).order_by(OutboxEvent.created_at)))


async def test_endpoint_crud_and_the_secret_is_never_returned(
    client: httpx.AsyncClient,
) -> None:
    created = await _endpoint(client, events=["call.ended"])
    assert created["url"] == URL
    assert created["events"] == ["call.ended"]
    assert "secret" not in created
    assert SECRET not in json.dumps(created)

    listed = (await client.get("/v1/webhook-endpoints")).json()
    assert [e["id"] for e in listed] == [created["id"]]
    assert (await client.get(f"/v1/webhook-endpoints/{created['id']}")).json() == created

    patched = (
        await client.patch(f"/v1/webhook-endpoints/{created['id']}", json={"enabled": False})
    ).json()
    assert patched["enabled"] is False
    assert "secret" not in patched

    deleted = await client.delete(f"/v1/webhook-endpoints/{created['id']}")
    assert deleted.status_code == 204
    assert (await client.get(f"/v1/webhook-endpoints/{created['id']}")).status_code == 404
    assert (await client.delete(f"/v1/webhook-endpoints/{created['id']}")).status_code == 404


async def test_bad_endpoints_are_rejected(client: httpx.AsyncClient) -> None:
    for body in (
        {"url": "ftp://x.example/hook", "secret": SECRET},
        {"url": URL, "secret": "short"},
        {"url": URL, "secret": SECRET, "events": ["call.exploded"]},
        {"url": URL, "secret": SECRET, "extra": 1},
    ):
        assert (await client.post("/v1/webhook-endpoints", json=body)).status_code == 422


async def test_call_started_and_ended_arrive_signed_at_the_receiver(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    await _endpoint(client)
    receiver = Receiver()
    call_id = await _call(client)
    await _send(
        client,
        call_id,
        _ev("s", 0, 0, "call.started", from_number="+919800000001", to_number="+914842000123"),
    )
    report = await _dispatch(engine, receiver)
    assert (report.delivered, report.retried, report.dead) == (1, 0, 0)
    assert receiver.rejected == 0
    assert [e["type"] for e in receiver.events] == ["call.started"]
    started = receiver.events[0]
    assert started["call_id"] == call_id
    assert started["data"]["from_number"] == "+919800000001"
    assert started["data"]["status"] == "in_progress"
    request = receiver.requests[0]
    assert request.headers["ringbridge-event"] == "call.started"
    assert request.headers["ringbridge-event-id"] == started["id"]
    assert request.headers["idempotency-key"].endswith(started["id"])

    # Nothing is redelivered once delivered.
    assert (await _dispatch(engine, receiver)).delivered == 0
    assert len(receiver.requests) == 1

    await _send(client, call_id, _ev("e", 1, 60, "call.ended", reason="caller_hangup"))
    await _dispatch(engine, receiver)
    assert [e["type"] for e in receiver.events] == ["call.started", "call.ended"]
    ended = receiver.events[1]
    assert ended["data"]["status"] == "completed"
    assert ended["data"]["reason"] == "caller_hangup"

    # A retried batch does not produce a second delivery.
    await _send(
        client,
        call_id,
        _ev("s", 0, 0, "call.started"),
        _ev("e", 1, 60, "call.ended", reason="caller_hangup"),
    )
    await _dispatch(engine, receiver)
    assert len(receiver.events) == 2

    rows = await _outbox(engine)
    assert [(r.event_type, r.status, r.attempts) for r in rows] == [
        ("call.started", "delivered", 1),
        ("call.ended", "delivered", 1),
    ]
    assert all(r.connector == "webhook" and r.delivered_at is not None for r in rows)


async def test_subscription_filter_and_disabled_endpoints(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    await _endpoint(client, events=["call.ended"])
    receiver = Receiver()
    call_id = await _call(client)
    await _send(client, call_id, _ev("s", 0, 0, "call.started"))
    await _dispatch(engine, receiver)
    assert receiver.events == []
    assert receiver.requests == []

    await _send(client, call_id, _ev("e", 1, 30, "call.ended", reason="caller_hangup"))
    await _dispatch(engine, receiver)
    assert [e["type"] for e in receiver.events] == ["call.ended"]

    # A disabled endpoint stops receiving new events.
    endpoints = (await client.get("/v1/webhook-endpoints")).json()
    await client.patch(f"/v1/webhook-endpoints/{endpoints[0]['id']}", json={"enabled": False})
    other = await _call(client, "room-2")
    await _send(client, other, _ev("e2", 0, 0, "call.ended", reason="caller_hangup"))
    await _dispatch(engine, receiver)
    assert len(receiver.events) == 1


async def test_a_book_tool_result_does_not_announce_a_booking(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    """A book tool with no connector answers `ok=true` in plain text ("not connected"):
    that is not a booking, so no `booking.created`."""
    await _endpoint(client)
    receiver = Receiver()
    call_id = await _call(client)
    await _send(
        client,
        call_id,
        _ev(
            "tr-ok",
            0,
            6,
            "tool_result",
            tool_call_id="x1",
            name="calendar.book",
            ok=True,
            result="The calendar.book tool is not connected yet.",
        ),
    )
    await _dispatch(engine, receiver)
    assert receiver.events == []


APPOINTMENT = {
    "id": "appt-1",
    "start": "2027-01-05T10:30:00+05:30",
    "end": "2027-01-05T11:00:00+05:30",
    "attendee": {"name": "Priya Nair", "phone": "+919800000001", "email": None},
    "service": "cleaning",
    "notes": None,
    "status": "booked",
}


async def test_booking_created_when_a_connector_booked(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    """The runtime reports a real booking as {"text", "appointment"} (#95); only that counts."""
    await _endpoint(client, events=["booking.created"])
    receiver = Receiver()
    call_id = await _call(client)
    booked = {"text": "Booked for Priya Nair, tomorrow at 10:30 am.", "appointment": APPOINTMENT}
    await _send(
        client,
        call_id,
        _ev("s", 0, 0, "call.started"),
        _ev("tr-taken", 1, 5, "tool_result", tool_call_id="tc4", name="calendar.book", ok=False,
            error="tomorrow at 10 am is not free."),
        _ev("tr-slots", 2, 5.5, "tool_result", tool_call_id="tc5",
            name="calendar.availability", ok=True, result={"text": "Free times: ...",
                                                           "slots": []}),
        _ev("tr-ok", 3, 6, "tool_result", tool_call_id="tc6", name="calendar.book", ok=True,
            result=booked),
    )  # fmt: skip
    await _dispatch(engine, receiver)
    assert [e["type"] for e in receiver.events] == ["booking.created"]
    data = receiver.events[0]["data"]
    assert data["call_id"] == call_id
    assert data["tool_call_id"] == "tc6"
    assert data["booking"] == APPOINTMENT
    assert receiver.events[0]["created_at"] == "2026-12-12T10:00:06Z"


async def test_local_and_private_urls_are_refused_at_registration(
    client: httpx.AsyncClient,
) -> None:
    for url in (
        "http://localhost:8088/internal/calls",
        "http://api.localhost/hook",
        "http://127.0.0.1/hook",
        "http://10.0.0.5/hook",
        "http://169.254.169.254/latest/meta-data",
        "http://[::1]/hook",
    ):
        r = await client.post("/v1/webhook-endpoints", json={"url": url, "secret": SECRET})
        assert r.status_code == 422, url
        assert "RINGBRIDGE_WEBHOOK_ALLOW_PRIVATE" in r.text

    created = await _endpoint(client)
    r = await client.patch(
        f"/v1/webhook-endpoints/{created['id']}", json={"url": "http://192.168.1.1/hook"}
    )
    assert r.status_code == 422


async def test_a_destination_that_turns_out_private_is_dead_lettered_unsent(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    """Names are checked when delivering; a refused destination is never retried."""
    await _endpoint(client)
    call_id = await _call(client)
    await _send(client, call_id, _ev("s", 0, 0, "call.started"))
    maker: async_sessionmaker[Any] = make_sessionmaker(engine)
    async with maker() as session, session.begin():
        row = (await session.scalars(select(OutboxEvent))).one()
        row.url = "http://169.254.169.254/latest/meta-data"

    report = await outbox.dispatch_pending(maker)  # the real, guarded transport
    assert (report.delivered, report.retried, report.dead) == (0, 0, 1)
    row = (await _outbox(engine))[0]
    assert row.status == "dead"
    assert (row.last_error or "").startswith("blocked destination:")


async def test_call_analyzed_from_the_enqueue_helper(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    """The post-call workflow does not exist yet; this is the call it will make (#31)."""
    await _endpoint(client, events=["call.analyzed"])
    receiver = Receiver()
    call_id = await _call(client)
    await _send(client, call_id, _ev("e", 0, 60, "call.ended", reason="caller_hangup"))

    maker = make_sessionmaker(engine)
    async with maker() as session, session.begin():
        call = await session.get(Call, uuid.UUID(call_id))
        assert call is not None
        written = await webhooks.enqueue_call_analyzed(
            session, call, {"outcome": "booked", "summary": "Booked a cleaning."}
        )
    assert written == 1

    await _dispatch(engine, receiver)
    assert [e["type"] for e in receiver.events] == ["call.analyzed"]
    data = receiver.events[0]["data"]
    assert data["analysis"] == {"outcome": "booked", "summary": "Booked a cleaning."}
    assert data["call_id"] == call_id


async def test_failed_delivery_retries_after_backoff_then_succeeds(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    await _endpoint(client)
    receiver = Receiver()
    receiver.status = 500
    call_id = await _call(client)
    await _send(client, call_id, _ev("s", 0, 0, "call.started"))

    now = datetime.now(UTC)
    report = await _dispatch(engine, receiver, now=now, backoff_base_s=30)
    assert (report.delivered, report.retried, report.dead) == (0, 1, 0)
    row = (await _outbox(engine))[0]
    assert row.status == "pending"
    assert row.attempts == 1
    assert "500" in (row.last_error or "")
    assert row.next_attempt_at > now

    # Not due yet: dispatching again sends nothing.
    await _dispatch(engine, receiver, now=now, backoff_base_s=30)
    assert len(receiver.requests) == 1

    receiver.status = 200
    report = await _dispatch(
        engine, receiver, now=row.next_attempt_at + timedelta(seconds=1), backoff_base_s=30
    )
    assert report.delivered == 1
    row = (await _outbox(engine))[0]
    assert row.status == "delivered"
    assert row.attempts == 2
    assert row.last_error is None
    # Both attempts carried the same envelope, so the receiver can deduplicate.
    assert receiver.events[0]["id"] == json.loads(receiver.requests[0].content)["id"]


async def test_delivery_dead_letters_after_max_attempts(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    await _endpoint(client)
    receiver = Receiver()
    receiver.status = 503
    call_id = await _call(client)
    await _send(client, call_id, _ev("s", 0, 0, "call.started"))

    now = datetime.now(UTC)
    await _dispatch(engine, receiver, now=now, max_attempts=2, backoff_base_s=10)
    row = (await _outbox(engine))[0]
    report = await _dispatch(
        engine,
        receiver,
        now=row.next_attempt_at + timedelta(seconds=1),
        max_attempts=2,
        backoff_base_s=10,
    )
    assert report.dead == 1
    row = (await _outbox(engine))[0]
    assert row.status == "dead"
    assert row.attempts == 2

    await _dispatch(
        engine, receiver, now=now + timedelta(days=1), max_attempts=2, backoff_base_s=10
    )
    assert len(receiver.requests) == 2  # dead rows are never attempted again


async def test_a_call_closed_by_livekit_also_fires_call_ended(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    await _endpoint(client, events=["call.ended"])
    receiver = Receiver()
    call_id = await _call(client, "call-lk")
    await _send(client, call_id, _ev("s", 0, 0, "call.started"))

    event = api.WebhookEvent(
        event="room_finished", id=f"EV_{uuid.uuid4().hex[:12]}", room=Room(name="call-lk")
    )
    body = MessageToJson(event)
    digest = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
    token = api.AccessToken("devkey", LIVEKIT_SECRET).with_sha256(digest).to_jwt()
    r = await client.post(
        "/internal/livekit/webhook",
        content=body,
        headers={"authorization": token, "content-type": "application/webhook+json"},
    )
    assert r.status_code == 200
    assert r.json()["action"] == "closed"

    await _dispatch(engine, receiver)
    assert [e["type"] for e in receiver.events] == ["call.ended"]
    assert receiver.events[0]["data"]["reason"] == "room_finished"
    assert receiver.events[0]["data"]["status"] == "completed"
