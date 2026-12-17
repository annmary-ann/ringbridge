"""Handoff in the control plane (#26): the trunk transfers dial through, callbacks for handoffs
that didn't connect, and LiveKit webhooks for the person's leg and transferred calls."""

from __future__ import annotations

import base64
import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from google.protobuf.json_format import MessageToJson
from livekit import api
from livekit.protocol.models import ParticipantInfo, Room
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from ringbridge_core.events import STAFF_PREFIX
from ringbridge_server import worker_auth
from ringbridge_server.db import make_sessionmaker
from ringbridge_server.models import OutboxEvent
from ringbridge_server.testing import InMemorySip

pytestmark = [pytest.mark.anyio, pytest.mark.integration]

AUTH = {"authorization": f"Bearer {worker_auth.issue('test-worker-token', 3600).token}"}
NUMBER = "+914842000123"
CALLER = "+919866667777"
T0 = datetime.now(UTC).replace(microsecond=0)
OLD_DESCRIPTION = "  description: Front desk for a dental clinic in Kochi."


@pytest.fixture(autouse=True)
async def subscribed(client: httpx.AsyncClient, engine: AsyncEngine) -> None:
    del engine  # it empties the tables first
    body = {
        "url": "https://receiver.example/hooks",
        "secret": "receiver-signing-secret",
        "events": ["callback.requested"],
    }
    assert (await client.post("/v1/webhook-endpoints", json=body)).status_code == 201


async def _call(client: httpx.AsyncClient, room: str | None = None) -> tuple[str, str]:
    room = room or f"call-{uuid.uuid4().hex[:6]}"
    body = {"direction": "inbound", "livekit_room": room, "from_number": CALLER}
    r = await client.post("/internal/calls", json=body, headers=AUTH)
    assert r.status_code == 201, r.text
    return str(r.json()["id"]), room


def _ev(seq: int, type_: str, **fields: Any) -> dict[str, Any]:
    at = (T0 + timedelta(seconds=seq)).isoformat()
    return {"event_id": f"e{seq}", "seq": seq, "occurred_at": at, "type": type_} | fields


async def _send(client: httpx.AsyncClient, call_id: str, *events: dict[str, Any]) -> None:
    r = await client.post(
        f"/internal/calls/{call_id}/events", json={"events": list(events)}, headers=AUTH
    )
    assert r.status_code == 200, r.text


async def _callback_events(engine: AsyncEngine) -> list[dict[str, Any]]:
    async with make_sessionmaker(engine)() as session:
        rows = await session.scalars(
            select(OutboxEvent).where(OutboxEvent.event_type == "callback.requested")
        )
        return [r.payload for r in rows]


HANDOFF = {"mode": "warm", "to": "+15555550100"}


