"""LiveKit webhooks: close calls even when the agent worker never reports the end (#76).

The worker sends `call.ended` when the caller hangs up, but a worker can crash, lose its
connection, or have its shutdown hook cut short when the room is torn down (telephony spike, #5).
LiveKit tells the control plane itself when a room finishes or a SIP caller leaves, and an open
call for that room is closed here. Whichever arrives first (worker or webhook) wins; the other is
a no-op, so replays and both orders are safe.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, status
from livekit import api
from livekit.protocol.models import ParticipantInfo
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from ringbridge_core.events import STAFF_PREFIX
from ringbridge_server import callbacks, postcall, recordings, webhooks
from ringbridge_server.api.deps import SessionDep, SettingsDep, SipDep
from ringbridge_server.models import Call, CallEvent

router = APIRouter(prefix="/internal/livekit", tags=["internal (LiveKit)"])

_SIP = ParticipantInfo.Kind.Value("SIP")


class WebhookResult(BaseModel):
    event: str
    room: str | None
    action: Literal[
        "closed",
        "already_closed",
        "unknown_room",
        "ignored",
        "recording",
        "ready",
        "failed",
        "hung_up",
    ]


def _verify(body: str, auth: str, settings: SettingsDep) -> api.WebhookEvent:
    receiver = api.WebhookReceiver(
        api.TokenVerifier(settings.livekit_api_key, settings.livekit_api_secret.get_secret_value())
    )
    try:
        return receiver.receive(body, auth)
    except Exception:  # bad signature, wrong key, tampered body, expired token: all the same
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "webhook signature check failed"
        ) from None


def _closing_reason(event: api.WebhookEvent) -> str | None:
    """Which events end a call, and why. Anything else is ignored."""
    if event.event == "room_finished":
        return "room_finished"
    if event.event == "participant_left" and event.participant.kind == _SIP:
        return "caller_left"
    return None


@router.post(
    "/webhook",
    responses={401: {"description": "Not signed by this deployment's LiveKit"}},
)
async def livekit_webhook(
    request: Request, session: SessionDep, settings: SettingsDep, sip: SipDep
) -> WebhookResult:
    """LiveKit posts here (configured under `webhook:` in its config). Always answers 200 for a
    valid event, so LiveKit doesn't retry events that need nothing done."""
    body = (await request.body()).decode("utf-8", errors="replace")
    auth = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    event = _verify(body, auth, settings)
    if event.event.startswith("egress_"):
        action = await recordings.on_egress_event(session, event.egress_info)
        room = event.egress_info.room_name or None
        return WebhookResult(event=event.event, room=room, action=action)
    room = event.room.name or None
    if room is not None and event.event == "participant_left" and event.participant.kind == _SIP:
        transferred = await session.scalar(
            select(Call.id).where(Call.livekit_room == room, Call.end_reason == "transferred")
        )
        if transferred is not None:
            # After a warm transfer the caller and the person are alone in the room: when one
            # hangs up, hang up the other (the agent has already left).
            await sip.hang_up(room)
            return WebhookResult(event=event.event, room=room, action="hung_up")
        if event.participant.identity.startswith(STAFF_PREFIX):
            # The person's leg of a transfer that didn't connect: the caller is still talking.
            return WebhookResult(event=event.event, room=room, action="ignored")
    reason = _closing_reason(event)
    if reason is None or room is None:
        return WebhookResult(event=event.event, room=room, action="ignored")

    call = await session.scalar(select(Call).where(Call.livekit_room == room).with_for_update())
    if call is None:
        return WebhookResult(event=event.event, room=room, action="unknown_room")
    if call.ended_at is not None:
        return WebhookResult(event=event.event, room=room, action="already_closed")

    now = datetime.now(UTC)
    final = "completed" if call.answered_at is not None else "canceled"
    call.status, call.end_reason, call.ended_at = final, reason, now
    call.started_at = call.started_at or now

    # Record the end in the call's event history too, after everything already there.
    last_seq = await session.scalar(
        select(func.max(CallEvent.seq)).where(CallEvent.call_id == call.id)
    )
    await session.execute(
        insert(CallEvent)
        .values(
            project_id=call.project_id,
            call_id=call.id,
            event_id=f"livekit:{event.id or uuid.uuid4().hex}"[:64],
            seq=(last_seq if last_seq is not None else -1) + 1,
            type="call.ended",
            occurred_at=now,
            payload={"status": final, "reason": reason},
        )
        .on_conflict_do_nothing(index_elements=["call_id", "event_id"])
    )
    await webhooks.enqueue_call_ended_by_server(session, call)
    await postcall.schedule(session, call, grace_s=settings.postcall_grace_s)
    await callbacks.on_call_ended(session, call)
    return WebhookResult(event=event.event, room=room, action="closed")
