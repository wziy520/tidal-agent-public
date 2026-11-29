"""FQDN/SNI parsing, DNS double-resolution and IP classification helpers."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

__all__ = [
    "DnsResolver",
    "ParsedDestination",
    "SystemResolver",
    "is_doh_dot",
    "is_ip_literal",
    "is_metadata_ip",
    "is_private_or_link_local",
    "normalize_host",
    "parse_destination",
    "pattern_matches",
    "resolve_twice",
]

DOH_HOSTS = frozenset(
    {
        "dns.google",
        "dns.google.com",
        "cloudflare-dns.com",
        "mozilla.cloudflare-dns.com",
        "dns.quad9.net",
        "doh.opendns.com",
        "dns.nextdns.io",
    }
)
DOH_PATH = "/dns-query"
DOT_PORT = 853
METADATA_CIDRS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fd00:ec2::254/128"),
)


class DestinationError(ValueError):
    """The URL cannot be parsed into an egress destination."""


@dataclass(frozen=True)
class ParsedDestination:
    scheme: str
    host: str
    port: int
    path: str
    query: str = ""

    @property
    def is_tls(self) -> bool:
        return self.scheme == "https"

    @property
    def request_target(self) -> str:
        """Path plus query string, as sent on the upstream request line."""

        return f"{self.path}?{self.query}" if self.query else self.path


def normalize_host(host: str) -> str:
    value = host.strip().lower().rstrip(".")
    if not value or any(char in value for char in ("/", "\\", " ", "\t", "\x00")):
        raise DestinationError(f"invalid host: {host!r}")
    return value


def parse_destination(url: str) -> ParsedDestination:
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise DestinationError(f"invalid url: {exc}") from exc
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise DestinationError(f"unsupported scheme: {scheme or 'none'}")
    if parts.username is not None or parts.password is not None:
        raise DestinationError("userinfo is not allowed")
    host = normalize_host(parts.hostname or "")
    default_port = 443 if scheme == "https" else 80
    try:
        port = parts.port or default_port
    except ValueError as exc:
        raise DestinationError(f"invalid port: {exc}") from exc
    return ParsedDestination(
        scheme=scheme,
        host=host,
        port=port,
        path=parts.path or "/",
        query=parts.query,
    )


def is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _as_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def is_metadata_ip(value: str) -> bool:
    address = _as_ip(value)
    if address is None:
        return False
    return any(address in network for network in METADATA_CIDRS)


def is_private_or_link_local(value: str) -> bool:
    address = _as_ip(value)
    if address is None:
        return False
    return bool(
        address.is_private
        or address.is_link_local
        or address.is_loopback
        or address.is_reserved
        or address.is_multicast
    )


def pattern_matches(host: str, pattern: str) -> bool:
    """Match exact hosts and ``.suffix`` / ``*.suffix`` patterns."""

    candidate = pattern.strip().lower().rstrip(".")
    if not candidate:
        return False
    if candidate.startswith("*."):
        candidate = candidate[1:]
    if candidate.startswith("."):
        return host == candidate[1:] or host.endswith(candidate)
    return host == candidate


def is_doh_dot(host: str, port: int, path: str) -> bool:
    return (
        port == DOT_PORT
        or host in DOH_HOSTS
        or path.rstrip("/") == DOH_PATH
    )


class DnsResolver(Protocol):
    async def resolve(self, host: str) -> tuple[str, ...]: ...


class SystemResolver:
    """System resolver; tests inject deterministic resolvers instead."""

    async def resolve(self, host: str) -> tuple[str, ...]:
        def _lookup() -> tuple[str, ...]:
            try:
                infos = socket.getaddrinfo(host, None)
            except OSError:
                return ()
            return tuple(sorted({info[4][0] for info in infos}))

        return await asyncio.to_thread(_lookup)


async def resolve_twice(
    resolver: DnsResolver, host: str, *, attempts: int = 2
) -> tuple[tuple[str, ...], str | None]:
    """Resolve ``attempts`` times and require identical, non-empty answers.

    This narrows the FQDN-policy TOCTOU window: a rebinding answer between the
    two lookups is rejected instead of being sent to the upstream.
    """

    if attempts < 2:
        raise ValueError("at least two DNS resolutions are required")
    answers: list[tuple[str, ...]] = []
    for _ in range(attempts):
        try:
            answer = tuple(sorted({str(item) for item in await resolver.resolve(host)}))
        except Exception:  # noqa: BLE001 - resolution failure means deny
            answer = ()
        if not answer:
            return (), "dns_resolution_failed"
        answers.append(answer)
    if len(set(answers)) != 1:
        return answers[-1], "toctou_mismatch"
    return answers[0], None