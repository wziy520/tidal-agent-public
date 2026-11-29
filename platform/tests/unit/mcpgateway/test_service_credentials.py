"""MCP-T07 integration: credentials injected server-side, never forwarded (RED)."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from services.mcpgateway.credentials import StaticCredentialBroker, UpstreamCredential
from services.mcpgateway.errors import CREDENTIAL_UNAVAILABLE, JsonRpcError
from services.mcpgateway.schemas import GrantUpsert

from .conftest import NOW, build_harness, principal


@pytest.mark.asyncio
async def test_outbound_request_uses_server_side_credential_only():
    harness = await build_harness()
    await harness.service.handle(
        principal(),
        "github",
        await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
    )
    call = harness.calls[0]
    headers = {key.lower(): value for key, value in call["headers"].items()}
    assert headers["x-api-key"] == "tenant-1-secret"
    assert headers["mcp-method"] == "tools/call"
    assert headers["mcp-name"] == "search"
    assert "authorization" not in headers
    assert "cookie" not in headers
    assert "agent-token" not in json.dumps(headers)


@pytest.mark.asyncio
async def test_broker_is_called_with_the_calling_tenant():
    class CountingBroker:
        def __init__(self) -> None:
            self.tenants: list[str] = []

        async def fetch(self, tenant_id, server_name, auth_type, auth_ref):  # noqa: ARG002
            self.tenants.append(tenant_id)
            return UpstreamCredential(
                {"X-API-Key": f"key-{tenant_id}"},
                NOW + timedelta(seconds=600),
                f"lease-{tenant_id}",
            )

    broker = CountingBroker()
    harness = await build_harness(broker=broker)
    await harness.registry.set_grant(
        "github", GrantUpsert(tenant_id="tenant-b", tool_levels={}), actor="admin-1"
    )

    await harness.service.handle(
        principal("tenant-1"),
        "github",
        await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "a"}}),
    )
    await harness.service.handle(
        principal("tenant-b"),
        "github",
        await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "b"}}),
    )

    assert broker.tenants == ["tenant-1", "tenant-b"]
    keys = [
        {k.lower(): v for k, v in call["headers"].items()}["x-api-key"]
        for call in harness.calls
    ]
    assert keys == ["key-tenant-1", "key-tenant-b"]


@pytest.mark.asyncio
async def test_broker_unavailable_rejects_without_upstream_call():
    harness = await build_harness(broker=StaticCredentialBroker({}, down=True))
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
        )
    assert exc.value.code == CREDENTIAL_UNAVAILABLE
    assert harness.calls == []
    entries, _ = await harness.audit_repo.query("tenant-1", 1, 10)
    assert entries[0].payload["decision"] == "denied"
    assert entries[0].payload["deny_reason"] == "credential_unavailable"


@pytest.mark.asyncio
async def test_audit_entries_never_contain_secret_values():
    harness = await build_harness()
    await harness.service.handle(
        principal(),
        "github",
        await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
    )
    entries, _ = await harness.audit_repo.query("tenant-1", 1, 10)
    serialized = json.dumps([entry.model_dump(mode="json") for entry in entries])
    assert "tenant-1-secret" not in serialized
    assert "X-API-Key" not in serialized
    assert "output of search" not in serialized