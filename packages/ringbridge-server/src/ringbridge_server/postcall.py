"""Post-call work: every finished call gets its outcome read from the transcript (#23).

When a call ends (the worker's `call.ended`, or LiveKit closing the room), `schedule` writes a
`post_call_runs` row in the same transaction, due after a short grace period so the last batch
of transcript events can land. `run_due` then works through due rows the way the outbox does
(ADR-0006, as amended): it claims one row with a lease and commits that before calling the LLM,
so a crash mid-extraction leaves a row that comes due again when the lease ends. The result is
written in one transaction with the `call.analyzed` webhook, and only by the run whose claim
still stands, so a run that outlived its lease can't store a second answer.

Extraction itself is in `extraction.py`: the agent's own LLM, the spec's `post_call.extract`
fields, validation and one repair. A wrong answer is stored as `failed` with its problems, not
as an outcome. Follow-ups (`post_call.follow_ups`) and the recording upload come later
(#27 for recordings).
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ringbridge_core.spec import AgentSpec
from ringbridge_server import extraction, webhooks
from ringbridge_server.extraction import ChatLLM, ExtractionError
from ringbridge_server.models import AgentVersion, Call, CallEvent, PostCallRun
from ringbridge_server.outbox import backoff_s

log = logging.getLogger("ringbridge.postcall")

DEFAULT_GRACE_S = 10.0
DEFAULT_TIMEOUT_S = 300.0  # a local CPU model reads a long transcript slowly
DEFAULT_MAX_ATTEMPTS = 4
DEFAULT_BACKOFF_BASE_S = 60.0
LEASE_MARGIN_S = 60.0

LLMFactory = Callable[[AgentSpec], ChatLLM]


@dataclass
class RunReport:
    done: int = 0
    failed: int = 0
    skipped: int = 0
    retried: int = 0
    lost_claim: int = 0


def default_llm(spec: AgentSpec) -> ChatLLM:
    return extraction.llm_for(spec, os.environ)


async def schedule(
    session: AsyncSession,
    call: Call,
    *,
    grace_s: float = DEFAULT_GRACE_S,
    now: datetime | None = None,
) -> bool:
    """Queue the call's post-call run, in the caller's transaction. Once per call."""
    at = (now or datetime.now(UTC)) + timedelta(seconds=grace_s)
    inserted = await session.scalar(
        insert(PostCallRun)
        .values(call_id=call.id, project_id=call.project_id, next_attempt_at=at)
        .on_conflict_do_nothing(index_elements=["call_id"])
        .returning(PostCallRun.call_id)
    )
    return inserted is not None


# ------------------------------------------------------------------ what the LLM reads


def transcript_of(events: list[CallEvent]) -> tuple[str, int]:
    """The conversation as text, with what the agent's tools did in line, and how many turns."""
    lines, turns = [], 0
    for e in sorted(events, key=lambda e: (e.seq, e.occurred_at)):
        if e.type == "turn":
            text = str(e.payload.get("text", "")).strip()
            if text:
                turns += 1
                who = "Caller" if e.payload.get("speaker") == "caller" else "Agent"
                lines.append(f"{who}: {text}")
        elif e.type == "tool_result":
            name = e.payload.get("name", "a tool")
            lines.append(f"[action: {name} {'succeeded' if e.payload.get('ok') else 'failed'}]")
    return "\n".join(lines), turns


def context_of(call: Call) -> str:
    facts = [f"Direction: {call.direction}"]
    if call.end_reason:
        facts.append(f"Ended: {call.end_reason}")
    return "\n".join(facts) + "\n\n"


# ------------------------------------------------------------------ running


@dataclass(frozen=True)
class _Claim:
    call_id: uuid.UUID
    attempts: int


