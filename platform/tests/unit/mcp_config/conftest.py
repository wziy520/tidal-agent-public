"""Fixtures for user MCP connector self-service tests."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import FixedClock, headers_for, make_settings
from tests.unit.pats.conftest import VAULT_KEY

FAKE_TOOLS: dict[str, list[dict]] = {
    "A01": [
        {
            "name": "list_repos",
            "description": "List visible repositories.",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "get_file",
            "description": "Read a file from a repository.",
            "inputSchema": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
            },
        },
    ],
    "B13": [
        {
            "name": "list_objects",
            "description": "List objects under the task prefix.",
            "inputSchema": {"type": "object", "properties": {}},
        }
    ],
}


class FakeDiscovery:
    def __init__(self, tools: dict[str, list[dict]] | None = None) -> None:
        self.tools = tools or FAKE_TOOLS
        self.calls: list[tuple[str, str, str]] = []

    async def list_tools(self, *, connector_id, server_name, principal):
        self.calls.append((connector_id, server_name, principal.uid))
        return [dict(tool) for tool in self.tools.get(connector_id, [])]


@pytest.fixture
def discovery() -> FakeDiscovery:
    return FakeDiscovery()


@pytest.fixture
def settings():
    return make_settings(
        vault_master_key_ref=VAULT_KEY,
        credential_allowed_hosts=["mcp.example.com", ".example.com"],
        credential_require_allowlist=True,
        vault_platform_admins=["root"],
    )


@pytest.fixture
def bundle(clock: FixedClock):
    return memory_bundle(clock=clock.now)


@pytest.fixture
def app(settings, bundle, discovery):
    return create_app(settings, bundle, mcp_tool_discovery=discovery)


@pytest.fixture
async def client(app):
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as http_client:
        yield http_client


@pytest.fixture
def auth(clock: FixedClock, settings):
    def _auth(
        uid: str,
        tenant_id: str,
        role: str = "employee",
        scopes: tuple[str, ...] | None = None,
    ) -> dict[str, str]:
        return headers_for(settings, clock, uid, tenant_id, role, scopes)

    return _auth


async def seed_user(bundle, uid: str = "emp1", tenant_id: str = "t1"):
    from tests.unit.apiserver.conftest import seed_tenant

    return await seed_tenant(bundle, tenant_id, uid)


async def register_credential(
    client, headers, *, purpose: str = "mcp", host: str = "mcp.example.com"
):
    scope = (
        {"repo": "org/repo"}
        if purpose in {"git_push", "git_clone"}
        else {"server_name": "gitlab"}
    )
    response = await client.post(
        "/api/v1/credentials",
        json={
            "purpose": purpose,
            "host": host,
            "scope": scope,
            "secret": "mcp-secret-value",
            "ttl_s": 3600,
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


async def create_config(
    client,
    headers,
    *,
    connector_id: str = "A01",
    allowed_tools: list[str] | None = None,
    credential_id: str | None = None,
    defaults: dict | None = None,
):
    return await client.post(
        "/api/v1/mcp/my-connectors",
        json={
            "connector_id": connector_id,
            "credential_id": credential_id,
            "allowed_tools": allowed_tools or ["list_repos"],
            "defaults": defaults or {"ref": "main"},
        },
        headers=headers,
    )


def task_payload(mcp_tools: list[dict] | None = None) -> dict:
    params: dict = {
        "repo_url": "https://github.com/example/repo",
        "instruction": "fix the flaky test",
    }
    if mcp_tools is not None:
        params["mcp_tools"] = mcp_tools
    return {
        "task_type": "code_dev",
        "title": "mcp task",
        "params": params,
    }