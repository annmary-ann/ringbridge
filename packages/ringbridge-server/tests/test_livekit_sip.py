"""LiveKitSip against a real LiveKit server (the dev stack, `poe up`).

Skipped when LiveKit is not reachable, unless RINGBRIDGE_REQUIRE_LIVEKIT=1 (set in CI's stack job).
"""

from __future__ import annotations

import os
import secrets
import socket
import uuid
from collections.abc import AsyncIterator
from urllib.parse import urlparse

import pytest
from livekit import api

from ringbridge_server.settings import Settings
from ringbridge_server.telephony import ROOM_PREFIX, LiveKitSip, Managed, TrunkSpec

pytestmark = [pytest.mark.anyio, pytest.mark.livekit]


def _reachable(url: str) -> bool:
    parsed = urlparse(url)
    try:
        with socket.create_connection((parsed.hostname or "localhost", parsed.port or 7880), 2):
            return True
    except OSError:
        return False


@pytest.fixture
async def livekit() -> AsyncIterator[LiveKitSip]:
    settings = Settings(_env_file=None)
    if not _reachable(settings.livekit_url):
        reason = f"LiveKit is not reachable at {settings.livekit_url}: start it with `poe up`"
        if os.environ.get("RINGBRIDGE_REQUIRE_LIVEKIT") == "1":
            pytest.fail(reason)
        pytest.skip(reason)
    sip = LiveKitSip(settings)
    yield sip
    await sip.aclose()


async def _inbound_trunk(sip: LiveKitSip, trunk_id: str) -> api.SIPInboundTrunkInfo:
    listed = await sip._lk().sip.list_inbound_trunk(
        api.ListSIPInboundTrunkRequest(trunk_ids=[trunk_id])
    )
    [trunk] = listed.items
    return trunk


async def test_trunk_and_dispatch_rule_lifecycle(livekit: LiveKitSip) -> None:
    # Random numbers: LiveKit refuses two trunks with the same number, and a dev stack
    # may already have trunks registered.
    first, second = (f"+9155501{secrets.randbelow(10**5):05d}" for _ in range(2))
    spec = TrunkSpec(
        id=uuid.uuid4(),
        name=f"test-{uuid.uuid4().hex[:8]}",
        numbers=[first],
        allowed_addresses=["203.0.113.0/24"],
        auth_username="pbx",
        auth_password="initial-secret",
    )
    trunk_id = await livekit.ensure_trunk(spec)
    rule_id = await livekit.ensure_dispatch(spec, trunk_id)
    try:
        info = await _inbound_trunk(livekit, trunk_id)
        assert list(info.numbers) == [first]
        assert list(info.allowed_addresses) == ["203.0.113.0/24"]
        assert info.name == f"ringbridge:{spec.name}"

        rules = await livekit._lk().sip.list_dispatch_rule(
            api.ListSIPDispatchRuleRequest(dispatch_rule_ids=[rule_id])
        )
        [rule] = rules.items
        assert list(rule.trunk_ids) == [trunk_id]
        assert rule.rule.dispatch_rule_individual.room_prefix == ROOM_PREFIX
        assert [a.agent_name for a in rule.room_config.agents] == ["ringbridge"]

        # Syncing again with the stored ids updates in place.
        updated = TrunkSpec(
            id=spec.id,
            name=spec.name,
            numbers=[first, second],
            livekit_trunk_id=trunk_id,
            livekit_dispatch_rule_id=rule_id,
        )
        assert await livekit.ensure_trunk(updated) == trunk_id
        assert await livekit.ensure_dispatch(updated, trunk_id) == rule_id
        info = await _inbound_trunk(livekit, trunk_id)
        assert list(info.numbers) == [first, second]
        assert list(info.allowed_addresses) == []  # emptied, not left as it was

        # Deleted in LiveKit behind our back: the next sync recreates both.
        await livekit.remove_inbound(trunk_id, rule_id)
        trunk_id = await livekit.ensure_trunk(updated)
        rule_id = await livekit.ensure_dispatch(updated, trunk_id)
        assert trunk_id != updated.livekit_trunk_id
        assert rule_id != updated.livekit_dispatch_rule_id
        assert list((await _inbound_trunk(livekit, trunk_id)).numbers) == updated.numbers
    finally:
        await livekit.remove_inbound(trunk_id, rule_id)
    # Removing twice is not an error.
    await livekit.remove_inbound(trunk_id, rule_id)
    gone = await livekit._lk().sip.list_inbound_trunk(
        api.ListSIPInboundTrunkRequest(trunk_ids=[trunk_id])
    )
    assert list(gone.items) == []


async def test_only_ringbridge_objects_are_listed_as_managed(livekit: LiveKitSip) -> None:
    """The reconciler deletes managed leftovers, so foreign trunks must never be listed."""
    sip = livekit._lk().sip
    foreign = await sip.create_inbound_trunk(
        api.CreateSIPInboundTrunkRequest(
            trunk=api.SIPInboundTrunkInfo(
                name="not-ours", numbers=[f"+9155502{secrets.randbelow(10**5):05d}"]
            )
        )
    )
    spec = TrunkSpec(
        id=uuid.uuid4(),
        name=f"ours-{uuid.uuid4().hex[:6]}",
        numbers=[],
        allowed_addresses=["203.0.113.0/24"],  # LiveKit refuses a trunk open to anyone
    )
    ours = await livekit.ensure_trunk(spec)
    rule = await livekit.ensure_dispatch(spec, ours)
    try:
        managed = {
            (m.kind, m.livekit_id): m.ringbridge_trunk_id for m in await livekit.list_managed()
        }
        assert managed[("trunk", ours)] == str(spec.id)
        assert managed[("rule", rule)] == str(spec.id)
        assert ("trunk", foreign.sip_trunk_id) not in managed
        for kind, livekit_id in (("rule", rule), ("trunk", ours)):
            await livekit.delete_managed(Managed(kind, livekit_id, str(spec.id)))  # type: ignore[arg-type]
        left = {m.livekit_id for m in await livekit.list_managed()}
        assert ours not in left
        assert rule not in left
    finally:
        await livekit.remove_inbound(foreign.sip_trunk_id, None)
