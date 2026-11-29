"""The six services come up together; MCP management API is mounted on apiserver."""

from __future__ import annotations

from tests.e2e.conftest import auth_headers, client_for, login

SERVER = {
    "name": "internal-weather",
    "base_url": "https://mcp.example.com",
    "tool_allowlist": {"echo": "L2"},
    "visible_tenants": ["*"],
}


async def test_all_six_services_serve_healthz(stack) -> None:
    apps = [
        stack.apiserver,
        stack.scheduler_app,
        stack.runner_app,
        stack.watchdog_app,
        stack.modelgateway_app,
        stack.mcpgateway_app,
    ]
    for app in apps:
        async with client_for(app) as client:
            response = await client.get("/healthz")
            assert response.status_code == 200, response.text


async def test_mcp_management_api_crud_and_pinning(stack) -> None:
    async with client_for(stack.apiserver) as api:
        admin_token, _tenant = await login(api, "admin", role="platform-admin")
        employee_token, _tenant2 = await login(api, "emp")
        admin = auth_headers(admin_token)
        employee = auth_headers(employee_token)

        created = await api.post("/api/v1/mcp/servers", json=SERVER, headers=admin)
        assert created.status_code == 201, created.text
        data = created.json()["data"]
        assert data["auth_ref_set"] is False
        assert "auth_ref" not in data

        duplicate = await api.post("/api/v1/mcp/servers", json=SERVER, headers=admin)
        assert duplicate.status_code == 409

        forbidden = await api.post(
            "/api/v1/mcp/servers",
            json={**SERVER, "name": "other-server"},
            headers=employee,
        )
        assert forbidden.status_code == 403

        listing = await api.get("/api/v1/mcp/servers", headers=admin)
        assert listing.status_code == 200
        assert listing.json()["meta"]["total"] == 1

        fetched = await api.get(
            f"/api/v1/mcp/servers/{SERVER['name']}", headers=admin
        )
        assert fetched.status_code == 200

        patched = await api.patch(
            f"/api/v1/mcp/servers/{SERVER['name']}",
            json={"enabled": True},
            headers={**admin, "If-Match": "1"},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["data"]["enabled"] is True
        assert patched.json()["data"]["version"] == 2

        stale = await api.patch(
            f"/api/v1/mcp/servers/{SERVER['name']}",
            json={"enabled": False},
            headers={**admin, "If-Match": "1"},
        )
        assert stale.status_code == 409

        discovered = await api.post(
            f"/api/v1/mcp/servers/{SERVER['name']}/discover", headers=admin
        )
        assert discovered.status_code == 200, discovered.text
        pending = discovered.json()["data"]["pending"]
        assert pending == ["echo"]
        tool_uid = discovered.json()["data"]["versions"][0]["tool_uid"]

        tools = await api.get(
            f"/api/v1/mcp/servers/{SERVER['name']}/tools?state=PENDING",
            headers=admin,
        )
        assert [tool["tool_name"] for tool in tools.json()["data"]] == ["echo"]

        approved = await api.post(
            f"/api/v1/mcp/servers/{SERVER['name']}/tools/echo/approve",
            json={"tool_uid": tool_uid},
            headers=admin,
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["data"]["state"] == "ACTIVE"

        removed = await api.delete(
            f"/api/v1/mcp/servers/{SERVER['name']}", headers=admin
        )
        assert removed.status_code == 200, removed.text
        assert removed.json()["data"]["enabled"] is False