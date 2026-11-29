"""End-to-end self-service: PAT -> credential -> connector -> task -> MCP."""

from __future__ import annotations

import base64
from contextlib import asynccontextmanager

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from services.apiserver.settings import APISettings
from tests.e2e.conftest import auth_headers, login
from tests.unit.apiserver.conftest import FixedClock

VAULT_KEY = base64.b64encode(b"\x55" * 32).decode()
SECRET = "selfservice-e2e-secret-0123456789"


class Discovery:
    async def list_tools(self, *, connector_id, server_name, principal):
        del connector_id, principal
        return [
            {
                "name": "list_repos",
                "description": f"List repositories on {server_name}.",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "get_file",
                "description": "Read a file.",
                "inputSchema": {"type": "object", "properties": {}},
            },
        ]


def settings() -> APISettings:
    return APISettings(
        dev_auth=True,
        dev_auth_secret=SECRET,
        # No org directory in this fixture; production defaults to enforce.
        policy_mode="shadow",
        seed_templates=False,
        submit_rate_per_min=1000,
        max_queue_depth_per_tenant=1000,
        vault_master_key_ref=VAULT_KEY,
        credential_allowed_hosts=["mcp.example.com"],
        vault_platform_admins=["admin"],
    )


@asynccontextmanager
async def stack():
    clock = FixedClock()
    bundle = memory_bundle(clock=clock.now)
    app = create_app(
        settings(), bundle, mcp_tool_discovery=Discovery()
    )
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as api:
        yield api, bundle


async def _rpc(api, headers, method, params=None, request_id=1):
    body = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        body["params"] = params
    return await api.post("/mcp/tidal", json=body, headers=headers)


async def test_full_pat_and_mcp_selfservice_flow():
    async with stack() as (api, bundle):
        jwt, tenant = await login(api, "emp1")
        jwt_headers = auth_headers(jwt)

        pat_response = await api.post(
            "/api/v1/auth/pats",
            json={
                "name": "e2e",
                "scopes": [
                    "tasks:read",
                    "tasks:write",
                    "credentials:write",
                    "mcp:configure",
                ],
                "expires_in_days": 7,
            },
            headers=jwt_headers,
        )
        assert pat_response.status_code == 201, pat_response.text
        token = pat_response.json()["data"]["token"]
        pat_headers = auth_headers(token)

        credential = await api.post(
            "/api/v1/credentials",
            json={
                "purpose": "mcp",
                "host": "mcp.example.com",
                "scope": {"server_name": "gitlab"},
                "secret": "e2e-secret",
                "ttl_s": 3600,
            },
            headers=pat_headers,
        )
        assert credential.status_code == 201, credential.text
        credential_id = credential.json()["data"]["id"]

        connector = await api.post(
            "/api/v1/mcp/my-connectors",
            json={
                "connector_id": "A01",
                "credential_id": credential_id,
                "allowed_tools": ["list_repos"],
                "defaults": {"ref": "main"},
            },
            headers=pat_headers,
        )
        assert connector.status_code == 201, connector.text
        config_id = connector.json()["data"]["id"]

        tools = await api.get(
            f"/api/v1/mcp/my-connectors/{config_id}/tools", headers=pat_headers
        )
        assert tools.status_code == 200, tools.text
        by_name = {tool["name"]: tool for tool in tools.json()["data"]["tools"]}
        assert by_name["list_repos"]["allowed"] is True
        assert by_name["get_file"]["allowed"] is False
        assert len(by_name["list_repos"]["tool_uid"]) == 64

        submitted = await api.post(
            "/api/v1/tasks",
            json={
                "task_type": "code_dev",
                "title": "self-service e2e",
                "params": {
                    "repo_url": "https://github.com/example/repo",
                    "instruction": "fix",
                    "mcp_tools": [
                        {
                            "connector_id": "A01",
                            "tool": "list_repos",
                            "args": {},
                        }
                    ],
                },
            },
            headers=pat_headers,
        )
        assert submitted.status_code == 201, submitted.text
        task_id = submitted.json()["data"]["id"]

        fetched = await api.get(f"/api/v1/tasks/{task_id}", headers=pat_headers)
        assert fetched.status_code == 200
        assert fetched.json()["data"]["owner_uid"] == "emp1"

        catalog = await _rpc(
            api,
            pat_headers,
            "tools/call",
            {"name": "tidal_list_connectors", "arguments": {}},
        )
        assert catalog.json()["result"]["isError"] is False
        assert catalog.json()["result"]["structuredContent"]["total"] == 41

        mine = await _rpc(
            api,
            pat_headers,
            "tools/call",
            {"name": "tidal_list_my_connectors", "arguments": {}},
        )
        mine_rows = mine.json()["result"]["structuredContent"]["connectors"]
        assert [row["id"] for row in mine_rows] == [config_id]

        revoked = await api.delete(
            f"/api/v1/auth/pats/{pat_response.json()['data']['pat']['id']}",
            headers=jwt_headers,
        )
        assert revoked.status_code == 200
        rejected = await api.get(f"/api/v1/tasks/{task_id}", headers=pat_headers)
        assert rejected.status_code == 401
        rejected_mcp = await _rpc(
            api, pat_headers, "tools/call", {"name": "tidal_list_tasks", "arguments": {}}
        )
        assert rejected_mcp.status_code == 401

        entries, _ = await bundle.audits.query(None, 1, 100)
        actions = {entry.action for entry in entries}
        assert {
            "pat.created",
            "pat.used",
            "credential.register",
            "mcp.connector_configured",
            "mcp.tools_selected",
            "pat.revoked",
        } <= actions
        assert tenant  # login created the caller's tenant