"""The transactional outbox: side effects after a call happen once in effect (#24, ADR-0010).

Producers write `outbox` rows in the same transaction as the fact behind them (a call ending,
a post-call outcome), so both are stored or neither is. The dispatcher then delivers due rows
through a deliverer chosen by the row's `connector`:

- `webhook`: a signed POST to a customer's endpoint (`webhooks.py`);
- `connector`: a CRM or messaging connector call (`crm.upsert_contact`, `crm.log_call`,
  `messaging.send`), built from the agent version's spec.

**Once in effect.** Each row is claimed with a lease and committed before anything is sent, then
its result is committed on its own. A dispatcher killed mid-send leaves the row claimed; once
the lease runs out another run sends it again, with the same `idem_key`. Webhook receivers get
it as the `idempotency-key` header, and connectors must return the first result for a key they
have seen (`ringbridge_core.connectors.protocols`), so a repeat changes nothing. Several
dispatchers can run at once: claiming uses `FOR UPDATE SKIP LOCKED`, and a result is only
written by the run whose claim is still current.

**Retries.** A failure that can pass (a timeout, HTTP 5xx, `UnavailableError`) is retried with
exponential backoff and jitter; one that can't (a refused destination, `InvalidRequestError`)
is dead-lettered at once, as is a row out of attempts. `replay` sends dead rows again.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

import httpx
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ringbridge_core.connectors import errors as connector_errors
from ringbridge_core.connectors.registry import ConnectorContext, Registry
from ringbridge_core.connectors.types import CallNote, ContactInput, Message, SendResult
from ringbridge_core.spec import AgentSpec
from ringbridge_server import egress
from ringbridge_server.models import AgentVersion, OutboxEvent

log = logging.getLogger("ringbridge.outbox")

DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_TIMEOUT_S = 10.0
DEFAULT_BACKOFF_BASE_S = 30.0
BACKOFF_CAP_S = 3600.0
BATCH_SIZE = 50
LEASE_MARGIN_S = 30.0  # a claim outlives the delivery timeout by this much

ConnectorKind = Literal["crm", "messaging"]
# The connector operations the outbox runs, with the type of each argument.
CONNECTOR_OPS: dict[tuple[str, str], dict[str, Any]] = {
    ("crm", "upsert_contact"): {"contact": ContactInput},
    ("crm", "log_call"): {"contact_id": str, "note": CallNote},
    ("messaging", "send"): {"message": Message},
}


class DeliveryError(Exception):
    """A delivery failed. `retry`: whether trying again later can help."""

    def __init__(self, message: str, *, retry: bool) -> None:
        super().__init__(message)
        self.retry = retry


@dataclass(frozen=True)
class Claimed:
    """A row as claimed: what to deliver, read before the claim was committed."""

    id: uuid.UUID
    project_id: uuid.UUID
    connector: str
    event_type: str
    payload: dict[str, Any]
    url: str | None
    signing_secret: str | None
    idem_key: str
    attempts: int  # including this one


@dataclass
class DispatchReport:
    delivered: int = 0
    retried: int = 0
    dead: int = 0
    lost_claim: int = 0  # another run took the row over after the lease ran out


class Providers(Protocol):
    """Builds the connector a row needs, for an agent version."""

    async def get(self, agent_version_id: uuid.UUID, kind: ConnectorKind) -> Any: ...

    async def aclose(self) -> None: ...


@dataclass
class SpecProviders:
    """Connectors built from the agent version's spec, once per dispatch run."""

    maker: async_sessionmaker[AsyncSession]
    env: Mapping[str, str] = field(default_factory=lambda: dict(os.environ))
    registry: Registry | None = None
    _built: dict[tuple[uuid.UUID, str], Any] = field(default_factory=dict)

    async def get(self, agent_version_id: uuid.UUID, kind: ConnectorKind) -> Any:
        key = (agent_version_id, kind)
        if key not in self._built:
            async with self.maker() as session:
                version = await session.get(AgentVersion, agent_version_id)
            if version is None:
                raise DeliveryError(f"agent version {agent_version_id} not found", retry=False)
            spec = AgentSpec.model_validate(version.spec)
            ref = getattr(spec.spec.connectors, kind)
            if ref is None:
                raise DeliveryError(f"the agent has no {kind} connector", retry=False)
            self.registry = self.registry or Registry.discover()
            ctx = ConnectorContext.for_spec(spec, self.env)
            self._built[key] = self.registry.build(kind, ref, ctx)
        return self._built[key]

    async def aclose(self) -> None:
        for provider in self._built.values():
            await provider.aclose()
        self._built.clear()


