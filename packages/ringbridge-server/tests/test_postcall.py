"""Post-call (#23): each ended call gets a validated outcome or a flagged failure, never a guess."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from google.protobuf.json_format import MessageToJson
from livekit import api
from livekit.protocol.models import Room
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ringbridge_core.spec import AgentSpec
from ringbridge_server import postcall, worker_auth
from ringbridge_server.db import make_sessionmaker
from ringbridge_server.extraction import ExtractionError
from ringbridge_server.models import OutboxEvent, PostCallRun
from ringbridge_server.postcall import LEASE_MARGIN_S

pytestmark = [pytest.mark.anyio, pytest.mark.integration]

AUTH = {"authorization": f"Bearer {worker_auth.issue('test-worker-token', 3600).token}"}
T0 = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)  # when the call's events happened
# Runs are due a grace period after the *real* time the call ended, so "later" is relative to
# the real clock: a day ahead is past any grace period, however slow the suite is.
LATER = datetime.now(UTC) + timedelta(days=1)
LIVEKIT_SECRET = "devsecret-devsecret-devsecret-devsecret"  # past the grace period
TIMEOUT_S = 5.0
LEASE = timedelta(seconds=TIMEOUT_S + LEASE_MARGIN_S)

GOOD = {
    "outcome": "booked",
    "existing_patient": False,
    "summary": "Asha booked a cleaning for Tuesday at 10.",
    "urgent": False,
}


class Script:
    """An LLM that answers from a list, and records what it was asked."""

    model = "scripted"

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.asked: list[list[dict[str, str]]] = []
        self.block: asyncio.Event | None = None
        self.started = asyncio.Event()

    async def complete(self, messages: list[dict[str, str]], schema: dict[str, Any]) -> str:
        self.asked.append([dict(m) for m in messages])
        self.started.set()
        if self.block is not None:
            await self.block.wait()
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, str) else json.dumps(answer)

    def factory(self) -> Callable[[AgentSpec], Script]:
        return lambda _spec: self


@pytest.fixture
async def maker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return make_sessionmaker(engine)


@pytest.fixture(autouse=True)
async def subscribed(client: httpx.AsyncClient, engine: AsyncEngine) -> None:
    """A receiver for `call.analyzed`: the outcome reaches it in the run's own transaction."""
    body = {
        "url": "https://receiver.example/hooks",
        "secret": "receiver-signing-secret",
        "events": ["call.analyzed"],
    }
    assert (await client.post("/v1/webhook-endpoints", json=body)).status_code == 201


def _ev(event_id: str, seq: int, type_: str, **fields: Any) -> dict[str, Any]:
    at = (T0 + timedelta(seconds=seq)).isoformat()
    return {"event_id": event_id, "seq": seq, "occurred_at": at, "type": type_} | fields


async def _version(client: httpx.AsyncClient, spec_text: str) -> str:
    agent = (await client.post("/v1/agents", json={"name": "smile-dental-receptionist"})).json()
    r = await client.post(
        f"/v1/agents/{agent['id']}/versions",
        content=spec_text,
        headers={"content-type": "application/yaml"},
    )
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


async def _ended_call(
    client: httpx.AsyncClient,
    spec_text: str | None,
    *,
    room: str = "room-1",
    talk: bool = True,
) -> str:
    body: dict[str, Any] = {"direction": "inbound", "livekit_room": room}
    if spec_text is not None:
        body["agent_version_id"] = await _version(client, spec_text)
    r = await client.post("/internal/calls", json=body, headers=AUTH)
    call_id = str(r.json()["id"])
    events = [_ev("s", 0, "call.started")]
    if talk:
        events += [
            _ev("t1", 1, "turn", speaker="agent", text="Smile Dental, how can I help?"),
            _ev("t2", 2, "turn", speaker="caller", text="A cleaning on Tuesday please. I'm Asha."),
            _ev("r", 3, "tool_result", tool_call_id="c1", name="calendar.book", ok=True),
            _ev("t3", 4, "turn", speaker="agent", text="Booked: Tuesday at 10."),
        ]
    events.append(_ev("e", 9, "call.ended", status="completed", reason="caller_hangup"))
    r = await client.post(
        f"/internal/calls/{call_id}/events", json={"events": events}, headers=AUTH
    )
    assert r.status_code == 200, r.text
    return call_id


async def _run(maker: async_sessionmaker[AsyncSession], llm: Script, **kwargs: Any) -> Any:
    options: dict[str, Any] = {"now": LATER, "timeout_s": TIMEOUT_S} | kwargs
    return await postcall.run_due(maker, llm_for=llm.factory(), **options)


async def _analyzed(maker: async_sessionmaker[AsyncSession]) -> list[OutboxEvent]:
    async with maker() as session:
        return list(
            await session.scalars(
                select(OutboxEvent).where(OutboxEvent.event_type == "call.analyzed")
            )
        )


# ------------------------------------------------------------------ the happy path


