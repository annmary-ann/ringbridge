"""Outgoing HTTP to user-supplied URLs, refused for internal addresses (SSRF guard).

Webhook endpoint URLs come from API callers, so without a guard anyone who can register an
endpoint can make the control plane POST to `localhost`, the database, other containers on the
compose network, or a cloud metadata service such as `169.254.169.254`.

The check runs where the connection is made: a custom httpcore network backend resolves the
host, refuses the connection if *any* resolved address is not publicly routable, and then
connects to the checked address itself. Checking a URL and connecting later would leave a gap
for DNS rebinding (a name that resolves to a public address for the check and a private one for
the connection); connecting to the address that was checked closes it. TLS still verifies the
certificate against the host name, because httpcore passes the name, not the address, as SNI.

Redirects are not followed (httpx's default), so a public endpoint cannot bounce a delivery to
an internal one. Proxies from the environment are ignored for the same reason.

`allow_private=True` (`RINGBRIDGE_WEBHOOK_ALLOW_PRIVATE`) turns the guard off, for a receiver
on the same machine during development.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable, Iterable
from typing import Any
from urllib.parse import urlparse

import httpcore
import httpx

Address = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str, int], Awaitable[list[str]]]


class BlockedDestinationError(Exception):
    """The destination resolves to an address the control plane must not send requests to."""


def is_public(address: Address) -> bool:
    """True for a globally routable unicast address: not loopback, private, link-local,
    shared (CGNAT), reserved, unspecified or multicast. IPv4-mapped IPv6 is judged as IPv4."""
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_global and not address.is_multicast


async def resolve(host: str, port: int) -> list[str]:
    """Every address `host` resolves to, in resolver order."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def literal_problem(url: str) -> str | None:
    """Why `url` is refused without a DNS lookup (`localhost` or a non-public IP literal), or
    None. Used to reject such endpoints when they are registered; names are checked on delivery.
    """
    host = (urlparse(url).hostname or "").rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return f"{host} is a local address"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    return None if is_public(address) else f"{host} is not a public address"


class _GuardedBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, inner: httpcore.AsyncNetworkBackend, resolver: Resolver) -> None:
        self._inner = inner
        self._resolve = resolver

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        try:
            addresses = await self._resolve(host, port)
        except OSError as e:
            raise httpcore.ConnectError(f"could not resolve {host}: {e}") from e
        if not addresses:
            raise httpcore.ConnectError(f"{host} has no addresses")
        for raw in addresses:
            if not is_public(ipaddress.ip_address(raw.split("%", 1)[0])):
                raise BlockedDestinationError(
                    f"{host} resolves to {raw}, which is not a public address"
                )
        return await self._inner.connect_tcp(
            addresses[0],
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,  # noqa: ARG002 - httpcore passes these by name
        timeout: float | None = None,  # noqa: ARG002
        socket_options: Iterable[Any] | None = None,  # noqa: ARG002
    ) -> httpcore.AsyncNetworkStream:
        raise BlockedDestinationError("unix sockets are not a webhook destination")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def guarded_transport(
    *,
    allow_private: bool = False,
    resolver: Resolver = resolve,
    inner: httpcore.AsyncNetworkBackend | None = None,
) -> httpx.AsyncHTTPTransport:
    """An httpx transport that refuses non-public destinations unless `allow_private`."""
    transport = httpx.AsyncHTTPTransport(trust_env=False)
    if not allow_private:
        # httpx does not expose the network backend, so swap in a pool that uses ours. The
        # tests cover this; an httpx upgrade that moves `_pool` fails them rather than
        # silently dropping the guard.
        transport._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            network_backend=_GuardedBackend(inner or httpcore.AnyIOBackend(), resolver),
        )
    return transport
