"""SSRF resolver and URL parser edges not exercised by the main matrix."""

from __future__ import annotations

import socket

import pytest

from services.mcpgateway.errors import BlockedDestination
from services.mcpgateway.ssrf import SsrfValidator, default_resolver

PUBLIC = "93.184.216.34"


@pytest.mark.asyncio
async def test_default_resolver_deduplicates_addresses(monkeypatch):
    def fake_getaddrinfo(*_args, **_kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.35", 0)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    assert await default_resolver("example.com", 443) == [PUBLIC, "93.184.216.35"]


@pytest.mark.asyncio
async def test_malformed_ipv6_url_is_blocked_without_resolution():
    async def resolver(_host: str, _port: int) -> list[str]:  # pragma: no cover
        raise AssertionError("resolver must not run for an unparseable URL")

    validator = SsrfValidator(resolver=resolver)
    with pytest.raises(BlockedDestination) as exc:
        await validator.validate("https://[::1")
    assert "invalid URL" in str(exc.value)


@pytest.mark.asyncio
async def test_unresolvable_host_blocks_before_caching():
    async def resolver(_host: str, _port: int) -> list[str]:
        return []

    validator = SsrfValidator(resolver=resolver, cache_ttl_s=60)
    with pytest.raises(BlockedDestination):
        await validator.validate("https://missing.example.com/mcp")
    assert validator._cache == {}