@dataclass
class Context:
    """What deliverers share during one dispatch run."""

    http: httpx.AsyncClient
    providers: Providers
    now: datetime


# A deliverer returns what the destination answered, stored on the row as `result`.
Deliverer = Callable[[Claimed, Context], Awaitable[dict[str, Any] | None]]


# ------------------------------------------------------------------ enqueue


async def enqueue(
    session: AsyncSession,
    *,
    project_id: uuid.UUID,
    connector: str,
    event_type: str,
    payload: dict[str, Any],
    idem_key: str,
    aggregate_type: str = "call",
    aggregate_id: str | None = None,
    url: str | None = None,
    signing_secret: str | None = None,
) -> bool:
    """Write one outbox row in the caller's transaction. Returns False if a row with this
    `idem_key` already exists: enqueueing the same effect twice is a no-op."""
    row = {
        "project_id": project_id,
        "aggregate_type": aggregate_type,
        "aggregate_id": aggregate_id,
        "connector": connector,
        "event_type": event_type,
        "payload": payload,
        "url": url,
        "signing_secret": signing_secret,
        "idem_key": idem_key,
    }
    inserted = await session.scalar(
        insert(OutboxEvent)
        .values(row)
        .on_conflict_do_nothing(index_elements=["idem_key"])
        .returning(OutboxEvent.id)
    )
    return inserted is not None


async def enqueue_connector_call(
    session: AsyncSession,
    *,
    project_id: uuid.UUID,
    agent_version_id: uuid.UUID,
    kind: ConnectorKind,
    op: str,
    args: dict[str, Any],
    idem_key: str,
    call_id: uuid.UUID | None = None,
) -> bool:
    """A CRM update or a message, sent after the call through the agent's connector.

    `args` are checked now, so a bad row fails its producer's transaction rather than
    dead-lettering later. `idem_key` must name the effect, not the attempt: derive it from what
    the effect is about (the call id and the step that wants it), never from a clock."""
    spec = CONNECTOR_OPS.get((kind, op))
    if spec is None:
        known = ", ".join(f"{k}.{o}" for k, o in CONNECTOR_OPS)
        raise ValueError(f"the outbox can't run {kind}.{op} (it runs: {known})")
    if set(args) != set(spec):
        raise ValueError(f"{kind}.{op} takes {sorted(spec)}, got {sorted(args)}")
    checked = {name: _check(spec[name], value) for name, value in args.items()}
    return await enqueue(
        session,
        project_id=project_id,
        connector="connector",
        event_type=f"{kind}.{op}",
        payload={"agent_version_id": str(agent_version_id), "args": checked},
        idem_key=idem_key,
        aggregate_type="call" if call_id else "project",
        aggregate_id=str(call_id) if call_id else None,
    )


def _check(kind: Any, value: Any) -> Any:
    if kind is str:
        if not isinstance(value, str) or not value:
            raise ValueError(f"expected a non-empty string, got {value!r}")
        return value
    return kind.model_validate(value).model_dump(mode="json")


# ------------------------------------------------------------------ deliverers


