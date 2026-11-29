"""OpenAPI documentation surface (Spec 11 section 3)."""

from __future__ import annotations


async def test_openapi_is_served_under_api_prefix(client):
    response = await client.get("/api/v1/openapi.json")
    assert response.status_code == 200
    spec = response.json()
    assert "success" not in spec  # raw OpenAPI, not enveloped
    assert spec["info"]["title"] == "TidalAgent Platform API"
    paths = spec["paths"]
    assert "/api/v1/auth/pats" in paths
    assert "/api/v1/auth/pats/{pat_id}" in paths
    assert "/api/v1/mcp/catalog" in paths
    assert "/api/v1/mcp/my-connectors/{config_id}/tools" in paths
    assert "/api/v1/tasks" in paths
    assert "/mcp/tidal" in paths

    create_pat = paths["/api/v1/auth/pats"]["post"]
    assert create_pat["summary"] == "Create a personal access token"
    assert "plaintext" in create_pat["description"]
    tags = {tag["name"] for tag in spec.get("tags", [])}
    assert {"mcp-selfservice", "pats"} <= tags


async def test_docs_ui_is_available(client):
    response = await client.get("/api/v1/docs")
    assert response.status_code == 200
    assert "swagger" in response.text.lower() or "openapi" in response.text.lower()