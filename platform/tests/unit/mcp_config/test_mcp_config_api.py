"""User MCP connector self-service: owner binding, allowlists, tool pinning."""

from __future__ import annotations

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from tests.unit.mcp_config.conftest import (
    create_config,
    register_credential,
    seed_user,
    task_payload,
)


async def test_catalog_lists_41_connectors_with_metadata(client, auth, bundle):
    await seed_user(bundle)
    response = await client.get("/api/v1/mcp/catalog", headers=auth("emp1", "t1"))
    assert response.status_code == 200
    body = response.json()
    data = body["data"]
    assert body["meta"]["total"] == 41
    assert len(data) == 41
    connector = next(item for item in data if item["id"] == "A01")
    assert connector["name"] == "统一 GitLab"
    assert connector["category"] == "code"
    assert connector["category_label"] == "代码"
    assert connector["auth_model"] == "U1"
    assert connector["identity_mode"] == "user"
    assert connector["data_level"] == "L3"
    assert connector["priority"] == "P0"
    assert "get_file" in [tool["name"] for tool in connector["tools"]]
    assert connector["tools"][0]["tool_uid"]
    assert connector["tools"][0]["pinned_status"] == "ACTIVE"
    assert connector["mapped_roles"] == connector["roles"]
    assert connector["sensitivity"] in {"internal", "confidential"}
    assert connector["registered"] is False

    filtered = await client.get(
        "/api/v1/mcp/catalog?category=代码", headers=auth("emp1", "t1")
    )
    assert filtered.json()["meta"]["total"] == 3  # A01, A02, A03
    by_key = await client.get(
        "/api/v1/mcp/catalog?category=code", headers=auth("emp1", "t1")
    )
    assert by_key.json()["meta"]["total"] == 13
    priority = await client.get(
        "/api/v1/mcp/catalog?priority=P0", headers=auth("emp1", "t1")
    )
    assert all(item["priority"] == "P0" for item in priority.json()["data"])


async def test_create_get_update_delete_lifecycle(client, auth, bundle):
    await seed_user(bundle)
    headers = auth("emp1", "t1")
    created = await create_config(client, headers)
    assert created.status_code == 201, created.text
    config = created.json()["data"]
    assert config["owner_uid"] == "emp1"
    assert config["connector_id"] == "A01"
    assert config["allowed_tools"] == ["list_repos"]
    assert config["defaults"] == {"ref": "main"}

    listing = await client.get("/api/v1/mcp/my-connectors", headers=headers)
    assert [row["id"] for row in listing.json()["data"]] == [config["id"]]

    fetched = await client.get(
        f"/api/v1/mcp/my-connectors/{config['id']}", headers=headers
    )
    assert fetched.status_code == 200

    updated = await client.put(
        f"/api/v1/mcp/my-connectors/{config['id']}",
        json={"allowed_tools": ["list_repos", "get_file"], "defaults": {"ref": "dev"}},
        headers=headers,
    )
    assert updated.status_code == 200
    assert updated.json()["data"]["allowed_tools"] == ["list_repos", "get_file"]
    assert updated.json()["data"]["updated_at"] is not None

    entries, _ = await bundle.audits.query(None, 1, 50)
    actions = [entry.action for entry in entries]
    assert "mcp.connector_configured" in actions
    assert "mcp.connector_updated" in actions

    deleted = await client.delete(
        f"/api/v1/mcp/my-connectors/{config['id']}", headers=headers
    )
    assert deleted.status_code == 200
    missing = await client.get(
        f"/api/v1/mcp/my-connectors/{config['id']}", headers=headers
    )
    assert missing.status_code == 404