async def test_an_ended_call_gets_its_outcome_once(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession], spec_text: str
) -> None:
    call_id = await _ended_call(client, spec_text)
    assert (await client.get(f"/v1/calls/{call_id}/analysis")).json()["status"] == "pending"
    # Not due yet: the last transcript events may still be on their way.
    now = datetime.now(UTC)
    assert (await postcall.run_due(maker, llm_for=Script().factory(), now=now)).done == 0

    llm = Script({"_reasoning": "Asha is new and the booking succeeded."} | GOOD)
    assert (await _run(maker, llm)).done == 1
    analysis = (await client.get(f"/v1/calls/{call_id}/analysis")).json()
    assert analysis["status"] == "done"
    assert analysis["outcome"] == GOOD
    assert analysis["model"] == "scripted"

    # What the LLM read: the fields, the conversation, and what the tools really did.
    prompt = llm.asked[0][1]["content"]
    assert "- outcome: one of: booked, rescheduled" in prompt
    assert "summary: string, at most 80 words" in prompt
    assert "Caller: A cleaning on Tuesday please. I'm Asha." in prompt
    assert "[action: calendar.book succeeded]" in prompt

    rows = await _analyzed(maker)
    assert len(rows) == 1
    assert rows[0].payload["data"]["analysis"] == GOOD
    assert (await _run(maker, Script())).done == 0  # nothing left to do


async def test_a_call_ended_twice_is_analysed_once(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession], spec_text: str
) -> None:
    call_id = await _ended_call(client, spec_text)
    # LiveKit closes the room after the worker already reported the end.
    async with maker() as session, session.begin():
        from ringbridge_server.models import Call

        call = await session.get(Call, uuid.UUID(call_id))
        assert call is not None
        assert await postcall.schedule(session, call) is False
    assert (await _run(maker, Script(GOOD))).done == 1
    assert len(await _analyzed(maker)) == 1


async def test_a_wrong_answer_gets_one_repair(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession], spec_text: str
) -> None:
    call_id = await _ended_call(client, spec_text)
    wrong = GOOD | {"outcome": "appointment_made", "summary": "word " * 81}
    llm = Script("```json\n" + json.dumps(wrong) + "\n```", GOOD)
    assert (await _run(maker, llm)).done == 1
    repair = llm.asked[1][-1]["content"]
    assert "outcome: 'appointment_made' is not one of booked" in repair
    assert "summary: 81 words, at most 80 allowed" in repair
    assert (await client.get(f"/v1/calls/{call_id}/analysis")).json()["outcome"] == GOOD


async def test_an_answer_still_wrong_after_repair_is_flagged_not_stored(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession], spec_text: str
) -> None:
    call_id = await _ended_call(client, spec_text)
    llm = Script("not json", {k: v for k, v in GOOD.items() if k != "urgent"} | {"mood": "ok"})
    report = await _run(maker, llm)
    assert report.failed == 1
    analysis = (await client.get(f"/v1/calls/{call_id}/analysis")).json()
    assert analysis["status"] == "failed"
    assert analysis["outcome"] is None
    mood, urgent = sorted(analysis["problems"])
    assert mood.startswith("mood: not a field (fields: ")
    assert urgent == "urgent: missing (use null if the call doesn't say)"
    assert await _analyzed(maker) == []  # no webhook carries a guess


async def test_fields_the_call_does_not_settle_are_null_not_guessed(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession], spec_text: str
) -> None:
    call_id = await _ended_call(client, spec_text)
    unsure = GOOD | {"existing_patient": None, "urgent": None}
    assert (await _run(maker, Script(unsure))).done == 1
    outcome = (await client.get(f"/v1/calls/{call_id}/analysis")).json()["outcome"]
    assert outcome["existing_patient"] is None


# ------------------------------------------------------------------ nothing to read


@pytest.mark.parametrize(
    ("with_spec", "talk", "why"),
    [
        (False, True, "no agent version"),
        (True, False, "nobody spoke"),
    ],
)
async def test_calls_with_nothing_to_read_are_skipped(
    client: httpx.AsyncClient,
    maker: async_sessionmaker[AsyncSession],
    spec_text: str,
    with_spec: bool,
    talk: bool,
    why: str,
) -> None:
    call_id = await _ended_call(client, spec_text if with_spec else None, talk=talk)
    llm = Script()
    assert (await _run(maker, llm)).skipped == 1
    assert llm.asked == []
    analysis = (await client.get(f"/v1/calls/{call_id}/analysis")).json()
    assert analysis["status"] == "skipped"
    assert why in analysis["last_error"]


async def test_an_agent_with_nothing_to_extract_is_skipped(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession], spec_text: str
) -> None:
    head, _, _ = spec_text.partition("  post_call:")
    assert head != spec_text
    await _ended_call(client, head)
    assert (await _run(maker, Script())).skipped == 1


# ------------------------------------------------------------------ failures and crashes


