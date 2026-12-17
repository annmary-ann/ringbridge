"""The outbox, seen from outside: what is waiting, what failed, and sending dead rows again
(#24, ADR-0010). Payloads and signing secrets are never returned: rows can hold contact details
and message bodies."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ringbridge_server import outbox
from ringbridge_server.api.deps import ProjectDep, SessionDep
from ringbridge_server.models import OutboxEvent

router = APIRouter(prefix="/v1/outbox", tags=["outbox"])

Status = Literal["pending", "delivered", "dead"]


class OutboxRowOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    connector: str
    event_type: str
    aggregate_type: str
    aggregate_id: str | None
    status: str
    attempts: int
    next_attempt_at: datetime
    last_error: str | None
    result: dict[str, Any] | None = Field(
        description="What the destination answered: a webhook's HTTP status, a message's "
        "provider id and status"
    )
    delivered_at: datetime | None
    created_at: datetime


class ReplayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ids: list[uuid.UUID] | None = Field(
        default=None, max_length=1000, description="Dead rows to send again; omit for all of them"
    )


class ReplayResult(BaseModel):
    requeued: int


@router.get("")
async def list_rows(
    session: SessionDep,
    project_id: ProjectDep,
    status: Status | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> list[OutboxRowOut]:
    """Newest first, optionally only one status (`dead` shows what needs attention)."""
    query = select(OutboxEvent).where(OutboxEvent.project_id == project_id)
    if status is not None:
        query = query.where(OutboxEvent.status == status)
    rows = await session.scalars(
        query.order_by(OutboxEvent.created_at.desc(), OutboxEvent.id).limit(limit)
    )
    return [OutboxRowOut.model_validate(r) for r in rows]


@router.post("/replay")
async def replay(body: ReplayRequest, session: SessionDep, project_id: ProjectDep) -> ReplayResult:
    """Send dead rows again, now, with a fresh set of attempts. Each keeps its idempotency key,
    so one that did get through before still isn't done twice. Rows that aren't dead are left
    alone."""
    return ReplayResult(requeued=await outbox.replay(session, project_id, body.ids))
