"""The worker's side of the control plane's internal API (docs/control-plane.md)."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import httpx

# Refresh the short-lived token this long before it expires.
REFRESH_MARGIN_S = 60


@dataclass(frozen=True)
class RoutedAgent:
    id: str
    name: str
    version_id: str
    version: int
    spec: dict[str, Any]


@dataclass(frozen=True)
class Route:
    call_id: str
    action: str  # "answer" or "reject"
    reason: str | None
    agent: RoutedAgent | None
    caller_number: str | None
    transfer: dict[str, Any] | None = None  # outbound_trunk_id, from_number

    @classmethod
    def from_json(cls, body: dict[str, Any]) -> Route:
        agent = body.get("agent")
        return cls(
            call_id=body["call"]["id"],
            action=body["action"],
            reason=body.get("reason"),
            agent=RoutedAgent(**agent) if agent else None,
            caller_number=(body.get("caller") or {}).get("number"),
            transfer=body.get("transfer"),
        )


class ControlPlane:
    """Exchanges the shared worker secret for short-lived tokens and refreshes them itself."""

    def __init__(
        self,
        base_url: str,
        secret: str,
        *,
        timeout_s: float = 10,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._http = httpx.AsyncClient(base_url=base_url, timeout=timeout_s, transport=transport)
        self._secret = secret
        self._token = ""
        self._expires_at = 0.0

    async def _auth(self) -> dict[str, str]:
        if time.time() > self._expires_at - REFRESH_MARGIN_S:
            r = await self._http.post(
                "/internal/auth/token", headers={"authorization": f"Bearer {self._secret}"}
            )
            r.raise_for_status()
            body = r.json()
            self._token, self._expires_at = body["token"], float(body["expires_at"])
        return {"authorization": f"Bearer {self._token}"}

    async def route_inbound(
        self, room: str, to_number: str, from_number: str | None, trace_id: str | None = None
    ) -> Route:
        r = await self._http.post(
            "/internal/calls/inbound",
            json={
                "livekit_room": room,
                "to_number": to_number,
                "from_number": from_number,
                "trace_id": trace_id,
            },
            headers=await self._auth(),
        )
        r.raise_for_status()
        return Route.from_json(r.json())

    async def route_existing(self, call_id: str) -> Route:
        """The decision for a call the control plane placed itself (outbound)."""
        r = await self._http.get(f"/internal/calls/{call_id}/route", headers=await self._auth())
        r.raise_for_status()
        return Route.from_json(r.json())

    async def send_events(self, call_id: str, events: list[dict[str, Any]]) -> dict[str, Any]:
        r = await self._http.post(
            f"/internal/calls/{call_id}/events", json={"events": events}, headers=await self._auth()
        )
        r.raise_for_status()
        result: dict[str, Any] = r.json()
        return result

    async def aclose(self) -> None:
        await self._http.aclose()