async def deliver_connector(row: Claimed, ctx: Context) -> dict[str, Any] | None:
    kind, op = row.event_type.split(".", 1)
    spec = CONNECTOR_OPS[(kind, op)]
    args = {
        name: value if spec[name] is str else spec[name].model_validate(value)
        for name, value in row.payload["args"].items()
    }
    version_id = uuid.UUID(row.payload["agent_version_id"])
    try:
        provider = await ctx.providers.get(version_id, kind)  # type: ignore[arg-type]
        answer = await getattr(provider, op)(**args, idem_key=row.idem_key)
    except connector_errors.ConnectorError as e:
        raise DeliveryError(f"{type(e).__name__}: {e}", retry=e.retryable) from e
    if isinstance(answer, SendResult) and answer.status == "failed":
        # The provider took the request and said no: retrying the same message won't help.
        why = f" ({answer.detail})" if answer.detail else ""
        raise DeliveryError(f"the provider reported the message failed{why}", retry=False)
    if isinstance(answer, BaseModel):
        dumped: dict[str, Any] = answer.model_dump(mode="json")
        return dumped
    return {"id": str(answer)} if answer is not None else None


def deliverers() -> dict[str, Deliverer]:
    from ringbridge_server import webhooks  # webhooks imports this module

    return {"webhook": webhooks.deliver, "connector": deliver_connector}


# ------------------------------------------------------------------ dispatch


def backoff_s(attempts: int, base_s: float, rng: random.Random | None = None) -> float:
    """Exponential, capped, with jitter: between half and all of `base * 2^(attempts-1)`, so
    rows that failed together don't all come back at the same moment."""
    full = min(BACKOFF_CAP_S, base_s * 2 ** max(attempts - 1, 0))
    draw = rng.random() if rng is not None else random.random()  # noqa: S311 - jitter, not a secret
    return float(full * (0.5 + 0.5 * draw))


async def _claim(
    maker: async_sessionmaker[AsyncSession], now: datetime, lease_s: float, batch_size: int
) -> list[Claimed]:
    """Take due rows: count the attempt and push `next_attempt_at` out by the lease, committed
    before anything is sent. If this run dies, the rows come due again when the lease ends."""
    async with maker() as session, session.begin():
        rows = list(
            await session.scalars(
                select(OutboxEvent)
                .where(OutboxEvent.status == "pending", OutboxEvent.next_attempt_at <= now)
                .order_by(OutboxEvent.next_attempt_at, OutboxEvent.created_at)
                .limit(batch_size)
                .with_for_update(skip_locked=True)
            )
        )
        for row in rows:
            row.attempts += 1
            row.next_attempt_at = now + timedelta(seconds=lease_s)
        return [
            Claimed(
                r.id,
                r.project_id,
                r.connector,
                r.event_type,
                dict(r.payload),
                r.url,
                r.signing_secret,
                r.idem_key,
                r.attempts,
            )
            for r in rows
        ]


async def _settle(
    maker: async_sessionmaker[AsyncSession],
    claimed: Claimed,
    error: DeliveryError | None,
    result: dict[str, Any] | None,
    now: datetime,
    report: DispatchReport,
    *,
    max_attempts: int,
    backoff_base_s: float,
    rng: random.Random | None,
) -> None:
    """Write one row's result, if this run's claim on it still stands."""
    async with maker() as session, session.begin():
        row = await session.get(OutboxEvent, claimed.id, with_for_update=True)
        if row is None or row.status != "pending" or row.attempts != claimed.attempts:
            report.lost_claim += 1  # the lease ran out and another run has it now
            return
        if error is None:
            row.status, row.delivered_at, row.last_error = "delivered", now, None
            row.result = result
            report.delivered += 1
            return
        row.last_error = str(error)[:2000]
        if not error.retry or row.attempts >= max_attempts:
            row.status = "dead"
            report.dead += 1
            log.warning(
                "outbox row dead-lettered",
                extra={
                    "outbox_id": str(row.id),
                    "connector": row.connector,
                    "event_type": row.event_type,
                    "attempts": row.attempts,
                    "error": row.last_error,
                },
            )
        else:
            row.next_attempt_at = now + timedelta(
                seconds=backoff_s(row.attempts, backoff_base_s, rng)
            )
            report.retried += 1