async def _claim(
    maker: async_sessionmaker[AsyncSession], now: datetime, lease_s: float
) -> _Claim | None:
    async with maker() as session, session.begin():
        row = await session.scalar(
            select(PostCallRun)
            .where(PostCallRun.status == "pending", PostCallRun.next_attempt_at <= now)
            .order_by(PostCallRun.next_attempt_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if row is None:
            return None
        row.attempts += 1
        row.next_attempt_at = now + timedelta(seconds=lease_s)
        return _Claim(row.call_id, row.attempts)


@dataclass
class _Result:
    status: str  # done, failed, skipped, retry
    outcome: dict[str, Any] | None = None
    problems: list[str] | None = None
    error: str | None = None
    model: str | None = None


async def _work(
    maker: async_sessionmaker[AsyncSession], claim: _Claim, llm_for: LLMFactory, timeout_s: float
) -> _Result:
    async with maker() as session:
        call = await session.get(Call, claim.call_id)
        if call is None:  # pragma: no cover - the run is deleted with its call
            return _Result("skipped", error="the call is gone")
        version = (
            await session.get(AgentVersion, call.agent_version_id)
            if call.agent_version_id
            else None
        )
        events = list(
            await session.scalars(
                select(CallEvent).where(
                    CallEvent.call_id == call.id, CallEvent.type.in_(("turn", "tool_result"))
                )
            )
        )
    if version is None:
        return _Result("skipped", error="no agent version: nothing says what to extract")
    spec = AgentSpec.model_validate(version.spec)
    fields = spec.spec.post_call.extract
    if not fields:
        return _Result("skipped", error="the agent's post_call.extract is empty")
    transcript, turns = transcript_of(events)
    if not turns:
        return _Result("skipped", error="nobody spoke: there is no conversation to read")
    try:
        llm = llm_for(spec)
        result = await asyncio.wait_for(
            extraction.extract(llm, fields, transcript, context=context_of(call)), timeout_s
        )
    except ExtractionError as e:
        return _Result("retry" if e.retry else "failed", error=str(e))
    except TimeoutError:
        return _Result("retry", error=f"extraction took over {timeout_s:g} s")
    if result.outcome is None:
        return _Result("failed", problems=result.problems, model=result.model, error="invalid")
    return _Result("done", outcome=result.outcome, model=result.model)


async def _settle(
    maker: async_sessionmaker[AsyncSession],
    claim: _Claim,
    result: _Result,
    now: datetime,
    report: RunReport,
    *,
    max_attempts: int,
    backoff_base_s: float,
) -> None:
    async with maker() as session, session.begin():
        row = await session.get(PostCallRun, claim.call_id, with_for_update=True)
        if row is None or row.status != "pending" or row.attempts != claim.attempts:
            report.lost_claim += 1
            return
        row.last_error = result.error[:2000] if result.error else None
        row.model = result.model or row.model
        if result.status == "retry" and row.attempts < max_attempts:
            row.next_attempt_at = now + timedelta(seconds=backoff_s(row.attempts, backoff_base_s))
            report.retried += 1
            return
        row.status = "failed" if result.status == "retry" else result.status
        row.completed_at = now
        if row.status == "done":
            row.outcome, row.problems = result.outcome, []
            call = await session.get(Call, row.call_id)
            if call is not None and result.outcome is not None:
                await webhooks.enqueue_call_analyzed(session, call, result.outcome, occurred_at=now)
            report.done += 1
        elif row.status == "failed":
            row.problems = result.problems or []
            report.failed += 1
            log.warning(
                "post-call extraction failed",
                extra={
                    "call_id": str(row.call_id),
                    "problems": row.problems,
                    "error": row.last_error,
                },
            )
        else:
            report.skipped += 1


async def run_due(
    maker: async_sessionmaker[AsyncSession],
    *,
    llm_for: LLMFactory = default_llm,
    now: datetime | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    backoff_base_s: float = DEFAULT_BACKOFF_BASE_S,
    limit: int = 20,
) -> RunReport:
    """Run due post-call rows, one at a time, up to `limit`."""

    def clock() -> datetime:
        return now or datetime.now(UTC)

    report = RunReport()
    for _ in range(limit):
        claim = await _claim(maker, clock(), timeout_s + LEASE_MARGIN_S)
        if claim is None:
            break
        try:
            result = await _work(maker, claim, llm_for, timeout_s)
        except Exception as e:  # a bug or bad data: retry, and say so
            log.exception("post-call run raised", extra={"call_id": str(claim.call_id)})
            result = _Result("retry", error=f"{type(e).__name__}: {e}")
        await _settle(
            maker,
            claim,
            result,
            clock(),
            report,
            max_attempts=max_attempts,
            backoff_base_s=backoff_base_s,
        )
    return report


async def run_forever(
    maker: async_sessionmaker[AsyncSession], interval_s: float, **options: Any
) -> None:
    while True:
        try:
            await run_due(maker, **options)
        except Exception:
            log.exception("post-call loop failed")
        await asyncio.sleep(interval_s)
