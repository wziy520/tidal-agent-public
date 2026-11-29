"""MCP-T02: SSRF validation of registry URLs and call-time rechecks (RED first)."""

from __future__ import annotations

import pytest

from services.mcpgateway.errors import BlockedDestination
from services.mcpgateway.ssrf import SsrfValidator

PUBLIC = "93.184.216.34"
INTERNAL_GIT = "10.20.30.40"


def _resolver(mapping: dict[str, list[str]]):
    async def resolve(host: str, port: int) -> list[str]:  # noqa: ARG001
        return mapping.get(host, [])

    return resolve


def _validator(**overrides) -> SsrfValidator:
    data = {
        "host_allowlist": (),
        "internal_cidrs": (),
        "require_allowlist": False,
        "allow_http": False,
        "allowed_ports": (443, 80),
        "resolver": _resolver(
            {
                "public.example.com": [PUBLIC],
                "git.corp.example": [INTERNAL_GIT],
                "metadata.example.com": ["169.254.169.254"],
                "custom-port.example.com": [PUBLIC],
            }
        ),
        "cache_ttl_s": 0,
    }
    data.update(overrides)
    return SsrfValidator(**data)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1/mcp",
        "https://10.1.2.3/mcp",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/mcp",
        "https://[fd00::1]/mcp",
        "https://[fe80::1]/mcp",
    ],
)
async def test_private_loopback_linklocal_and_metadata_rejected(url):
    with pytest.raises(BlockedDestination):
        await _validator().validate(url)


@pytest.mark.asyncio
async def test_private_ip_rejected_when_resolved():
    with pytest.raises(BlockedDestination):
        await _validator().validate("https://metadata.example.com/mcp")


@pytest.mark.asyncio
async def test_http_rejected_unless_allowed():
    with pytest.raises(BlockedDestination):
        await _validator().validate("http://public.example.com/mcp")
    await _validator(allow_http=True).validate("http://public.example.com/mcp")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://user:pass@public.example.com/mcp",
        "https://public.example.com/mcp#frag",
        "ftp://public.example.com/mcp",
        "https:///mcp",
    ],
)
async def test_malformed_urls_rejected(url):
    with pytest.raises(BlockedDestination):
        await _validator().validate(url)


@pytest.mark.asyncio
async def test_internal_host_suffixes_rejected_unless_allowlisted():
    resolver = _resolver({"git.internal": [INTERNAL_GIT], "git.local": [PUBLIC]})
    validator = _validator(resolver=resolver, internal_cidrs=("10.0.0.0/8",))
    with pytest.raises(BlockedDestination):
        await validator.validate("https://git.internal/mcp")
    with pytest.raises(BlockedDestination):
        await validator.validate("https://localhost/mcp")
    allowed = _validator(
        resolver=resolver,
        internal_cidrs=("10.0.0.0/8",),
        host_allowlist=("git.internal", "localhost"),
    )
    await allowed.validate("https://git.internal/mcp")


@pytest.mark.asyncio
async def test_allowlisted_internal_git_is_permitted():
    validator = _validator(
        internal_cidrs=("10.0.0.0/8",), host_allowlist=("git.corp.example",)
    )
    addresses = await validator.validate("https://git.corp.example/mcp")
    assert addresses == (INTERNAL_GIT,)


@pytest.mark.asyncio
async def test_host_allowlist_uses_dot_boundary_suffix():
    resolver = _resolver(
        {
            "git.svc.cluster.local": [INTERNAL_GIT],
            "evilgit.svc.cluster.local": [INTERNAL_GIT],
            "notsvc.cluster.local": [INTERNAL_GIT],
        }
    )
    validator = _validator(
        resolver=resolver,
        internal_cidrs=("10.0.0.0/8",),
        host_allowlist=(".svc.cluster.local",),
    )
    await validator.validate("https://git.svc.cluster.local/mcp")
    with pytest.raises(BlockedDestination):
        await validator.validate("https://notsvc.cluster.local/mcp")


@pytest.mark.asyncio
async def test_require_allowlist_blocks_unknown_public_host():
    validator = _validator(require_allowlist=True)
    with pytest.raises(BlockedDestination):
        await validator.validate("https://public.example.com/mcp")
    allowed = _validator(require_allowlist=True, host_allowlist=("public.example.com",))
    await allowed.validate("https://public.example.com/mcp")


@pytest.mark.asyncio
async def test_port_must_be_in_allowlist():
    with pytest.raises(BlockedDestination):
        await _validator().validate("https://custom-port.example.com:8443/mcp")
    await _validator(allowed_ports=(443, 8443)).validate(
        "https://custom-port.example.com:8443/mcp"
    )


@pytest.mark.asyncio
async def test_unresolvable_host_rejected():
    with pytest.raises(BlockedDestination):
        await _validator().validate("https://missing.example.com/mcp")


@pytest.mark.asyncio
async def test_dns_is_rechecked_on_each_call():
    responses = [[PUBLIC], ["10.9.8.7"]]

    async def resolver(host: str, port: int) -> list[str]:  # noqa: ARG001
        return responses.pop(0)

    validator = _validator(resolver=resolver, cache_ttl_s=0)
    await validator.validate("https://rebind.example.com/mcp")
    with pytest.raises(BlockedDestination):
        await validator.validate("https://rebind.example.com/mcp")


@pytest.mark.asyncio
async def test_ipv6_ula_allowed_only_with_internal_cidr():
    resolver = _resolver({"ula.example.com": ["fd12::1"]})
    with pytest.raises(BlockedDestination):
        await _validator(resolver=resolver).validate("https://ula.example.com/mcp")
    await _validator(resolver=resolver, internal_cidrs=("fd00::/8",)).validate(
        "https://ula.example.com/mcp"
    )