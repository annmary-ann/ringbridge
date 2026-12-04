"""LiveKit webhooks close calls the worker didn't. Events are signed with LiveKit's own SDK."""

from __future__ import annotations

import base64
import hashlib
import uuid
from typing import Any

import httpx
import pytest
from google.protobuf.json_format import MessageToJson
from livekit import api
from livekit.protocol.models import ParticipantInfo, Room

from ringbridge_server import worker_auth

pytestmark = [pytest.mark.anyio, pytest.mark.integration]

KEY, SECRET = "devkey", "devsecret-devsecret-devsecret-devsecret"  # Settings defaults
AUTH = {"authorization": f"Bearer {worker_auth.issue('test-worker-token', 3600).token}"}
URL = "/internal/livekit/webhook"


def signed(event: api.WebhookEvent, secret: str = SECRET) -> tuple[str, dict[str, str]]:
    body = MessageToJson(event)
    digest = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
    token = api.AccessToken(KEY, secret).with_sha256(digest).to_jwt()
    return body, {"authorization": token, "content-type": "application/webhook+json"}


def room_finished(room: str) -> api.WebhookEvent:
    return api.WebhookEvent(
        event="room_finished", id=f"EV_{uuid.uuid4().hex[:12]}", room=Room(name=room)
    )


def participant_left(room: str, kind: str) -> api.WebhookEvent:
    return api.WebhookEvent(
        event="participant_left",
        id=f"EV_{uuid.uuid4().hex[:12]}",
        room=Room(name=room),
        participant=ParticipantInfo(identity="p", kind=kind),
    )


async def post(client: httpx.AsyncClient, event: api.WebhookEvent) -> Any:
    body, headers = signed(event)
    r = await client.post(URL, content=body, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def new_call(client: httpx.AsyncClient, room: str) -> str:
    r = await client.post(
        "/internal/calls", json={"direction": "inbound", "livekit_room": room}, headers=AUTH
    )
    return str(r.json()["id"])


async def started(client: httpx.AsyncClient, call_id: str) -> None:
    event = {
        "type": "call.started",
        "event_id": "s",
        "seq": 0,
        "occurred_at": "2026-12-04T10:00:00Z",
    }
    await client.post(f"/internal/calls/{call_id}/events", json={"events": [event]}, headers=AUTH)


async def call(client: httpx.AsyncClient, call_id: str) -> Any:
    return (await client.get(f"/v1/calls/{call_id}")).json()


async def test_answered_call_is_completed_when_the_room_finishes(client: httpx.AsyncClient) -> None:
    call_id = await new_call(client, "call-a")
    await started(client, call_id)
    assert (await post(client, room_finished("call-a")))["action"] == "closed"
    c = await call(client, call_id)
    assert (c["status"], c["end_reason"]) == ("completed", "room_finished")
    assert c["ended_at"] is not None
    events = (await client.get(f"/v1/calls/{call_id}/events")).json()
    assert [(e["seq"], e["type"]) for e in events] == [(0, "call.started"), (1, "call.ended")]


async def test_unanswered_call_is_canceled(client: httpx.AsyncClient) -> None:
    call_id = await new_call(client, "call-b")
    await post(client, room_finished("call-b"))
    assert (await call(client, call_id))["status"] == "canceled"


async def test_sip_caller_leaving_closes_the_call(client: httpx.AsyncClient) -> None:
    call_id = await new_call(client, "call-c")
    await started(client, call_id)
    assert (await post(client, participant_left("call-c", "AGENT")))["action"] == "ignored"
    assert (await post(client, participant_left("call-c", "STANDARD")))["action"] == "ignored"
    assert (await call(client, call_id))["ended_at"] is None
    assert (await post(client, participant_left("call-c", "SIP")))["action"] == "closed"
    assert (await call(client, call_id))["end_reason"] == "caller_left"


async def test_worker_and_webhook_in_either_order(client: httpx.AsyncClient) -> None:
    # Worker first: the webhook finds the call closed and changes nothing.
    first = await new_call(client, "call-d")
    await started(client, first)
    end = {"type": "call.ended", "event_id": "e", "seq": 5, "occurred_at": "2026-12-04T10:05:00Z",
           "reason": "caller_hangup"}  # fmt: skip
    await client.post(f"/internal/calls/{first}/events", json={"events": [end]}, headers=AUTH)
    assert (await post(client, room_finished("call-d")))["action"] == "already_closed"
    assert (await call(client, first))["end_reason"] == "caller_hangup"

    # Webhook first: the worker's late call.ended is stored but doesn't reopen or change the call.
    second = await new_call(client, "call-e")
    await started(client, second)
    await post(client, room_finished("call-e"))
    r = await client.post(f"/internal/calls/{second}/events", json={"events": [end]}, headers=AUTH)
    assert r.json()["status"] == "completed"
    assert (await call(client, second))["end_reason"] == "room_finished"


async def test_replays_and_unknown_rooms_are_harmless(client: httpx.AsyncClient) -> None:
    call_id = await new_call(client, "call-f")
    event = room_finished("call-f")
    assert (await post(client, event))["action"] == "closed"
    assert (await post(client, event))["action"] == "already_closed"
    assert len((await client.get(f"/v1/calls/{call_id}/events")).json()) == 1
    assert (await post(client, room_finished("call-nobody")))["action"] == "unknown_room"
    other = api.WebhookEvent(event="track_published", id="EV_x", room=Room(name="call-f"))
    assert (await post(client, other))["action"] == "ignored"


async def test_unsigned_or_tampered_webhooks_are_refused(client: httpx.AsyncClient) -> None:
    call_id = await new_call(client, "call-g")
    body, headers = signed(room_finished("call-g"))
    assert (await client.post(URL, content=body)).status_code == 401
    tampered = body.replace("call-g", "call-h")
    assert (await client.post(URL, content=tampered, headers=headers)).status_code == 401
    _, wrong = signed(room_finished("call-g"), secret="not-the-secret-not-the-secret-xx")
    assert (await client.post(URL, content=body, headers=wrong)).status_code == 401
    bearer = {"authorization": "Bearer " + headers["authorization"]}
    assert (await client.post(URL, content=body, headers=bearer)).status_code == 200
    assert (await call(client, call_id))["status"] == "canceled"
