"""Additional SSRF validation branches."""

from __future__ import annotations

import pytest

from services.mcpgateway.errors import BlockedDestination
from services.mcpgateway.ssrf import SsrfValidator

PUBLIC = "93.184.216.34"


def _validator(**overrides):
    async def resolve(host: str, port: int) -> list[str]:  # noqa: ARG001
        return [PUBLIC]

    data = {
        "host_allowlist": (),
        "internal_cidrs": (),
        "require_allowlist": False,
        "allow_http": True,
        "allowed_ports": (443, 80),
        "resolver": resolve,
        "cache_ttl_s": 0,
    }
    data.update(overrides)
    return SsrfValidator(**data)


@pytest.mark.asyncio
async def test_literal_public_ip_is_allowed_without_resolution():
    addresses = await _validator().validate("https://93.184.216.34/mcp")
    assert addresses == (PUBLIC,)


@pytest.mark.asyncio
async def test_malformed_port_is_rejected():
    with pytest.raises(BlockedDestination):
        await _validator().validate("https://example.com:notaport/mcp")


@pytest.mark.asyncio
async def test_unparseable_resolved_address_is_rejected():
    async def resolver(host: str, port: int) -> list[str]:  # noqa: ARG001
        return ["not-an-ip"]

    with pytest.raises(BlockedDestination):
        await _validator(resolver=resolver).validate("https://example.com/mcp")


@pytest.mark.asyncio
async def test_default_http_port_is_allowed_when_http_enabled():
    await _validator(allow_http=True).validate("http://example.com/mcp")


@pytest.mark.asyncio
async def test_positive_dns_cache_avoids_second_resolution():
    calls: list[str] = []

    async def resolver(host: str, port: int) -> list[str]:  # noqa: ARG001
        calls.append(host)
        return [PUBLIC]

    clock = [1000.0]
    validator = SsrfValidator(
        allow_http=False,
        resolver=resolver,
        cache_ttl_s=60,
        clock=lambda: clock[0],
    )
    await validator.validate("https://cached.example.com/mcp")
    clock[0] += 10
    await validator.validate("https://cached.example.com/mcp")
    assert calls == ["cached.example.com"]


@pytest.mark.asyncio
async def test_exact_host_allowlist_match():
    validator = _validator(require_allowlist=True, host_allowlist=("example.com",))
    await validator.validate("https://example.com/mcp")
    with pytest.raises(BlockedDestination):
        await validator.validate("https://sub.example.com/mcp")