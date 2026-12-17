"""The outbox delivers each side effect once in effect: no duplicates, no losses (#24)."""

from __future__ import annotations

import asyncio
import random
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ringbridge_core.connectors.errors import InvalidRequestError, UnavailableError
from ringbridge_core.connectors.types import Message, SendResult
from ringbridge_server import outbox
from ringbridge_server.db import make_sessionmaker
from ringbridge_server.models import DEFAULT_PROJECT_ID, OutboxEvent
from ringbridge_server.outbox import LEASE_MARGIN_S, backoff_s

pytestmark = [pytest.mark.anyio, pytest.mark.integration]

Seeded = random.Random  # an alias keeps S311 quiet: test jitter, not secrets

# Rows are due from the real time they are written, so the dispatcher's clock runs ahead of it.
T0 = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
VERSION = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
TIMEOUT_S = 5.0
LEASE = timedelta(seconds=TIMEOUT_S + LEASE_MARGIN_S)


class Messenger:
    """A messaging provider that keeps the idempotency contract: a key it has seen returns the
    first result and sends nothing. `effects` are the messages that really went out."""

    channels = frozenset({"sms"})

    def __init__(self) -> None:
        self.effects: dict[str, Message] = {}
        self.calls: list[str] = []
        self.fail_with: Exception | None = None
        self.fail_after_sending: Exception | None = None  # sent, then the connection dropped
        self.block: asyncio.Event | None = None  # hold every send here once it has gone out
        self.sent_one = asyncio.Event()

    async def send(self, message: Message, *, idem_key: str) -> SendResult:
        self.calls.append(idem_key)
        if self.fail_with is not None:
            raise self.fail_with
        self.effects.setdefault(idem_key, message)
        self.sent_one.set()
        if self.block is not None:
            await self.block.wait()
        if self.fail_after_sending is not None:
            error, self.fail_after_sending = self.fail_after_sending, None
            raise error
        return SendResult(id=idem_key, status="sent")

    async def aclose(self) -> None:
        pass


class Given:
    """Hands every row the same provider, whatever its agent version."""

    def __init__(self, provider: Any) -> None:
        self.provider = provider

    async def get(self, agent_version_id: uuid.UUID, kind: str) -> Any:
        return self.provider

    async def aclose(self) -> None:
        pass


@pytest.fixture
async def maker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return make_sessionmaker(engine)


async def _messages(maker: async_sessionmaker[AsyncSession], n: int, prefix: str = "m") -> None:
    async with maker() as session, session.begin():
        for i in range(n):
            assert await outbox.enqueue_connector_call(
                session,
                project_id=DEFAULT_PROJECT_ID,
                agent_version_id=VERSION,
                kind="messaging",
                op="send",
                args={"message": {"channel": "sms", "to": "+919800000001", "body": f"hi {i}"}},
                idem_key=f"{prefix}-{i}",
            )


async def _rows(maker: async_sessionmaker[AsyncSession]) -> list[OutboxEvent]:
    async with maker() as session:
        return list(await session.scalars(select(OutboxEvent).order_by(OutboxEvent.idem_key)))


async def _dispatch(
    maker: async_sessionmaker[AsyncSession], provider: Any, **kw: Any
) -> outbox.DispatchReport:
    kw.setdefault("now", T0)
    kw.setdefault("timeout_s", TIMEOUT_S)
    return await outbox.dispatch_pending(maker, providers=Given(provider), **kw)


# ------------------------------------------------------------------ the chaos test