async def test_an_unreachable_llm_is_retried_with_backoff_then_flagged(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession], spec_text: str
) -> None:
    call_id = await _ended_call(client, spec_text)
    down = ExtractionError("ConnectError: refused", retry=True)
    now = LATER
    for attempt in (1, 2):
        report = await _run(maker, Script(down), now=now, max_attempts=3)
        assert report.retried == 1, attempt
        async with maker() as session:
            run = await session.get(PostCallRun, uuid.UUID(call_id))
            assert run is not None
            assert run.status == "pending"
            assert run.next_attempt_at > now
            now = run.next_attempt_at
    assert (await _run(maker, Script(down), now=now, max_attempts=3)).failed == 1
    analysis = (await client.get(f"/v1/calls/{call_id}/analysis")).json()
    assert analysis["status"] == "failed"
    assert analysis["attempts"] == 3
    assert analysis["last_error"] == "ConnectError: refused"


async def test_a_refused_request_is_flagged_at_once(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession], spec_text: str
) -> None:
    await _ended_call(client, spec_text)
    refused = ExtractionError("LLM refused: HTTP 401", retry=False)
    assert (await _run(maker, Script(refused))).failed == 1


async def test_a_run_that_crashed_mid_extraction_resumes_after_its_lease(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession], spec_text: str
) -> None:
    call_id = await _ended_call(client, spec_text)
    llm = Script(GOOD, GOOD)
    llm.block = asyncio.Event()
    crashed = asyncio.create_task(_run(maker, llm))
    await asyncio.wait_for(llm.started.wait(), 5)
    crashed.cancel()  # the process died while the LLM was reading
    with pytest.raises(asyncio.CancelledError):
        await crashed

    assert (await _run(maker, Script())).done == 0  # still leased to the dead run
    after_lease = LATER + LEASE + timedelta(seconds=1)
    assert (await _run(maker, Script(GOOD), now=after_lease)).done == 1
    analysis = (await client.get(f"/v1/calls/{call_id}/analysis")).json()
    assert analysis["status"] == "done"
    assert analysis["attempts"] == 2
    assert len(await _analyzed(maker)) == 1


async def test_a_run_that_outlived_its_lease_does_not_store_a_second_answer(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession], spec_text: str
) -> None:
    await _ended_call(client, spec_text)
    slow = Script(GOOD | {"summary": "the slow run's answer"})
    slow.block = asyncio.Event()
    late = asyncio.create_task(_run(maker, slow))
    await asyncio.wait_for(slow.started.wait(), 5)

    after_lease = LATER + LEASE + timedelta(seconds=1)
    assert (await _run(maker, Script(GOOD), now=after_lease)).done == 1
    slow.block.set()
    report = await late
    assert report.lost_claim == 1
    assert report.done == 0
    rows = await _analyzed(maker)
    assert [r.payload["data"]["analysis"]["summary"] for r in rows] == [GOOD["summary"]]


async def test_a_bug_in_a_run_is_retried_not_lost(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession], spec_text: str
) -> None:
    await _ended_call(client, spec_text)

    def broken(_spec: AgentSpec) -> Any:
        raise RuntimeError("boom")

    report = await postcall.run_due(maker, llm_for=broken, now=LATER)
    assert report.retried == 1
    async with maker() as session:
        run = (await session.scalars(select(PostCallRun))).one()
        assert run.last_error == "RuntimeError: boom"


async def test_a_room_livekit_closed_is_analysed_too(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession], spec_text: str
) -> None:
    """The worker died before reporting the end: LiveKit's room_finished closes the call, and
    post-call still reads what was said."""
    version = await _version(client, spec_text)
    body = {"direction": "inbound", "livekit_room": "call-lk", "agent_version_id": version}
    call_id = (await client.post("/internal/calls", json=body, headers=AUTH)).json()["id"]
    turn = _ev("t", 1, "turn", speaker="caller", text="I have bad tooth pain.")
    await client.post(f"/internal/calls/{call_id}/events", json={"events": [turn]}, headers=AUTH)

    event = api.WebhookEvent(
        event="room_finished", id=f"EV_{uuid.uuid4().hex[:12]}", room=Room(name="call-lk")
    )
    raw = MessageToJson(event)
    digest = base64.b64encode(hashlib.sha256(raw.encode()).digest()).decode()
    token = api.AccessToken("devkey", LIVEKIT_SECRET).with_sha256(digest).to_jwt()
    r = await client.post(
        "/internal/livekit/webhook",
        content=raw,
        headers={"authorization": token, "content-type": "application/webhook+json"},
    )
    assert r.json()["action"] == "closed"

    urgent = GOOD | {"outcome": "info_only", "urgent": True}
    later = datetime.now(UTC) + timedelta(minutes=1)
    assert (await _run(maker, Script(urgent), now=later)).done == 1
    assert (await client.get(f"/v1/calls/{call_id}/analysis")).json()["outcome"]["urgent"] is True