async def test_cross_user_config_is_forbidden(client, auth, bundle):
    await seed_user(bundle, "emp1", "t1")
    await seed_user(bundle, "emp2", "t2")
    created = await create_config(client, auth("emp1", "t1"))
    config_id = created.json()["data"]["id"]
    other = auth("emp2", "t2")
    assert (
        await client.get(f"/api/v1/mcp/my-connectors/{config_id}", headers=other)
    ).status_code == 403
    assert (
        await client.put(
            f"/api/v1/mcp/my-connectors/{config_id}",
            json={"allowed_tools": ["list_repos"]},
            headers=other,
        )
    ).status_code == 403
    assert (
        await client.delete(
            f"/api/v1/mcp/my-connectors/{config_id}", headers=other
        )
    ).status_code == 403
    assert (
        await client.get("/api/v1/mcp/my-connectors", headers=other)
    ).json()["data"] == []


async def test_credential_binding_is_owner_scoped(client, auth, bundle):
    await seed_user(bundle, "emp1", "t1")
    await seed_user(bundle, "emp2", "t2")
    credential = await register_credential(client, auth("emp1", "t1"))

    bound = await create_config(
        client, auth("emp1", "t1"), credential_id=credential["id"]
    )
    assert bound.status_code == 201
    assert bound.json()["data"]["credential_id"] == credential["id"]

    stolen = await create_config(
        client,
        auth("emp2", "t2"),
        connector_id="B13",
        allowed_tools=["list_objects"],
        credential_id=credential["id"],
    )
    assert stolen.status_code == 403
    assert stolen.json()["error"]["code"] == "CREDENTIAL_FORBIDDEN"