async def test_a_dispatcher_killed_mid_send_neither_loses_nor_repeats_the_effect(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """#24's done-when, part one: kill the dispatcher after the provider has acted but before
    the result is written. The row comes back after its lease; the retry carries the same key,
    so the provider doesn't send again."""
    await _messages(maker, 3)
    messenger = Messenger()
    messenger.block = asyncio.Event()
    run = asyncio.create_task(_dispatch(maker, messenger))
    await asyncio.wait_for(messenger.sent_one.wait(), 10)  # fail, don't hang
    run.cancel()  # the process dies here
    with pytest.raises(asyncio.CancelledError):
        await run
    first = (await _rows(maker))[0]
    assert (first.status, first.attempts) == ("pending", 1)  # claimed, never settled
    assert first.next_attempt_at == T0 + LEASE

    messenger.block = None
    early = await _dispatch(maker, messenger, now=T0 + timedelta(seconds=1))
    assert early.delivered == 2  # the claimed row waits for its lease; the others go
    report = await _dispatch(maker, messenger, now=T0 + LEASE)
    assert report.delivered == 1

    rows = await _rows(maker)
    assert [r.status for r in rows] == ["delivered"] * 3
    assert sorted(messenger.effects) == ["m-0", "m-1", "m-2"]  # each sent once
    assert messenger.calls.count("m-0") == 2  # asked twice, done once


async def test_a_provider_that_drops_the_connection_after_sending_is_not_sent_twice(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """Part two: the provider acts, then the connection drops before it answers."""
    await _messages(maker, 1)
    messenger = Messenger()
    messenger.fail_after_sending = UnavailableError("connection reset")
    report = await _dispatch(maker, messenger, rng=Seeded(1))
    assert report.retried == 1
    [row] = await _rows(maker)
    assert row.status == "pending"
    assert "UnavailableError: connection reset" in (row.last_error or "")

    await _dispatch(maker, messenger, now=row.next_attempt_at)
    [row] = await _rows(maker)
    assert row.status == "delivered"
    assert list(messenger.effects) == ["m-0"]
    assert messenger.calls == ["m-0", "m-0"]


async def test_a_slow_dispatcher_that_outlives_its_lease_does_not_overwrite_the_result(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """Part three: a run hangs past its lease, another takes the row over and delivers it;
    when the slow run comes back, its late result is not written."""
    await _messages(maker, 1)
    slow = Messenger()
    slow.block = asyncio.Event()
    stuck = asyncio.create_task(_dispatch(maker, slow, timeout_s=3600))
    await slow.sent_one.wait()

    # The stuck run's lease (on its own clock) has ended by the time the next run looks.
    fast = Messenger()
    fast.effects = slow.effects  # the same provider, seen through another connection
    taken = await _dispatch(maker, fast, now=T0 + timedelta(seconds=3600) + LEASE)
    assert taken.delivered == 1
    slow.block.set()
    late = await stuck
    assert late.lost_claim == 1
    assert late.delivered == 0
    [row] = await _rows(maker)
    assert (row.status, row.attempts) == ("delivered", 2)
    assert list(slow.effects) == ["m-0"]


async def test_two_dispatchers_at_once_send_every_row_exactly_once(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    await _messages(maker, 30)
    messenger = Messenger()
    a, b = await asyncio.gather(_dispatch(maker, messenger), _dispatch(maker, messenger))
    assert a.delivered + b.delivered == 30
    assert sorted(messenger.calls) == sorted(f"m-{i}" for i in range(30))  # nobody sent twice
    assert len(messenger.effects) == 30
    assert {r.status for r in await _rows(maker)} == {"delivered"}


# ------------------------------------------------------------------ retries and dead letters


async def test_a_failure_that_cannot_pass_is_dead_lettered_at_once(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    await _messages(maker, 1)
    messenger = Messenger()
    messenger.fail_with = InvalidRequestError("channel sms not configured")
    report = await _dispatch(maker, messenger)
    assert report.dead == 1
    [row] = await _rows(maker)
    assert (row.status, row.attempts) == ("dead", 1)
    assert row.last_error == "InvalidRequestError: channel sms not configured"


async def test_retries_back_off_with_jitter_then_give_up(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    await _messages(maker, 1)
    messenger = Messenger()
    messenger.fail_with = UnavailableError("rate limited")
    now = T0
    for attempt in (1, 2):
        await _dispatch(maker, messenger, now=now, backoff_base_s=10, max_attempts=3)
        [row] = await _rows(maker)
        wait = (row.next_attempt_at - now).total_seconds()
        full = 10 * 2 ** (attempt - 1)
        assert full / 2 <= wait <= full, (attempt, wait)
        now = row.next_attempt_at
    await _dispatch(maker, messenger, now=now, backoff_base_s=10, max_attempts=3)
    [row] = await _rows(maker)
    assert (row.status, row.attempts) == ("dead", 3)
    assert messenger.effects == {}


def test_jitter_spreads_retries_between_half_and_all_of_the_backoff() -> None:
    rng = Seeded(7)
    waits = [backoff_s(3, 30, rng) for _ in range(200)]
    assert min(waits) >= 60
    assert max(waits) <= 120
    assert max(waits) - min(waits) > 40  # not all at the same moment
    assert backoff_s(30, 30, Seeded(0)) <= outbox.BACKOFF_CAP_S


async def test_replay_sends_dead_rows_again_and_nothing_else(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    await _messages(maker, 3)
    messenger = Messenger()
    messenger.fail_with = InvalidRequestError("bad number")
    await _dispatch(maker, messenger, batch_size=2)  # two die, one is still pending
    statuses = {r.idem_key: r.status for r in await _rows(maker)}
    assert statuses == {"m-0": "dead", "m-1": "dead", "m-2": "pending"}

    dead = [r.id for r in await _rows(maker) if r.idem_key == "m-0"]
    async with maker() as session, session.begin():
        assert await outbox.replay(session, DEFAULT_PROJECT_ID, dead, now=T0) == 1
        assert await outbox.replay(session, uuid.uuid4(), now=T0) == 0  # another project's
    messenger.fail_with = None
    await _dispatch(maker, messenger)
    statuses = {r.idem_key: r.status for r in await _rows(maker)}
    assert statuses == {"m-0": "delivered", "m-1": "dead", "m-2": "delivered"}

    async with maker() as session, session.begin():
        assert await outbox.replay(session, DEFAULT_PROJECT_ID, now=T0) == 1  # every dead row
    await _dispatch(maker, messenger)
    assert {r.status for r in await _rows(maker)} == {"delivered"}


# ------------------------------------------------------------------ enqueueing


async def test_the_same_effect_is_enqueued_once(maker: async_sessionmaker[AsyncSession]) -> None:
    await _messages(maker, 1)
    async with maker() as session, session.begin():
        again = await outbox.enqueue_connector_call(
            session,
            project_id=DEFAULT_PROJECT_ID,
            agent_version_id=VERSION,
            kind="messaging",
            op="send",
            args={"message": {"channel": "sms", "to": "+919800000001", "body": "hi 0"}},
            idem_key="m-0",
        )
    assert again is False
    assert len(await _rows(maker)) == 1


async def test_bad_connector_calls_fail_their_producer_not_the_dispatcher(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with maker() as session:
        with pytest.raises(ValueError, match=re.escape("can't run calendar.book")):
            await outbox.enqueue_connector_call(
                session,
                project_id=DEFAULT_PROJECT_ID,
                agent_version_id=VERSION,
                kind="calendar",  # type: ignore[arg-type]
                op="book",
                args={},
                idem_key="x",
            )
        with pytest.raises(ValueError, match=r"takes \['message'\]"):
            await outbox.enqueue_connector_call(
                session,
                project_id=DEFAULT_PROJECT_ID,
                agent_version_id=VERSION,
                kind="messaging",
                op="send",
                args={"msg": {}},
                idem_key="x",
            )
        with pytest.raises(ValueError, match="channel"):
            await outbox.enqueue_connector_call(
                session,
                project_id=DEFAULT_PROJECT_ID,
                agent_version_id=VERSION,
                kind="messaging",
                op="send",
                args={"message": {"channel": "pigeon", "to": "+919800000001", "body": "x"}},
                idem_key="x",
            )


# ------------------------------------------------------------------ through the API


async def test_a_message_goes_out_through_the_agents_own_connector(
    client: httpx.AsyncClient, engine: AsyncEngine, spec_text: str
) -> None:
    """End to end with no injected provider: the connector is built from the published spec
    (the dental example's `fake` messaging connector)."""
    agent = (await client.post("/v1/agents", json={"name": "smile-dental-receptionist"})).json()
    version = (
        await client.post(
            f"/v1/agents/{agent['id']}/versions",
            content=spec_text,
            headers={"content-type": "application/yaml"},
        )
    ).json()
    maker = make_sessionmaker(engine)
    async with maker() as session, session.begin():
        await outbox.enqueue_connector_call(
            session,
            project_id=DEFAULT_PROJECT_ID,
            agent_version_id=uuid.UUID(version["id"]),
            kind="messaging",
            op="send",
            args={"message": {"channel": "sms", "to": "+919800000001", "body": "See you!"}},
            idem_key="call-1:follow-up",
        )
    report = await outbox.dispatch_pending(maker, now=T0)
    assert report.delivered == 1

    rows = (await client.get("/v1/outbox", params={"status": "delivered"})).json()
    assert [(r["event_type"], r["attempts"]) for r in rows] == [("messaging.send", 1)]
    assert "payload" not in rows[0]  # message bodies stay in the database


async def test_dead_rows_are_listed_and_replayed_over_the_api(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    maker = make_sessionmaker(engine)
    await _messages(maker, 2)
    messenger = Messenger()
    messenger.fail_with = InvalidRequestError("bad number")
    await _dispatch(maker, messenger)
    dead = (await client.get("/v1/outbox", params={"status": "dead"})).json()
    assert len(dead) == 2
    assert dead[0]["last_error"] == "InvalidRequestError: bad number"

    r = await client.post("/v1/outbox/replay", json={"ids": [dead[0]["id"]]})
    assert r.json() == {"requeued": 1}
    r = await client.post("/v1/outbox/replay", json={})
    assert r.json() == {"requeued": 1}
    assert (await client.get("/v1/outbox", params={"status": "dead"})).json() == []
    pending = (await client.get("/v1/outbox", params={"status": "pending"})).json()
    assert {p["attempts"] for p in pending} == {0}


def test_the_settings_still_answer_to_their_webhook_names(monkeypatch: pytest.MonkeyPatch) -> None:
    from ringbridge_server.settings import Settings

    monkeypatch.setenv("RINGBRIDGE_WEBHOOK_MAX_ATTEMPTS", "7")
    monkeypatch.setenv("RINGBRIDGE_OUTBOX_TIMEOUT_S", "3")
    settings = Settings(_env_file=None)
    assert settings.outbox_max_attempts == 7
    assert settings.outbox_timeout_s == 3