async def dispatch_pending(
    maker: async_sessionmaker[AsyncSession],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    providers: Providers | None = None,
    handlers: Mapping[str, Deliverer] | None = None,
    now: datetime | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    backoff_base_s: float = DEFAULT_BACKOFF_BASE_S,
    batch_size: int = BATCH_SIZE,
    allow_private: bool = False,
    rng: random.Random | None = None,
) -> DispatchReport:
    """Deliver every due row once.

    Without a `transport`, webhooks go through `egress.guarded_transport`, which refuses
    non-public destinations unless `allow_private`. Without `providers`, connectors are built
    from each row's agent version."""

    def clock() -> datetime:
        return now or datetime.now(UTC)

    report = DispatchReport()
    lease_s = timeout_s + LEASE_MARGIN_S
    # One row at a time: each claim's lease covers only its own delivery.
    first = await _claim(maker, clock(), lease_s, 1)
    if not first:
        return report
    handlers = handlers or deliverers()
    own_providers = providers is None
    providers = providers or SpecProviders(maker)
    transport = transport or egress.guarded_transport(allow_private=allow_private)
    try:
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as http:
            ctx = Context(http, providers, clock())
            claimed, done = first, 0
            while claimed and done < batch_size:
                [row] = claimed
                done += 1
                error, result = await _deliver_one(handlers, row, ctx, timeout_s)
                await _settle(
                    maker,
                    row,
                    error,
                    result,
                    clock(),
                    report,
                    max_attempts=max_attempts,
                    backoff_base_s=backoff_base_s,
                    rng=rng,
                )
                if done < batch_size:
                    claimed = await _claim(maker, clock(), lease_s, 1)
    finally:
        if own_providers:
            await providers.aclose()
    log.info(
        "outbox dispatch",
        extra={
            "delivered": report.delivered,
            "retried": report.retried,
            "dead": report.dead,
            "lost_claim": report.lost_claim,
        },
    )
    return report


async def _deliver_one(
    handlers: Mapping[str, Deliverer], row: Claimed, ctx: Context, timeout_s: float
) -> tuple[DeliveryError | None, dict[str, Any] | None]:
    handler = handlers.get(row.connector)
    if handler is None:
        return DeliveryError(f"no deliverer for connector '{row.connector}'", retry=False), None
    try:
        return None, await asyncio.wait_for(handler(row, ctx), timeout_s)
    except DeliveryError as e:
        return e, None
    except TimeoutError:
        return DeliveryError(f"timed out after {timeout_s:g} s", retry=True), None
    except Exception as e:  # a bug or an unexpected library error: retry, and say so
        log.exception("outbox delivery raised", extra={"outbox_id": str(row.id)})
        return DeliveryError(f"{type(e).__name__}: {e}", retry=True), None


async def replay(
    session: AsyncSession,
    project_id: uuid.UUID,
    ids: list[uuid.UUID] | None = None,
    *,
    now: datetime | None = None,
) -> int:
    """Send dead rows again: the given ones, or every dead row of the project. They keep their
    `idem_key`, so a row that did get through before is still not done twice. Returns how many
    rows were requeued."""
    query = (
        update(OutboxEvent)
        .where(OutboxEvent.project_id == project_id, OutboxEvent.status == "dead")
        .values(status="pending", attempts=0, next_attempt_at=now or datetime.now(UTC))
        .returning(OutboxEvent.id)
    )
    if ids is not None:
        query = query.where(OutboxEvent.id.in_(ids))
    return len(list(await session.scalars(query)))


async def run_forever(
    maker: async_sessionmaker[AsyncSession],
    interval_s: float,
    **options: Any,
) -> None:
    """Dispatch now, then every `interval_s`. Failures are logged; the loop keeps going."""
    while True:
        try:
            await dispatch_pending(maker, **options)
        except Exception:
            log.exception("outbox dispatch failed")
        await asyncio.sleep(interval_s)