async def test_credential_purpose_must_be_mcp(client, auth, bundle):
    await seed_user(bundle)
    headers = auth("emp1", "t1")
    git_credential = await register_credential(
        client, headers, purpose="git_clone"
    )
    response = await create_config(
        client, headers, credential_id=git_credential["id"]
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_invalid_connector_and_tools_rejected(client, auth, bundle):
    await seed_user(bundle)
    headers = auth("emp1", "t1")
    unknown_connector = await create_config(client, headers, connector_id="Z99")
    assert unknown_connector.status_code == 404

    unknown_tool = await create_config(
        client, headers, allowed_tools=["delete_everything"]
    )
    assert unknown_tool.status_code == 400

    no_tools = await client.post(
        "/api/v1/mcp/my-connectors",
        json={"connector_id": "A01", "allowed_tools": []},
        headers=headers,
    )
    assert no_tools.status_code == 400

    duplicate = await create_config(client, headers)
    assert duplicate.status_code == 201
    again = await create_config(client, headers)
    assert again.status_code == 409


async def test_tool_discovery_pins_hashes_and_marks_allowed(
    client, auth, bundle, discovery
):
    await seed_user(bundle)
    headers = auth("emp1", "t1")
    created = await create_config(client, headers, allowed_tools=["list_repos"])
    config_id = created.json()["data"]["id"]
    response = await client.get(
        f"/api/v1/mcp/my-connectors/{config_id}/tools", headers=headers
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["server_name"] == "gitlab"
    assert data["tool_count"] == 2
    repos = next(tool for tool in data["tools"] if tool["name"] == "list_repos")
    files = next(tool for tool in data["tools"] if tool["name"] == "get_file")
    assert repos["allowed"] is True
    assert files["allowed"] is False
    assert len(repos["tool_uid"]) == 64
    assert len(repos["schema_hash"]) == 64
    assert repos["tool_uid"] != files["tool_uid"]
    assert discovery.calls == [("A01", "gitlab", "emp1")]

    # Pinning is deterministic across calls.
    again = await client.get(
        f"/api/v1/mcp/my-connectors/{config_id}/tools", headers=headers
    )
    again_repos = next(
        tool for tool in again.json()["data"]["tools"] if tool["name"] == "list_repos"
    )
    assert again_repos["tool_uid"] == repos["tool_uid"]


async def test_tool_discovery_cross_user_forbidden(client, auth, bundle):
    await seed_user(bundle, "emp1", "t1")
    await seed_user(bundle, "emp2", "t2")
    created = await create_config(client, auth("emp1", "t1"))
    config_id = created.json()["data"]["id"]
    response = await client.get(
        f"/api/v1/mcp/my-connectors/{config_id}/tools",
        headers=auth("emp2", "t2"),
    )
    assert response.status_code == 403


async def test_tool_discovery_unconfigured_returns_502(clock, settings, bundle):
    from httpx import ASGITransport, AsyncClient

    app = create_app(settings, bundle)
    await seed_user(bundle)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://t",
    ) as http_client:
        from tests.unit.apiserver.conftest import headers_for

        headers = headers_for(settings, clock, "emp1", "t1")
        created = await create_config(http_client, headers)
        config_id = created.json()["data"]["id"]
        response = await http_client.get(
            f"/api/v1/mcp/my-connectors/{config_id}/tools", headers=headers
        )
        assert response.status_code == 502


async def test_task_submission_accepts_owned_allowed_tool(client, auth, bundle):
    await seed_user(bundle)
    headers = auth("emp1", "t1")
    await create_config(client, headers, allowed_tools=["list_repos"])
    response = await client.post(
        "/api/v1/tasks",
        json=task_payload(
            [{"connector_id": "A01", "tool": "list_repos", "args": {"path": "a"}}]
        ),
        headers=headers,
    )
    assert response.status_code == 201, response.text
    assert response.json()["data"]["params"]["mcp_tools"][0]["tool"] == "list_repos"
    entries, _ = await bundle.audits.query(None, 1, 50)
    assert "mcp.tools_selected" in [entry.action for entry in entries]


async def test_task_submission_rejects_tool_outside_allowlist(client, auth, bundle):
    await seed_user(bundle)
    headers = auth("emp1", "t1")
    await create_config(client, headers, allowed_tools=["list_repos"])
    response = await client.post(
        "/api/v1/tasks",
        json=task_payload([{"connector_id": "A01", "tool": "get_file", "args": {}}]),
        headers=headers,
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "TOOL_NOT_ALLOWED"


async def test_task_submission_rejects_other_users_connector(client, auth, bundle):
    await seed_user(bundle, "emp1", "t1")
    await seed_user(bundle, "emp2", "t2")
    await create_config(client, auth("emp1", "t1"), allowed_tools=["list_repos"])
    response = await client.post(
        "/api/v1/tasks",
        json=task_payload([{"connector_id": "A01", "tool": "list_repos", "args": {}}]),
        headers=auth("emp2", "t2"),
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "CONNECTOR_FORBIDDEN"


async def test_task_submission_rejects_malformed_selection(client, auth, bundle):
    await seed_user(bundle)
    response = await client.post(
        "/api/v1/tasks",
        json=task_payload([{"connector_id": "A01"}]),
        headers=auth("emp1", "t1"),
    )
    assert response.status_code == 400


async def test_task_submission_abac_denial_is_audited(clock, settings):
    from httpx import ASGITransport, AsyncClient

    from services.policy.client import PolicyClient
    from tidal.authz import Decision, Operations

    class Engine:
        async def decide(self, req):
            if req.operation == Operations.TOOL_CALL:
                return Decision(
                    allowed=False,
                    policy_id="test.no-tools",
                    reason="policy_denied",
                )
            return Decision(allowed=True, policy_id="test.allow", reason="ok")

    bundle = memory_bundle(clock=clock.now)
    app = create_app(
        settings,
        bundle,
        policy_client=PolicyClient(Engine(), mode="enforce", clock=clock.now),
    )
    await seed_user(bundle)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://t",
    ) as http_client:
        from tests.unit.apiserver.conftest import headers_for

        headers = headers_for(settings, clock, "emp1", "t1")
        await create_config(http_client, headers, allowed_tools=["list_repos"])
        response = await http_client.post(
            "/api/v1/tasks",
            json=task_payload(
                [{"connector_id": "A01", "tool": "list_repos", "args": {}}]
            ),
            headers=headers,
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "POLICY_DENIED"
        entries, _ = await bundle.audits.query(None, 1, 50)
        denied = [entry for entry in entries if entry.action == "policy.denied"]
        assert denied and denied[0].payload["reason"] == "policy_denied"