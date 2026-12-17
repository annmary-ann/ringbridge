"""Follow-ups (#22): the right message after a call, through the outbox, at zero cost.

The done-when test sends a booking confirmation by email (caught by Mailpit) and by SMS (to a
fake SMS API on localhost), both with the appointment in the clinic's local time.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar

import httpx
import pytest
import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ringbridge_connectors import mailpit_testing as mailpit
from ringbridge_core.spec import AgentSpec
from ringbridge_server import outbox, postcall, worker_auth
from ringbridge_server.db import make_sessionmaker
from ringbridge_server.models import OutboxEvent

pytestmark = [pytest.mark.anyio, pytest.mark.integration]

AUTH = {"authorization": f"Bearer {worker_auth.issue('test-worker-token', 3600).token}"}
T0 = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
LATER = datetime.now(UTC) + timedelta(days=1)  # past the grace period, by the real clock
# 10:00 in Kochi on Tuesday 5 January 2027, as the calendar connector reports it (in UTC).
APPOINTMENT: dict[str, Any] = {
    "id": "appt-1",
    "start": "2027-01-05T04:30:00Z",
    "end": "2027-01-05T05:00:00Z",
    "attendee": {"name": "Meera Thomas", "phone": "+919800000007", "email": "meera@example.com"},
    "service": "Cleaning",
    "status": "booked",
}
BOOKED = {"outcome": "booked", "existing_patient": False, "summary": "Booked.", "urgent": False}


class Script:
    model = "scripted"

    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer = answer

    async def complete(self, messages: Any, schema: Any) -> str:
        return json.dumps(self.answer)


def _channels(*channels: str) -> Any:
    async def of(_spec: AgentSpec) -> tuple[frozenset[str], str | None]:
        return frozenset(channels), None

    return of


@pytest.fixture
async def maker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return make_sessionmaker(engine)


def _spec(spec_text: str, change: Any = None) -> str:
    data = yaml.safe_load(spec_text)
    if change is not None:
        change(data["spec"])
    return yaml.safe_dump(data, sort_keys=False)


def _ev(event_id: str, seq: int, type_: str, **fields: Any) -> dict[str, Any]:
    at = (T0 + timedelta(seconds=seq)).isoformat()
    return {"event_id": event_id, "seq": seq, "occurred_at": at, "type": type_} | fields


async def _call(
    client: httpx.AsyncClient,
    spec: str,
    *,
    booked: dict[str, Any] | None = APPOINTMENT,
    from_number: str | None = "+919800000001",
    language: str | None = None,
) -> str:
    agent = (await client.post("/v1/agents", json={"name": "smile-dental-receptionist"})).json()
    r = await client.post(
        f"/v1/agents/{agent['id']}/versions",
        content=spec,
        headers={"content-type": "application/yaml"},
    )
    assert r.status_code == 201, r.text
    body: dict[str, Any] = {
        "direction": "inbound",
        "livekit_room": f"room-{uuid.uuid4().hex[:8]}",
        "agent_version_id": r.json()["id"],
    }
    if from_number:
        body["from_number"] = from_number
    call_id = str((await client.post("/internal/calls", json=body, headers=AUTH)).json()["id"])
    turn: dict[str, Any] = {"speaker": "caller", "text": "A cleaning on Tuesday please."}
    if language:
        turn["language"] = language
    events = [_ev("s", 0, "call.started"), _ev("t", 1, "turn", **turn)]
    if booked is not None:
        result = {"text": "Booked.", "appointment": booked}
        events.append(
            _ev(
                "r",
                2,
                "tool_result",
                tool_call_id="c1",
                name="calendar.book",
                ok=True,
                result=result,
            )
        )
    events.append(_ev("e", 9, "call.ended", status="completed", reason="agent_hangup"))
    r = await client.post(
        f"/internal/calls/{call_id}/events", json={"events": events}, headers=AUTH
    )
    assert r.status_code == 200, r.text
    return call_id


async def _analyse(
    maker: async_sessionmaker[AsyncSession], outcome: dict[str, Any] = BOOKED, **kwargs: Any
) -> postcall.RunReport:
    return await postcall.run_due(maker, llm_for=lambda _spec: Script(outcome), now=LATER, **kwargs)


async def _messages(maker: async_sessionmaker[AsyncSession]) -> list[OutboxEvent]:
    async with maker() as session:
        rows = await session.scalars(
            select(OutboxEvent).where(OutboxEvent.event_type == "messaging.send")
        )
        return list(rows)


# ------------------------------------------------------------------ planning


async def test_a_booked_call_queues_its_confirmation_in_local_time(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession], spec_text: str
) -> None:
    call_id = await _call(client, spec_text)
    report = await _analyse(maker)  # the example's own `fake` connector: every channel
    assert (report.done, report.queued) == (1, 1)

    [row] = await _messages(maker)
    message = row.payload["args"]["message"]
    assert message == {
        "channel": "whatsapp",
        "to": "+919800000007",  # the number given for the booking, not the caller ID
        "body": "Hi Meera Thomas, your Smile Dental appointment is booked for Tue 5 Jan, "
        "10:00 AM. Reply here or call us to change it.",
        "subject": None,
    }
    assert row.idem_key == f"followup:{call_id}:0"
    assert row.aggregate_id == call_id

    follow_ups = (await client.get(f"/v1/calls/{call_id}/analysis")).json()["follow_ups"]
    assert [f["status"] for f in follow_ups] == ["queued", "not_matched", "not_matched"]
    assert follow_ups[0]["delivery"]["status"] == "pending"

    assert (await outbox.dispatch_pending(maker, now=LATER)).delivered == 1
    follow_ups = (await client.get(f"/v1/calls/{call_id}/analysis")).json()["follow_ups"]
    delivery = follow_ups[0]["delivery"]
    assert delivery["status"] == "delivered"
    assert delivery["result"]["status"] == "sent"  # what the provider answered


async def test_the_fallback_channel_is_used_when_the_first_cannot_be(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession], spec_text: str
) -> None:
    call_id = await _call(client, spec_text)
    await _analyse(maker, channels_of=_channels("sms"))
    [f, *_] = (await client.get(f"/v1/calls/{call_id}/analysis")).json()["follow_ups"]
    assert (f["status"], f["channel"]) == ("queued", "sms")
    assert f["fallback_because"] == "the messaging connector doesn't send whatsapp"
    [row] = await _messages(maker)
    assert row.payload["args"]["message"]["body"].startswith("Smile Dental: Meera Thomas, you're")


async def test_a_follow_up_with_no_way_to_reach_the_caller_is_skipped_and_says_why(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession], spec_text: str
) -> None:
    no_phone = APPOINTMENT | {"attendee": {"name": "Meera"}}
    call_id = await _call(client, spec_text, booked=no_phone, from_number=None)
    report = await _analyse(maker)
    assert (report.done, report.queued) == (1, 0)
    [f, *_] = (await client.get(f"/v1/calls/{call_id}/analysis")).json()["follow_ups"]
    assert f["status"] == "skipped"
    assert f["reason"] == "no phone number; no phone number"
    assert await _messages(maker) == []


async def test_without_a_messaging_connector_follow_ups_are_skipped(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession], spec_text: str
) -> None:
    spec = _spec(spec_text, lambda s: s["connectors"].pop("messaging"))
    call_id = await _call(client, spec)
    await _analyse(maker)
    [f, *_] = (await client.get(f"/v1/calls/{call_id}/analysis")).json()["follow_ups"]
    assert (f["status"], f["reason"]) == ("skipped", "the agent has no messaging connector")


async def test_calling_back_is_recorded_as_not_supported_yet(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession], spec_text: str
) -> None:
    call_id = await _call(client, spec_text, booked=None)
    await _analyse(maker, BOOKED | {"outcome": "no_answer"})
    follow_ups = (await client.get(f"/v1/calls/{call_id}/analysis")).json()["follow_ups"]
    assert follow_ups[2]["status"] == "not_supported"
    assert "outbound campaigns" in follow_ups[2]["reason"]


async def test_the_callers_language_picks_the_template(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession], spec_text: str
) -> None:
    def hindi(spec: dict[str, Any]) -> None:
        spec["language"]["allowed"] = ["hi-IN"]
        spec["templates"]["booking-confirmation"]["hi-IN"] = {
            "whatsapp": "Namaste {caller_name}, aapka appointment {appointment} ko hai."
        }

    await _call(client, _spec(spec_text, hindi), language="hi-IN")
    await _analyse(maker)
    [row] = await _messages(maker)
    assert row.payload["args"]["message"]["body"].startswith("Namaste Meera Thomas")


async def test_a_failed_extraction_sends_nothing(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession], spec_text: str
) -> None:
    await _call(client, spec_text)
    report = await _analyse(maker, {"outcome": "won"})
    assert report.failed == 1
    assert await _messages(maker) == []


# ------------------------------------------------------------------ done when


class SmsApi(BaseHTTPRequestHandler):
    """A fake SMS provider: keeps what it was sent and answers like one."""

    received: ClassVar[list[dict[str, Any]]] = []

    def do_POST(self) -> None:
        length = int(self.headers["content-length"])
        SmsApi.received.append(
            {"json": json.loads(self.rfile.read(length)), "key": self.headers["idempotency-key"]}
        )
        reply = json.dumps({"message_id": f"sms-{len(SmsApi.received)}", "status": "queued"})
        self.send_response(202)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(reply.encode())

    def log_message(self, *_: Any) -> None:
        pass


@pytest.fixture
def sms_api() -> Iterator[str]:
    SmsApi.received = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), SmsApi)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/v1/sms"
    server.shutdown()


async def test_a_booked_call_sends_an_email_and_an_sms_with_the_local_time(
    client: httpx.AsyncClient,
    maker: async_sessionmaker[AsyncSession],
    spec_text: str,
    sms_api: str,
) -> None:
    """#22's done-when: real SMTP to Mailpit and a real HTTP POST to a fake SMS API, both
    through the outbox, from a spec that names a connector per channel. No paid account."""
    mailpit.require()
    email_to = f"meera-{uuid.uuid4().hex[:8]}@example.com"

    def real_channels(spec: dict[str, Any]) -> None:
        spec["connectors"]["messaging"] = {
            "email": {
                "provider": "smtp",
                "options": {
                    "host": mailpit.HOST,
                    "port": 1025,
                    "security": "none",
                    "from": "Smile Dental <desk@smile.example>",
                },
            },
            "sms": {
                "provider": "http",
                "options": {
                    "url": sms_api,
                    "body": {"to": "{to}", "text": "{body}"},
                    "idem_header": "Idempotency-Key",
                    "id_field": "message_id",
                    "status_field": "status",
                },
            },
        }
        spec["post_call"]["follow_ups"] = [
            {
                "when": "outcome == 'booked'",
                "send": {"channel": "email", "template": "booking-confirmation"},
            },
            {
                "when": "outcome == 'booked'",
                "send": {"channel": "sms", "template": "booking-confirmation"},
            },
        ]

    booked = APPOINTMENT | {"attendee": APPOINTMENT["attendee"] | {"email": email_to}}
    call_id = await _call(client, _spec(spec_text, real_channels), booked=booked)
    report = await _analyse(maker)  # builds the real connectors to see what they send on
    assert (report.done, report.queued) == (1, 2)
    assert (await outbox.dispatch_pending(maker, now=LATER)).delivered == 2

    [email] = mailpit.received(email_to)
    assert email["Subject"] == "Your Smile Dental appointment, Tue 5 Jan, 10:00 AM"
    assert "booked for Tue 5 Jan at 10:00 AM." in email["Text"]

    [sms] = SmsApi.received
    assert sms["json"] == {
        "to": "+919800000007",
        "text": "Smile Dental: Meera Thomas, you're booked for Tue 5 Jan, 10:00 AM. "
        "Call us to change it.",
    }
    assert sms["key"] == f"followup:{call_id}:1"

    follow_ups = (await client.get(f"/v1/calls/{call_id}/analysis")).json()["follow_ups"]
    assert [f["delivery"]["status"] for f in follow_ups] == ["delivered", "delivered"]
    assert follow_ups[1]["delivery"]["result"] == {
        "id": "sms-1",
        "status": "queued",
        "detail": "queued",
    }
