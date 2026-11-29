"""MCP gateway HTTP surface: envelope, headers, auth, rates, health (RED)."""

from __future__ import annotations

import json

import httpx
import pytest

from services.mcpgateway.config import McpGatewaySettings
from services.mcpgateway.main import create_app
from services.mcpgateway.metrics import GatewayMetrics

from .conftest import (
    SECRET,
    build_harness,
    make_token,
)


def _settings(**overrides) -> McpGatewaySettings:
    data = {
        "dev_auth_secret": SECRET,
        "require_allowlist": False,
        "allow_http": True,
        "ratelimit_rps": 1000.0,
        "ratelimit_burst": 10_000,
        "server_ratelimit_rps": 1000.0,
        "server_ratelimit_burst": 10_000,
        "discovery_rps": 1000.0,
        "discovery_burst": 10_000,
        "timeout_s": 2.0,
        "tool_timeout_s": 2.0,
    }
    data.update(overrides)
    return McpGatewaySettings(**data)


def _client(harness, *, metrics=None) -> httpx.AsyncClient:
    app = create_app(
        harness.settings,
        service=harness.service,
        metrics=metrics or harness.metrics,
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://mcp-gateway.test"
    )


def _headers(token: str | None = None, **overrides) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {token or make_token()}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "X-Tidal-Tenant": "tenant-1",
    }
    headers.update(overrides)
    return headers


async def _post(client, harness, payload: dict, **header_overrides):
    return await client.post(
        "/mcp/github", json=payload, headers=_headers(**header_overrides)
    )


def _rpc(method: str, params: dict | None = None, request_id="r1") -> dict:
    payload = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        payload["params"] = params
    return payload


@pytest.mark.asyncio
async def test_ping_is_local_and_upstream_untouched():
    harness = await build_harness()
    async with _client(harness) as client:
        response = await _post(client, harness, _rpc("ping"))
    assert response.status_code == 200
    assert response.json() == {"jsonrpc": "2.0", "id": "r1", "result": {}}
    assert harness.calls == []


@pytest.mark.asyncio
async def test_initialize_negotiates_supported_versions():
    harness = await build_harness()
    async with _client(harness) as client:
        current = await _post(
            client,
            harness,
            _rpc("initialize", {"protocolVersion": "2026-07-28", "capabilities": {}}),
        )
        legacy = await _post(
            client,
            harness,
            _rpc("initialize", {"protocolVersion": "2025-06-18"}),
        )
    assert current.json()["result"]["protocolVersion"] == "2026-07-28"
    assert current.json()["result"]["capabilities"] == {"tools": {"listChanged": False}}
    assert legacy.json()["result"]["protocolVersion"] == "2025-06-18"


@pytest.mark.asyncio
async def test_notification_returns_202_with_empty_body():
    harness = await build_harness()
    payload = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    async with _client(harness) as client:
        response = await client.post(
            "/mcp/github", json=payload, headers=_headers()
        )
    assert response.status_code == 202
    assert response.content == b""


@pytest.mark.asyncio
async def test_unsupported_methods_return_method_not_found():
    harness = await build_harness()
    async with _client(harness) as client:
        response = await _post(client, harness, _rpc("resources/list"))
    assert response.status_code == 200
    assert response.json()["error"]["code"] == -32601
    assert harness.calls == []


@pytest.mark.asyncio
async def test_parse_and_batch_errors():
    harness = await build_harness()
    async with _client(harness) as client:
        bad_json = await client.post(
            "/mcp/github", content=b"{oops", headers=_headers()
        )
        batch = await client.post(
            "/mcp/github",
            content=json.dumps([_rpc("ping")]).encode(),
            headers=_headers(),
        )
    assert bad_json.status_code == 200
    assert bad_json.json()["error"]["code"] == -32700
    assert batch.json()["error"]["code"] == -32600


@pytest.mark.asyncio
async def test_mcp_headers_must_match_body():
    harness = await build_harness()
    async with _client(harness) as client:
        mismatched = await _post(
            client, harness, _rpc("ping"), **{"Mcp-Method": "tools/list"}
        )
        missing = await _post(
            client,
            harness,
            _rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
            **{"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call"},
        )
    assert mismatched.json()["error"]["code"] == -32600
    assert missing.json()["error"]["code"] == -32600
    assert harness.calls == []


@pytest.mark.asyncio
async def test_get_is_not_allowed():
    harness = await build_harness()
    async with _client(harness) as client:
        response = await client.get("/mcp/github", headers=_headers())
    assert response.status_code == 405


@pytest.mark.asyncio
async def test_authentication_and_scope_errors():
    harness = await build_harness()
    async with _client(harness) as client:
        missing = await client.post("/mcp/github", json=_rpc("ping"))
        bad_scope = await _post(
            client, harness, _rpc("ping"), Authorization=f"Bearer {make_token(scopes=['other'])}"
        )
        mismatch = await _post(
            client, harness, _rpc("ping"), **{"X-Tidal-Tenant": "tenant-2"}
        )
    assert missing.status_code == 401
    assert bad_scope.status_code == 403
    assert mismatch.status_code == 403


@pytest.mark.asyncio
async def test_tools_call_injects_credentials_and_sanitizes_result():
    harness = await build_harness()
    async with _client(harness) as client:
        response = await client.post(
            "/mcp/github",
            json=_rpc("tools/call", {"name": "search", "arguments": {"q": "hello"}}),
            headers=_headers(
                **{
                    "Mcp-Method": "tools/call",
                    "Mcp-Name": "search",
                    "X-Tidal-Approval-Token": "not-needed-for-l1",
                }
            ),
        )
    assert response.status_code == 200
    result = response.json()["result"]
    text = result["content"][0]["text"]
    assert text.startswith("<untrusted_tool_result")
    assert "output of search" in text
    assert result["_meta"]["tidal"]["untrusted"] is True
    outbound = {k.lower(): v for k, v in harness.calls[-1]["headers"].items()}
    assert outbound["x-api-key"] == "tenant-1-secret"
    assert "authorization" not in outbound
    assert "cookie" not in outbound
    assert outbound["mcp-name"] == "search"


@pytest.mark.asyncio
async def test_rate_limit_denial_is_jsonrpc_200_and_audited(redis):
    settings = _settings(ratelimit_burst=1, ratelimit_rps=0.001, server_ratelimit_burst=100)
    harness = await build_harness(settings=settings, redis=redis)
    async with _client(harness) as client:
        first = await _post(
            client, harness, _rpc("tools/call", {"name": "search", "arguments": {"q": "a"}})
        )
        second = await _post(
            client, harness, _rpc("tools/call", {"name": "search", "arguments": {"q": "a"}})
        )
    assert first.status_code == 200 and "result" in first.json()
    assert second.status_code == 200
    error = second.json()["error"]
    assert error["code"] == -32002
    assert error["data"]["retry_after_ms"] > 0
    entries, _ = await harness.audit_repo.query("tenant-1", 1, 10)
    decisions = [entry.payload for entry in entries]
    assert any(payload["decision"] == "denied" and payload["deny_reason"] == "rate_limited"
               for payload in decisions)


@pytest.mark.asyncio
async def test_health_and_metrics_endpoints():
    harness = await build_harness(metrics=GatewayMetrics())
    async with _client(harness) as client:
        health = await client.get("/healthz")
        ready = await client.get("/readyz")
        await _post(client, harness, _rpc("ping"))
        metrics = await client.get("/metrics")
    assert health.status_code == 200
    assert ready.status_code == 200
    assert metrics.status_code == 200
    assert b"mcp_requests_total" in metrics.content