async def test_no_answer_opens_a_callback_with_the_message(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    call_id, _ = await _call(client)
    await _send(
        client,
        call_id,
        _ev(0, "call.started"),
        _ev(1, "handoff", **HANDOFF, outcome="no_answer", detail="no answer in 25 s"),
    )
    [open_] = (await client.get("/v1/callbacks")).json()
    assert (open_["call_id"], open_["reason"], open_["callback_number"]) == (
        call_id,
        "no_answer",
        CALLER,
    )
    assert open_["message"] is None
    assert await _callback_events(engine) == []  # not until the call is over

    await _send(
        client,
        call_id,
        _ev(2, "message.taken", name="Lakshmi", callback_number=None, message="About my bill"),
        _ev(3, "call.ended", reason="message_taken"),
    )
    [cb] = (await client.get("/v1/callbacks")).json()
    assert (cb["name"], cb["callback_number"], cb["message"]) == (
        "Lakshmi",
        CALLER,
        "About my bill",
    )
    [payload] = await _callback_events(engine)
    assert payload["type"] == "callback.requested"
    data = payload["data"]
    assert {k: data[k] for k in ("call_id", "reason", "name", "callback_number", "message")} == {
        "call_id": call_id,
        "reason": "no_answer",
        "name": "Lakshmi",
        "callback_number": CALLER,
        "message": "About my bill",
    }

    r = await client.post(f"/v1/callbacks/{call_id}/done")
    assert (r.json()["status"], r.json()["done_at"] is not None) == ("done", True)
    assert (await client.get("/v1/callbacks")).json() == []
    assert len((await client.get("/v1/callbacks", params={"status": "all"})).json()) == 1
    assert (await client.post(f"/v1/callbacks/{call_id}/done")).json()["status"] == "done"


async def test_a_connected_handoff_needs_no_callback(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    call_id, _ = await _call(client)
    await _send(
        client,
        call_id,
        _ev(0, "call.started"),
        _ev(1, "handoff", **HANDOFF, outcome="connected", brief="Hello, ..."),
        _ev(2, "call.ended", reason="transferred"),
    )
    assert (await client.get("/v1/callbacks", params={"status": "all"})).json() == []
    assert await _callback_events(engine) == []
    call = (await client.get(f"/v1/calls/{call_id}")).json()
    assert call["end_reason"] == "transferred"


async def test_a_message_with_another_number(client: httpx.AsyncClient) -> None:
    call_id, _ = await _call(client)
    await _send(
        client,
        call_id,
        _ev(0, "handoff", **HANDOFF, outcome="after_hours"),
        _ev(1, "message.taken", name=None, callback_number="+919811112222", message="Call me"),
    )
    [cb] = (await client.get("/v1/callbacks")).json()
    assert (cb["reason"], cb["callback_number"]) == ("after_hours", "+919811112222")


async def test_unknown_callback_is_404(client: httpx.AsyncClient) -> None:
    assert (await client.post(f"/v1/callbacks/{uuid.uuid4()}/done")).status_code == 404


# ------------------------------------------------------------------ routes


async def test_route_names_the_trunk_transfers_dial_through(
    client: httpx.AsyncClient, spec_text: str
) -> None:
    trunk = (
        await client.post(
            "/v1/sip-trunks",
            json={
                "name": "main",
                "direction": "both",
                "allowed_addresses": ["10.0.0.0/8"],
                "sip_address": "sip.example",
            },
        )
    ).json()
    agent = (await client.post("/v1/agents", json={"name": "smile-dental-receptionist"})).json()
    await client.post(
        f"/v1/agents/{agent['id']}/versions",
        content=spec_text,
        headers={"content-type": "application/yaml"},
    )
    r = await client.post(
        "/v1/phone-numbers",
        json={"e164": NUMBER, "sip_trunk_id": trunk["id"], "agent_id": agent["id"]},
    )
    assert r.status_code == 201, r.text
    trunk = (await client.get(f"/v1/sip-trunks/{trunk['id']}")).json()
    route = (
        await client.post(
            "/internal/calls/inbound",
            json={"livekit_room": "call-t", "to_number": NUMBER, "from_number": CALLER},
            headers=AUTH,
        )
    ).json()
    assert route["transfer"] == {
        "outbound_trunk_id": trunk["livekit_outbound_trunk_id"],
        "from_number": NUMBER,
    }


# ------------------------------------------------------------------ LiveKit webhooks


def _left(room: str, identity: str) -> api.WebhookEvent:
    return api.WebhookEvent(
        event="participant_left",
        id=f"EV_{uuid.uuid4().hex[:12]}",
        room=Room(name=room),
        participant=ParticipantInfo(identity=identity, kind=ParticipantInfo.Kind.SIP),
    )


async def _webhook(client: httpx.AsyncClient, event: api.WebhookEvent) -> str:
    body = MessageToJson(event)
    digest = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
    token = api.AccessToken("devkey", "devsecret-devsecret-devsecret-devsecret")
    headers = {
        "authorization": token.with_sha256(digest).to_jwt(),
        "content-type": "application/webhook+json",
    }
    r = await client.post("/internal/livekit/webhook", content=body, headers=headers)
    assert r.status_code == 200, r.text
    return str(r.json()["action"])


async def test_the_persons_leg_leaving_does_not_end_the_call(
    client: httpx.AsyncClient, sip: InMemorySip
) -> None:
    call_id, room = await _call(client)
    await _send(client, call_id, _ev(0, "call.started"))
    assert await _webhook(client, _left(room, f"{STAFF_PREFIX}ab12cd34")) == "ignored"
    assert (await client.get(f"/v1/calls/{call_id}")).json()["ended_at"] is None
    assert sip.hung_up == []


async def test_after_a_warm_transfer_one_side_hanging_up_ends_it_for_both(
    client: httpx.AsyncClient, sip: InMemorySip
) -> None:
    call_id, room = await _call(client)
    await _send(
        client,
        call_id,
        _ev(0, "call.started"),
        _ev(1, "handoff", **HANDOFF, outcome="connected"),
        _ev(2, "call.ended", reason="transferred"),
    )
    assert await _webhook(client, _left(room, f"{STAFF_PREFIX}ab12cd34")) == "hung_up"
    assert sip.hung_up == [room]
