"""LiveKit's SIP setup heals itself: restarts, leftovers, several servers at once (#77)."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from ringbridge_server import reconcile
from ringbridge_server.db import make_sessionmaker
from ringbridge_server.telephony import Managed, TrunkSpec
from ringbridge_server.testing import InMemorySip

pytestmark = [pytest.mark.anyio, pytest.mark.integration]


async def trunk(client: httpx.AsyncClient, name: str, **fields: Any) -> dict[str, Any]:
    body = {"name": name, "direction": "inbound", "allowed_addresses": ["10.0.0.0/8"]} | fields
    r = await client.post("/v1/sip-trunks", json=body)
    assert r.status_code == 201, r.text
    return dict(r.json())


async def test_trunks_lost_by_livekit_are_recreated(
    client: httpx.AsyncClient, sip: InMemorySip
) -> None:
    a = await trunk(client, "a")
    await client.post("/v1/phone-numbers", json={"e164": "+914842000123", "sip_trunk_id": a["id"]})
    await trunk(client, "outgoing", direction="outbound", sip_address="sip.example")

    in_sync = (await client.post("/v1/sip-trunks/reconcile")).json()
    assert in_sync == {
        "ran": True,
        "trunks": 2,  # inbound and outbound trunks alike
        "recreated": [],
        "orphans_removed": 0,
        "errors": [],
    }

    sip.wipe()  # LiveKit restarted with a non-persistent Redis
    healed = (await client.post("/v1/sip-trunks/reconcile")).json()
    assert healed["recreated"] == ["a"]  # "outgoing" has no number yet: nothing to recreate
    after = (await client.get(f"/v1/sip-trunks/{a['id']}")).json()
    assert after["livekit_trunk_id"] != a["livekit_trunk_id"]
    assert sip.numbers(after["livekit_trunk_id"]) == ["+914842000123"]
    assert sip.rules[after["livekit_dispatch_rule_id"]] == after["livekit_trunk_id"]


async def test_leftovers_are_removed_and_current_objects_kept(
    client: httpx.AsyncClient, sip: InMemorySip
) -> None:
    keep = await trunk(client, "keep")
    keep_id = uuid.UUID(keep["id"])
    ghost = uuid.uuid4()  # a trunk no longer in the database
    # A stale second copy of "keep" (e.g. from a sync interrupted halfway) ...
    sip.trunks["ST_stale"] = TrunkSpec(id=keep_id, name="keep", numbers=[])
    # ... and a trunk plus rule whose Ringbridge trunk was deleted.
    sip.trunks["ST_orphan"] = TrunkSpec(id=ghost, name="ghost", numbers=[])
    sip.rules["SDR_orphan"], sip.rule_owner["SDR_orphan"] = "ST_orphan", str(ghost)

    report = (await client.post("/v1/sip-trunks/reconcile")).json()
    assert report["orphans_removed"] == 3
    assert set(sip.trunks) == {keep["livekit_trunk_id"]}
    assert set(sip.rules) == {keep["livekit_dispatch_rule_id"]}


async def test_livekit_down_is_reported_not_raised(
    client: httpx.AsyncClient, sip: InMemorySip
) -> None:
    await trunk(client, "a")
    sip.fail = True
    report = (await client.post("/v1/sip-trunks/reconcile")).json()
    assert report["ran"] is True
    assert len(report["errors"]) == 2  # the trunk sync, and listing LiveKit's objects
    sip.fail = False
    assert (await client.post("/v1/sip-trunks/reconcile")).json()["errors"] == []


async def test_only_one_server_reconciles_at_a_time(
    engine: AsyncEngine, client: httpx.AsyncClient, sip: InMemorySip
) -> None:
    async with engine.connect() as other_server:
        await other_server.execute(text("SELECT pg_advisory_lock(:id)"), {"id": reconcile.LOCK_ID})
        report = (await client.post("/v1/sip-trunks/reconcile")).json()
        assert report["ran"] is False
        await other_server.execute(
            text("SELECT pg_advisory_unlock(:id)"), {"id": reconcile.LOCK_ID}
        )
    assert (await client.post("/v1/sip-trunks/reconcile")).json()["ran"] is True


async def test_background_loop_heals_on_its_own(
    engine: AsyncEngine, client: httpx.AsyncClient, sip: InMemorySip
) -> None:
    await trunk(client, "a")
    sip.wipe()
    task = asyncio.create_task(reconcile.run_forever(make_sessionmaker(engine), sip, 0.05))
    try:
        for _ in range(100):
            if sip.trunks:
                break
            await asyncio.sleep(0.02)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert len(sip.trunks) == 1


async def test_report_drift_flag() -> None:
    assert not reconcile.Report().drift
    assert reconcile.Report(recreated=["a"]).drift
    assert reconcile.Report(orphans_removed=1).drift
    assert Managed("rule", "SDR_1", "t").kind == "rule"
