"""Calls to return: handoffs that didn't connect, with the caller's message (#26)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ringbridge_server.api.deps import ProjectDep, SessionDep
from ringbridge_server.models import Call, Callback

router = APIRouter(prefix="/v1/callbacks", tags=["callbacks"])


class CallbackOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    call_id: uuid.UUID
    status: Literal["open", "done"]
    reason: str = Field(description="Why the handoff didn't connect: no_answer, declined, ...")
    name: str | None
    callback_number: str | None = Field(description="The caller ID, unless they gave another")
    message: str | None = Field(description="Null when the caller left no message")
    created_at: datetime
    done_at: datetime | None


@router.get("")
async def list_callbacks(
    session: SessionDep,
    project_id: ProjectDep,
    status_: Literal["open", "done", "all"] = Query("open", alias="status"),
    limit: int = Query(100, ge=1, le=500),
) -> list[CallbackOut]:
    """Newest first."""
    query = select(Callback).where(Callback.project_id == project_id)
    if status_ != "all":
        query = query.where(Callback.status == status_)
    rows = await session.scalars(query.order_by(Callback.created_at.desc()).limit(limit))
    return [CallbackOut.model_validate(r) for r in rows]


@router.post("/{call_id}/done", responses={404: {"description": "No callback for this call"}})
async def mark_done(call_id: uuid.UUID, session: SessionDep, project_id: ProjectDep) -> CallbackOut:
    """Someone called back. Doing it again changes nothing."""
    callback = await session.get(Callback, call_id, with_for_update=True)
    call = await session.get(Call, call_id)
    if callback is None or call is None or call.project_id != project_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no callback for this call")
    if callback.status != "done":
        callback.status, callback.done_at = "done", datetime.now(UTC)
    return CallbackOut.model_validate(callback)
