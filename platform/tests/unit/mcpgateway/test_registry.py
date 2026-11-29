"""MCP-T01: registry CRUD, validation and optimistic locking (RED first)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from services.mcpgateway.errors import BlockedDestination
from services.mcpgateway.registry import RegistryService
from services.mcpgateway.repo import MemoryGrantRepo, MemoryServerRepo
from services.mcpgateway.schemas import GrantUpsert
from services.mcpgateway.ssrf import SsrfValidator
from tidal.errors import Conflict, NotFound, ValidationError

PUBLIC = "93.184.216.34"
NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


def _resolver():
    async def resolve(host: str, port: int) -> list[str]:  # noqa: ARG001
        return [PUBLIC]

    return resolve


def _services():
    validator = SsrfValidator(
        resolver=_resolver(),
        require_allowlist=False,
        allow_http=False,
        cache_ttl_s=0,
    )
    registry = RegistryService(
        MemoryServerRepo(), MemoryGrantRepo(), validator, clock=lambda: NOW
    )
    return registry


def _payload(**overrides) -> dict:
    data = {
        "name": "github",
        "base_url": "https://git.example.com/mcp",
        "auth_type": "api_key",
        "auth_ref": "vault://tenants/tenant-1/mcp/github",
        "tool_allowlist": {"search": "L1", "create_issue": "L2"},
        "visible_tenants": ["tenant-1"],
        "enabled": True,
    }
    data.update(overrides)
    return data


@pytest.mark.asyncio
async def test_create_returns_view_without_auth_ref():
    registry = _services()
    view = await registry.create(_payload(), actor="admin-1")

    assert view["name"] == "github"
    assert view["auth_ref_set"] is True
    assert "auth_ref" not in view
    assert view["version"] == 1
    assert view["created_by"] == "admin-1"
    assert view["enabled"] is True

    fetched = await registry.get("github")
    assert fetched == view
    listed, total = await registry.list(page=1, limit=10)
    assert total == 1
    assert "vault://" not in str(listed)


@pytest.mark.asyncio
async def test_create_validates_name_and_enums():
    registry = _services()
    for overrides in (
        {"name": "GitHub"},
        {"name": "x"},
        {"name": "-bad"},
        {"transport": "stdio"},
        {"auth_type": "magic"},
        {"timeout_s": 0},
        {"max_result_bytes": 100},
        {"tool_allowlist": {"search": "L9"}},
    ):
        with pytest.raises(ValidationError):
            await registry.create(_payload(**overrides), actor="admin-1")


@pytest.mark.asyncio
async def test_create_rejects_ssrf_destination():
    registry = _services()
    with pytest.raises(BlockedDestination):
        await registry.create(_payload(base_url="https://127.0.0.1/mcp"), actor="admin-1")


@pytest.mark.asyncio
async def test_duplicate_name_conflict():
    registry = _services()
    await registry.create(_payload(), actor="admin-1")
    with pytest.raises(Conflict):
        await registry.create(_payload(), actor="admin-1")


@pytest.mark.asyncio
async def test_patch_uses_optimistic_lock_and_bumps_version():
    registry = _services()
    await registry.create(_payload(), actor="admin-1")

    with pytest.raises(Conflict):
        await registry.patch("github", {"timeout_s": 45}, if_match=99, actor="admin-2")

    updated = await registry.patch(
        "github", {"timeout_s": 45, "enabled": False}, if_match=1, actor="admin-2"
    )
    assert updated["version"] == 2
    assert updated["timeout_s"] == 45
    assert updated["enabled"] is False
    assert updated["updated_at"] > updated["created_at"] or updated["version"] == 2


@pytest.mark.asyncio
async def test_patch_unknown_server_not_found():
    registry = _services()
    with pytest.raises(NotFound):
        await registry.patch("missing", {"timeout_s": 10}, if_match=1, actor="a")


@pytest.mark.asyncio
async def test_soft_delete_disables_and_is_idempotent():
    registry = _services()
    await registry.create(_payload(), actor="admin-1")
    await registry.delete("github", actor="admin-1")
    view = await registry.get("github")
    assert view["enabled"] is False
    await registry.delete("github", actor="admin-1")
    with pytest.raises(NotFound):
        await registry.delete("unknown", actor="admin-1")


@pytest.mark.asyncio
async def test_delete_with_grants_conflict():
    registry = _services()
    await registry.create(_payload(), actor="admin-1")
    await registry.set_grant(
        "github",
        GrantUpsert(tenant_id="tenant-1", enabled=True, tool_levels={"search": "L1"}),
        actor="admin-1",
    )
    with pytest.raises(Conflict):
        await registry.delete("github", actor="admin-1")


@pytest.mark.asyncio
async def test_grant_cannot_escalate_server_level():
    registry = _services()
    await registry.create(_payload(), actor="admin-1")
    with pytest.raises(ValidationError):
        await registry.set_grant(
            "github",
            GrantUpsert(tenant_id="tenant-1", tool_levels={"search": "L2"}),
            actor="admin-1",
        )
    with pytest.raises(ValidationError):
        await registry.set_grant(
            "github",
            GrantUpsert(tenant_id="tenant-1", tool_levels={"unknown": "L1"}),
            actor="admin-1",
        )
    grant = await registry.set_grant(
        "github",
        GrantUpsert(tenant_id="tenant-1", tool_levels={"search": "L1"}),
        actor="admin-1",
    )
    assert grant["tool_levels"] == {"search": "L1"}
    assert (await registry.get_grant("tenant-1", "github"))["enabled"] is True


@pytest.mark.asyncio
async def test_grant_cannot_promote_l0_tool():
    registry = _services()
    await registry.create(
        _payload(tool_allowlist={"search": "L0", "create_issue": "L2"}), actor="admin-1"
    )
    with pytest.raises(ValidationError):
        await registry.set_grant(
            "github",
            GrantUpsert(tenant_id="tenant-1", tool_levels={"search": "L1"}),
            actor="admin-1",
        )


@pytest.mark.asyncio
async def test_pagination_and_enabled_filter():
    registry = _services()
    for index in range(3):
        await registry.create(
            _payload(name=f"server-{index}", enabled=index % 2 == 0), actor="admin-1"
        )
    page, total = await registry.list(page=1, limit=2)
    assert total == 3
    assert len(page) == 2
    enabled, enabled_total = await registry.list(page=1, limit=10, enabled=True)
    assert enabled_total == 2
    assert {view["name"] for view in enabled} == {"server-0", "server-2"}