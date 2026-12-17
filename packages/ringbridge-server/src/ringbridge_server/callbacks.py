"""Callbacks: a person should call the caller back (#26).

A handoff that didn't connect (nobody answered, the person said no, it was after hours, or the
transfer failed) opens one, with the caller ID as the number to call. The message the caller
then leaves fills in their name, a better number and what to pass on. When the call ends, the
`callback.requested` webhook carries all of it, once. `ringbridge callbacks list` shows the
open ones; `done` closes one.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ringbridge_core.events import Handoff, MessageTaken
from ringbridge_core.webhooks import new_envelope
from ringbridge_server import webhooks
from ringbridge_server.models import Call, Callback


async def on_handoff(session: AsyncSession, call: Call, event: Handoff) -> None:
    if event.outcome == "connected":
        return
    await session.execute(
        insert(Callback)
        .values(
            call_id=call.id,
            project_id=call.project_id,
            reason=event.outcome,
            callback_number=call.from_number,
        )
        .on_conflict_do_nothing(index_elements=["call_id"])
    )


async def on_message(session: AsyncSession, call: Call, event: MessageTaken) -> None:
    """The caller's message. It belongs to the handoff before it; without one (a spec that takes
    messages some other way) it still opens a callback."""
    values = {
        "name": event.name,
        "callback_number": event.callback_number or call.from_number,
        "message": event.message,
    }
    stmt = insert(Callback).values(
        call_id=call.id, project_id=call.project_id, reason="failed", **values
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=["call_id"],
            set_={
                "name": func.coalesce(stmt.excluded.name, Callback.name),
                "callback_number": stmt.excluded.callback_number,
                "message": stmt.excluded.message,
            },
        )
    )


async def on_call_ended(session: AsyncSession, call: Call) -> None:
    """Send `callback.requested` once the call is over and the message, if any, is in."""
    callback = await session.get(Callback, call.id, with_for_update=True)
    if callback is None or callback.notified_at is not None:
        return
    callback.notified_at = datetime.now(UTC)
    envelope = new_envelope(
        type_="callback.requested",
        project_id=call.project_id,
        call_id=call.id,
        created_at=callback.notified_at,
        data={
            "call_id": str(call.id),
            "reason": callback.reason,
            "name": callback.name,
            "callback_number": callback.callback_number,
            "message": callback.message,
            "from_number": call.from_number,
            "to_number": call.to_number,
        },
    )
    await webhooks.enqueue_event(session, envelope)
