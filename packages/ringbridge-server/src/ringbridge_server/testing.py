"""Test doubles that ship with the package, so tests elsewhere can reuse them."""

from __future__ import annotations

from ringbridge_server.telephony import Managed, TrunkSpec


class InMemorySip:
    """In-memory stand-in for LiveKit's SIP API, for tests and running without LiveKit.

    Set `fail = True` to make every call raise, as an unreachable LiveKit would.
    """

    def __init__(self) -> None:
        self.trunks: dict[str, TrunkSpec] = {}
        self.rules: dict[str, str] = {}
        self.rule_owner: dict[str, str] = {}
        self.outbound: dict[str, TrunkSpec] = {}
        self.dials: list[dict[str, str]] = []
        self.hung_up: list[str] = []
        self.fail = False
        self.passwords: list[str | None] = []
        self._next = 0

    def _id(self, prefix: str) -> str:
        self._next += 1
        return f"{prefix}_{self._next}"

    async def ensure_trunk(self, trunk: TrunkSpec) -> str:
        if self.fail:
            raise ConnectionError("LiveKit unreachable")
        # Like LiveKit: a stored id that no longer exists means the object must be recreated.
        known = trunk.livekit_trunk_id
        trunk_id = known if known in self.trunks else self._id("ST")
        self.trunks[trunk_id] = trunk
        self.passwords.append(trunk.auth_password)
        return trunk_id

    async def ensure_dispatch(self, trunk: TrunkSpec, livekit_trunk_id: str) -> str:
        known = trunk.livekit_dispatch_rule_id
        rule_id = known if known in self.rules else self._id("SDR")
        self.rules[rule_id] = livekit_trunk_id
        self.rule_owner[rule_id] = str(trunk.id)
        return rule_id

    async def remove_inbound(self, trunk_id: str | None, dispatch_rule_id: str | None) -> None:
        if self.fail:
            raise ConnectionError("LiveKit unreachable")
        self.trunks.pop(trunk_id or "", None)
        self.rules.pop(dispatch_rule_id or "", None)

    async def ensure_outbound(self, trunk: TrunkSpec) -> str:
        if self.fail:
            raise ConnectionError("LiveKit unreachable")
        known = trunk.livekit_outbound_trunk_id
        trunk_id = known if known in self.outbound else self._id("ST_OUT")
        self.outbound[trunk_id] = trunk
        return trunk_id

    async def dial(self, room: str, outbound_trunk_id: str, to: str, metadata: str) -> None:
        if self.fail:
            raise ConnectionError("LiveKit unreachable")
        if outbound_trunk_id not in self.outbound:
            raise LookupError(f"no outbound trunk {outbound_trunk_id}")
        self.dials.append(
            {"room": room, "trunk": outbound_trunk_id, "to": to, "metadata": metadata}
        )

    async def list_managed(self) -> list[Managed]:
        if self.fail:
            raise ConnectionError("LiveKit unreachable")
        out = [Managed("trunk", i, str(t.id)) for i, t in self.trunks.items()]
        out += [Managed("outbound", i, str(t.id)) for i, t in self.outbound.items()]
        return out + [Managed("rule", i, o) for i, o in self.rule_owner.items() if i in self.rules]

    async def delete_managed(self, item: Managed) -> None:
        if item.kind == "trunk":
            self.trunks.pop(item.livekit_id, None)
        elif item.kind == "outbound":
            self.outbound.pop(item.livekit_id, None)
        else:
            self.rules.pop(item.livekit_id, None)
            self.rule_owner.pop(item.livekit_id, None)

    def wipe(self) -> None:
        """What a LiveKit restart with non-persistent Redis does."""
        self.trunks.clear()
        self.rules.clear()
        self.rule_owner.clear()
        self.outbound.clear()

    async def hang_up(self, room: str) -> None:
        if self.fail:
            raise ConnectionError("LiveKit unreachable")
        self.hung_up.append(room)

    async def aclose(self) -> None:
        pass

    def numbers(self, trunk_id: str) -> list[str]:
        return self.trunks[trunk_id].numbers
