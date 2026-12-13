"""The SSRF guard for outgoing webhooks: no request reaches a non-public address."""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable
from typing import Any

import httpcore
import httpx
import pytest

from ringbridge_server.egress import (
    BlockedDestinationError,
    guarded_transport,
    is_public,
    literal_problem,
)

pytestmark = pytest.mark.anyio

PUBLIC = "93.184.216.34"


@pytest.mark.parametrize(
    ("address", "public"),
    [
        (PUBLIC, True),
        ("2606:2800:220:1:248:1893:25c8:1946", True),
        ("127.0.0.1", False),
        ("10.1.2.3", False),
        ("172.16.0.1", False),
        ("192.168.0.1", False),
        ("169.254.169.254", False),  # cloud metadata
        ("100.64.0.1", False),  # shared address space (CGNAT)
        ("0.0.0.0", False),  # noqa: S104 - an address under test, not a bind
        ("224.0.0.1", False),  # multicast
        ("::1", False),
        ("fd00::1", False),  # unique local
        ("fe80::1", False),  # link-local
        ("::ffff:127.0.0.1", False),  # IPv4-mapped loopback
        ("::ffff:93.184.216.34", True),
    ],
)
def test_is_public(address: str, public: bool) -> None:
    assert is_public(ipaddress.ip_address(address)) is public


@pytest.mark.parametrize(
    ("url", "refused"),
    [
        ("https://hooks.example.com/x", False),
        (f"http://{PUBLIC}/x", False),
        ("http://localhost:8088/x", True),
        ("http://LOCALHOST./x", True),
        ("http://db.localhost/x", True),
        ("http://127.0.0.1/x", True),
        ("http://[::1]:8080/x", True),
        ("http://10.0.0.5/x", True),
    ],
)
def test_literal_problem(url: str, refused: bool) -> None:
    assert (literal_problem(url) is not None) is refused


class _Inner(httpcore.AsyncNetworkBackend):
    """Records where the guard connects, and connects nowhere."""

    def __init__(self) -> None:
        self.connected: list[tuple[str, int]] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.connected.append((host, port))
        raise httpcore.ConnectError("test backend does not connect")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise NotImplementedError

    async def sleep(self, seconds: float) -> None:
        return None


def _resolver(*addresses: str) -> Any:
    async def resolve(host: str, port: int) -> list[str]:
        return list(addresses)

    return resolve


async def _post(transport: httpx.AsyncBaseTransport, url: str) -> None:
    async with httpx.AsyncClient(transport=transport) as client:
        await client.post(url, content=b"{}")


async def test_connects_to_the_checked_address_of_a_public_name() -> None:
    inner = _Inner()
    transport = guarded_transport(resolver=_resolver(PUBLIC), inner=inner)
    with pytest.raises(httpx.ConnectError):
        await _post(transport, "https://hooks.example.com/x")
    # The address that passed the check, not the name: a second lookup cannot rebind it.
    assert inner.connected == [(PUBLIC, 443)]


@pytest.mark.parametrize(
    "addresses",
    [("10.0.0.7",), ("169.254.169.254",), (PUBLIC, "127.0.0.1"), ("fe80::1%eth0",)],
)
async def test_a_name_resolving_to_any_private_address_is_blocked(
    addresses: tuple[str, ...],
) -> None:
    inner = _Inner()
    transport = guarded_transport(resolver=_resolver(*addresses), inner=inner)
    with pytest.raises(BlockedDestinationError):
        await _post(transport, "https://rebind.example.com/x")
    assert inner.connected == []


async def test_ip_literals_are_checked_with_the_real_resolver() -> None:
    with pytest.raises(BlockedDestinationError):
        await _post(guarded_transport(), "http://127.0.0.1:9/x")


async def test_unresolvable_names_are_an_ordinary_connect_error() -> None:
    async def fails(host: str, port: int) -> list[str]:
        raise OSError("Name or service not known")

    with pytest.raises(httpx.ConnectError):
        await _post(guarded_transport(resolver=fails, inner=_Inner()), "https://nx.example/x")


async def test_allow_private_turns_the_guard_off() -> None:
    # Nothing listens on port 9 (discard), so this proves only that the guard let it through.
    with pytest.raises(httpx.ConnectError):
        await _post(guarded_transport(allow_private=True), "http://127.0.0.1:9/x")


async def test_redirects_are_not_followed() -> None:
    def redirect(request: httpx.Request) -> httpx.Response:
        return httpx.Response(307, headers={"location": "http://127.0.0.1/internal"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(redirect)) as client:
        response = await client.post("https://hooks.example.com/x")
    assert response.status_code == 307  # a non-2xx: the dispatcher retries, never follows
