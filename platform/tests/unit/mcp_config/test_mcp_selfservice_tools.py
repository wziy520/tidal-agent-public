"""Platform MCP server self-service tools: confirmation, ownering, PAT auth."""

from __future__ import annotations

from tests.unit.mcp_config.conftest import seed_user
from tests.unit.pats.conftest import bearer


async def rpc(client, headers, method, params=None, request_id=1):
    body = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        body["params"] = params
    return await client.post("/mcp/tidal", json=body, headers=headers)


def structured(response):
    return response.json()["result"]["structuredContent"]


async def call_tool(client, headers, name, arguments):
    return await rpc(
        client,
        headers,
        "tools/call",
        {"name": name, "arguments": arguments},
    )


async def test_list_connectors_tool(client, auth, bundle):
    await seed_user(bundle)
    response = await call_tool(
        client, auth("emp1", "t1"), "tidal_list_connectors", {"priority": "P0"}
    )
    data = structured(response)
    assert response.json()["result"]["isError"] is False
    assert data["total"] > 0
    assert all(item["priority"] == "P0" for item in data["connectors"])


async def test_configure_and_list_my_connectors_tool(client, auth, bundle):
    await seed_user(bundle)
    headers = auth("emp1", "t1")
    configured = await call_tool(
        client,
        headers,
        "tidal_configure_connector",
        {
            "connector_id": "A01",
            "allowed_tools": ["list_repos"],
            "defaults": {"ref": "main"},
        },
    )
    config = structured(configured)
    assert configured.json()["result"]["isError"] is False
    assert config["connector_id"] == "A01"
    listed = await call_tool(
        client, headers, "tidal_list_my_connectors", {}
    )
    rows = structured(listed)["connectors"]
    assert [row["id"] for row in rows] == [config["id"]]

    updated = await call_tool(
        client,
        headers,
        "tidal_configure_connector",
        {
            "connector_id": "A01",
            "allowed_tools": ["list_repos", "get_file"],
        },
    )
    assert structured(updated)["allowed_tools"] == ["list_repos", "get_file"]


async def test_manage_credential_requires_confirmation(client, auth, bundle):
    await seed_user(bundle)
    headers = auth("emp1", "t1")
    unconfirmed = await call_tool(
        client,
        headers,
        "tidal_manage_credential",
        {
            "action": "register",
            "host": "mcp.example.com",
            "scope": {"server_name": "gitlab"},
            "secret": "s3cret",
        },
    )
    result = unconfirmed.json()["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "CONFIRMATION_REQUIRED"
    assert result["structuredContent"]["elicitation"]["method"] == "elicitation/create"

    confirmed = await call_tool(
        client,
        headers,
        "tidal_manage_credential",
        {
            "action": "register",
            "host": "mcp.example.com",
            "scope": {"server_name": "gitlab"},
            "secret": "s3cret",
            "confirm": True,
        },
    )
    credential = structured(confirmed)
    assert confirmed.json()["result"]["isError"] is False
    assert credential["purpose"] == "mcp"
    assert credential["owner_uid"] == "emp1"
    assert "s3cret" not in confirmed.text

    revoke_unconfirmed = await call_tool(
        client,
        headers,
        "tidal_manage_credential",
        {"action": "revoke", "credential_id": credential["id"]},
    )
    assert (
        revoke_unconfirmed.json()["result"]["structuredContent"]["code"]
        == "CONFIRMATION_REQUIRED"
    )
    revoked = await call_tool(
        client,
        headers,
        "tidal_manage_credential",
        {
            "action": "revoke",
            "credential_id": credential["id"],
            "confirm": True,
        },
    )
    assert structured(revoked) == {"id": credential["id"], "status": "revoked"}


async def test_create_pat_tool_confirmation_and_one_time_plaintext(
    client, auth, bundle
):
    await seed_user(bundle)
    headers = auth("emp1", "t1")
    unconfirmed = await call_tool(
        client, headers, "tidal_create_pat", {"name": "ide-agent"}
    )
    assert (
        unconfirmed.json()["result"]["structuredContent"]["code"]
        == "CONFIRMATION_REQUIRED"
    )
    created = await call_tool(
        client,
        headers,
        "tidal_create_pat",
        {
            "name": "ide-agent",
            "scopes": ["tasks:read", "mcp:configure"],
            "expires_in_days": 7,
            "confirm": True,
        },
    )
    data = structured(created)
    assert data["token"].startswith("pat_emp1_")
    assert data["pat"]["scopes"] == ["tasks:read", "mcp:configure"]

    listed = await call_tool(client, headers, "tidal_list_pats", {})
    tokens = structured(listed)["tokens"]
    assert len(tokens) == 1
    assert "token" not in tokens[0]
    assert "token_hash" not in tokens[0]
    assert data["token"] not in listed.text


async def test_pat_authenticated_mcp_scope_and_roundtrip(client, auth, bundle):
    await seed_user(bundle)
    jwt_headers = auth("emp1", "t1")
    created = await client.post(
        "/api/v1/auth/pats",
        json={
            "name": "ide",
            "scopes": ["tasks:read", "mcp:configure"],
            "expires_in_days": 7,
        },
        headers=jwt_headers,
    )
    token = created.json()["data"]["token"]
    pat_headers = bearer(token)

    listed = await call_tool(
        client, pat_headers, "tidal_list_connectors", {}
    )
    assert listed.json()["result"]["isError"] is False
    tasks = await call_tool(client, pat_headers, "tidal_list_tasks", {})
    assert tasks.json()["result"]["isError"] is False

    submit = await call_tool(
        client,
        pat_headers,
        "tidal_submit_task",
        {
            "task_type": "code_dev",
            "title": "pat task",
            "params": {
                "repo_url": "https://github.com/e/r",
                "instruction": "fix",
            },
            "idempotency_key": "pat-mcp-key-1",
        },
    )
    assert submit.json()["result"]["structuredContent"]["code"] == "FORBIDDEN"


async def test_pat_without_mcp_scope_cannot_list_connectors(client, auth, bundle):
    await seed_user(bundle)
    created = await client.post(
        "/api/v1/auth/pats",
        json={"name": "tasks-only", "scopes": ["tasks:read"]},
        headers=auth("emp1", "t1"),
    )
    token = created.json()["data"]["token"]
    response = await call_tool(client, bearer(token), "tidal_list_connectors", {})
    result = response.json()["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "FORBIDDEN"


async def test_auditor_cannot_use_write_selfservice_tools(client, auth, bundle):
    await seed_user(bundle)
    headers = auth("aud", "taud", role="auditor")
    response = await call_tool(
        client,
        headers,
        "tidal_configure_connector",
        {"connector_id": "A01", "allowed_tools": ["list_repos"]},
    )
    result = response.json()["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "FORBIDDEN"