"""Keep LiveKit's SIP setup equal to the database, without anyone calling `/sync` (#77).

LiveKit keeps trunks and dispatch rules in Redis. When Redis loses them (the dev stack doesn't
persist it; production Redis can be flushed or replaced), calls stop routing until someone
re-syncs. The reconciler fixes that at server start and every few minutes:

1. every inbound trunk is synced, which recreates whatever LiveKit lost;
2. trunks and dispatch rules that Ringbridge created (`ringbridge_trunk_id` in their metadata)
   but that aren't the current ones in the database are deleted. Anything else in LiveKit is
   never touched.

A Postgres advisory lock makes sure only one server instance reconciles at a time.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ringbridge_server import routing
from ringbridge_server.models import SipTrunk
from ringbridge_server.telephony import SipControl

log = logging.getLogger("ringbridge.reconcile")

# Arbitrary but fixed: the advisory lock id every server instance agrees on ("RNGB").
LOCK_ID = 0x524E4742


@dataclass
class Report:
    ran: bool = True
    trunks: int = 0
    recreated: list[str] = field(default_factory=list)  # trunk names re-created in LiveKit
    orphans_removed: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def drift(self) -> bool:
        return bool(self.recreated or self.orphans_removed)


async def reconcile(maker: async_sessionmaker[AsyncSession], sip: SipControl) -> Report:
    async with maker() as session, session.begin():
        if not await session.scalar(text("SELECT pg_try_advisory_xact_lock(:id)"), {"id": LOCK_ID}):
            return Report(ran=False)  # another instance is reconciling right now
        report = Report()
        trunks = list(
            await session.scalars(
                select(SipTrunk).where(SipTrunk.direction != "outbound").with_for_update()
            )
        )
        for trunk in trunks:
            report.trunks += 1
            before = (trunk.livekit_trunk_id, trunk.livekit_dispatch_rule_id)
            await routing.sync_trunk(session, sip, trunk)
            if trunk.sync_status == "error":
                report.errors.append(f"{trunk.name}: {trunk.sync_error}")
            elif before != (trunk.livekit_trunk_id, trunk.livekit_dispatch_rule_id):
                report.recreated.append(trunk.name)

        current = {i for t in trunks for i in (t.livekit_trunk_id, t.livekit_dispatch_rule_id) if i}
        try:
            managed = await sip.list_managed()
        except Exception as e:  # LiveKit down: nothing more to do this round
            report.errors.append(f"listing LiveKit objects failed: {e!r}")
            managed = []
        # Rules first, so a trunk is never deleted while a rule still points at it.
        for item in sorted(managed, key=lambda m: m.kind != "rule"):
            if item.livekit_id in current:
                continue
            try:
                await sip.delete_managed(item)
                report.orphans_removed += 1
            except Exception as e:
                report.errors.append(f"deleting {item.kind} {item.livekit_id} failed: {e!r}")

    level = logging.WARNING if report.drift or report.errors else logging.INFO
    log.log(
        level,
        "SIP reconcile",
        extra={
            "trunks": report.trunks,
            "recreated": report.recreated,
            "orphans_removed": report.orphans_removed,
            "errors": report.errors,
        },
    )
    return report


async def run_forever(
    maker: async_sessionmaker[AsyncSession], sip: SipControl, interval_s: float
) -> None:
    """Reconcile now, then every `interval_s`. Failures are logged; the loop keeps going."""
    while True:
        try:
            await reconcile(maker, sip)
        except Exception:
            log.exception("SIP reconcile failed")
        await asyncio.sleep(interval_s)
