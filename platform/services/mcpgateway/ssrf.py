"""SSRF validation shared by registry writes and every tool call (spec 2.8).

Resolution is injected so unit tests never touch DNS.  Validation fails
closed: any doubt (no addresses, unparseable IP, disallowed port) is a block.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

from services.mcpgateway.errors import BlockedDestination

Resolver = Callable[[str, int], Awaitable[list[str]]]
IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

DEFAULT_PORTS = (443, 80)


async def default_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = []
    for info in infos:
        address = info[4][0]
        if address not in addresses:
            addresses.append(address)
    return addresses


class SsrfValidator:
    def __init__(
        self,
        *,
        host_allowlist: tuple[str, ...] = (),
        internal_cidrs: tuple[str, ...] = (),
        require_allowlist: bool = False,
        allow_http: bool = False,
        allowed_ports: tuple[int, ...] = DEFAULT_PORTS,
        resolver: Resolver | None = None,
        cache_ttl_s: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._hosts = tuple(host_allowlist)
        self._networks = tuple(ipaddress.ip_network(cidr, strict=False) for cidr in internal_cidrs)
        self._require_allowlist = require_allowlist
        self._allow_http = allow_http
        self._ports = frozenset(allowed_ports)
        self._resolve = resolver or default_resolver
        self._cache_ttl = cache_ttl_s
        self._clock = clock
        self._cache: dict[str, tuple[float, tuple[str, ...]]] = {}

    async def validate(self, url: str) -> tuple[str, ...]:
        host, port = self._parse(url)
        if host in self._cache:
            expires_at, addresses = self._cache[host]
            if self._clock() < expires_at:
                return addresses
        if self._require_allowlist and not self._host_allowed(host):
            raise BlockedDestination(f"host {host!r} is not in the allowlist")
        if _blocked_hostname(host) and not self._host_allowed(host):
            raise BlockedDestination(f"host {host!r} is not permitted")
        if _is_literal_ip(host):
            self._check_ip(host)
            return (host,)
        addresses = tuple(await self._resolve(host, port))
        if not addresses:
            raise BlockedDestination(f"host {host!r} did not resolve")
        for raw in addresses:
            self._check_ip(raw)
        if self._cache_ttl > 0:
            self._cache[host] = (self._clock() + self._cache_ttl, addresses)
        return addresses

    def _parse(self, url: str) -> tuple[str, int]:
        try:
            parts = urlsplit(url)
        except ValueError as exc:
            raise BlockedDestination(f"invalid URL: {exc}") from exc
        if parts.scheme not in {"https", "http"}:
            raise BlockedDestination("only https URLs are allowed")
        if parts.scheme == "http" and not self._allow_http:
            raise BlockedDestination("http upstreams require TIDAL_MCP_ALLOW_HTTP=true")
        if parts.username is not None or parts.password is not None:
            raise BlockedDestination("URL must not contain userinfo")
        if parts.fragment:
            raise BlockedDestination("URL must not contain a fragment")
        host = parts.hostname
        if not host:
            raise BlockedDestination("URL must contain a host")
        try:
            port = parts.port
        except ValueError as exc:
            raise BlockedDestination(f"invalid port: {exc}") from exc
        if port is None:
            port = 443 if parts.scheme == "https" else 80
        if port not in self._ports:
            raise BlockedDestination(f"port {port} is not allowed")
        return host.lower(), port

    def _host_allowed(self, host: str) -> bool:
        for entry in self._hosts:
            if entry.startswith("."):
                if host.endswith(entry) and len(host) > len(entry):
                    return True
            elif host == entry:
                return True
        return False

    def _check_ip(self, raw: str) -> None:
        try:
            address = ipaddress.ip_address(raw)
        except ValueError as exc:
            raise BlockedDestination(f"unparseable address: {raw}") from exc
        if address.is_global:
            return
        for network in self._networks:
            if address in network:
                return
        raise BlockedDestination(f"address {address} is not publicly routable")


def _is_literal_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _blocked_hostname(host: str) -> bool:
    return (
        host == "localhost"
        or host.endswith(".local")
        or host.endswith(".internal")
        or host.endswith(".localhost")
    )