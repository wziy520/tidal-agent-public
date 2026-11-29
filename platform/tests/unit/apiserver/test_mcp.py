"""T-17b: platform MCP Server JSON-RPC tools and guardrails (US-022)."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from services.apiserver.services.canonical import sha256_hex
from tests.unit.apiserver.conftest import (
    headers_for,
    make_settings,
    seed_task,
    seed_tenant,
)
from tidal.statemachine import TaskState

SUBMIT_ARGS = {
    "task_type": "code_dev",
    "title": "mcp task",
    "params": {"repo_url": "https://github.com/e/r", "instruction": "fix it"},
    "idempotency_key": "mcp-key-0001",
}


async def rpc(client, headers, method, params=None, request_id=1):
    body = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        body["params"] = params
    return await client.post("/mcp/tidal", json=body, headers=headers)


def structured(response):
    return response.json()["result"]["structuredContent"]


@asynccontextmanager
async def custom_app(clock, **overrides):
    settings = make_settings(**overrides)
    bundle = memory_bundle(clock=clock.now)
    app = create_app(settings, bundle)
    await seed_tenant(bundle, "t1", "u1")
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://t",
    ) as client:
        yield settings, bundle, client


async def test_initialize_and_ping(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    init = await rpc(
        client,
        auth("u1", "t1"),
        "initialize",
        {"protocolVersion": "2025-06-18"},
    )
    result = init.json()["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    unsupported = await rpc(
        client, auth("u1", "t1"), "initialize", {"protocolVersion": "1999-01-01"}
    )
    assert unsupported.json()["result"]["protocolVersion"] == "2026-07-28"
    ping = await rpc(client, auth("u1", "t1"), "ping")
    assert ping.json()["result"] == {}


async def test_tools_list_has_eleven_tools(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await rpc(client, auth("u1", "t1"), "tools/list")
    tools = response.json()["result"]["tools"]
    assert [tool["name"] for tool in tools] == [
        "tidal_submit_task",
        "tidal_list_tasks",
        "tidal_get_task",
        "tidal_cancel_task",
        "tidal_queue_status",
        "tidal_list_connectors",
        "tidal_configure_connector",
        "tidal_list_my_connectors",
        "tidal_manage_credential",
        "tidal_create_pat",
        "tidal_list_pats",
    ]
    assert all(tool["inputSchema"]["type"] == "object" for tool in tools)
    assert all(tool["outputSchema"]["type"] == "object" for tool in tools)


async def test_submit_and_replay(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    first = await rpc(
        client, headers, "tools/call", {"name": "tidal_submit_task", "arguments": SUBMIT_ARGS}
    )
    payload = structured(first)
    assert payload["state"] == "QUEUED"
    assert payload["idempotent_replay"] is False
    assert payload["queue_position"] == 1
    assert payload["next_poll_after_ms"] == 30000
    second = await rpc(
        client, headers, "tools/call", {"name": "tidal_submit_task", "arguments": SUBMIT_ARGS}
    )
    replay = structured(second)
    assert replay["idempotent_replay"] is True
    assert replay["task_id"] == payload["task_id"]


async def test_list_and_get(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    submitted = structured(
        await rpc(
            client,
            headers,
            "tools/call",
            {"name": "tidal_submit_task", "arguments": SUBMIT_ARGS},
        )
    )
    listing = structured(
        await rpc(
            client, headers, "tools/call", {"name": "tidal_list_tasks", "arguments": {}}
        )
    )
    assert listing["total"] == 1
    assert listing["items"][0]["id"] == submitted["task_id"]
    detail = structured(
        await rpc(
            client,
            headers,
            "tools/call",
            {
                "name": "tidal_get_task",
                "arguments": {"task_id": submitted["task_id"]},
            },
        )
    )
    assert detail["state"] == "QUEUED"
    assert detail["next_poll_after_ms"] == 30000
    assert detail["progress"] == {"step": 0}


async def test_get_missing_task(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await rpc(
        client,
        auth("u1", "t1"),
        "tools/call",
        {"name": "tidal_get_task", "arguments": {"task_id": "a" * 32}},
    )
    result = response.json()["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "TASK_NOT_FOUND"


async def test_cancel_is_idempotent(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    submitted = structured(
        await rpc(
            client,
            headers,
            "tools/call",
            {"name": "tidal_submit_task", "arguments": SUBMIT_ARGS},
        )
    )
    args = {"task_id": submitted["task_id"], "reason": "stop"}
    first = structured(
        await rpc(
            client, headers, "tools/call", {"name": "tidal_cancel_task", "arguments": args}
        )
    )
    assert first["already_cancelled"] is False
    second = structured(
        await rpc(
            client, headers, "tools/call", {"name": "tidal_cancel_task", "arguments": args}
        )
    )
    assert second["already_cancelled"] is True


async def test_cancel_terminal_task(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    task = await seed_task(
        bundle, tenant_id="t1", owner_uid="u1", state=TaskState.SUCCEEDED
    )
    response = await rpc(
        client,
        auth("u1", "t1"),
        "tools/call",
        {
            "name": "tidal_cancel_task",
            "arguments": {"task_id": task.id, "reason": "late"},
        },
    )
    result = response.json()["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "TASK_TERMINAL"


async def test_queue_status(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await rpc(
        client,
        auth("u1", "t1"),
        "tools/call",
        {"name": "tidal_queue_status", "arguments": {}},
    )
    data = structured(response)
    assert data["window"]["open"] is False
    assert data["window"]["override"] == "auto"
    assert data["headroom"]["headroom"] == 0.0
    assert data["summary"]["queued"] == 0
    assert data["summary"]["running"] == 0
    assert data["quota"]["daily_cpu_hours_limit"] == 200.0


async def test_invalid_and_unknown_tools(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    missing = await rpc(
        client,
        headers,
        "tools/call",
        {"name": "tidal_submit_task", "arguments": {"task_type": "code_dev"}},
    )
    assert missing.json()["error"]["code"] == -32602
    unknown = await rpc(
        client, headers, "tools/call", {"name": "not_a_tool", "arguments": {}}
    )
    assert unknown.json()["error"]["code"] == -32602


async def test_auditor_read_only_tools(client, bundle, auth):
    await seed_tenant(bundle, "taud", "aud", kind="employee")
    headers = auth("aud", "taud", role="auditor")
    read = await rpc(
        client, headers, "tools/call", {"name": "tidal_list_tasks", "arguments": {}}
    )
    assert read.json()["result"]["isError"] is False
    write = await rpc(
        client,
        headers,
        "tools/call",
        {"name": "tidal_submit_task", "arguments": SUBMIT_ARGS},
    )
    result = write.json()["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "FORBIDDEN"


async def test_explicit_read_only_scopes(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1", scopes=("tidal.tasks:read",))
    write = await rpc(
        client,
        headers,
        "tools/call",
        {"name": "tidal_submit_task", "arguments": SUBMIT_ARGS},
    )
    assert write.json()["result"]["structuredContent"]["code"] == "FORBIDDEN"


async def test_tool_invocation_audit_hashes_params(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    await rpc(
        client,
        auth("u1", "t1"),
        "tools/call",
        {"name": "tidal_submit_task", "arguments": SUBMIT_ARGS},
    )
    entries, _ = await bundle.audits.query(None, 1, 50)
    tool_entries = [entry for entry in entries if entry.action == "tool.invoked"]
    assert tool_entries
    payload = tool_entries[0].payload
    assert payload["tool"] == "tidal_submit_task"
    assert payload["params_hash"] == sha256_hex(SUBMIT_ARGS)
    assert "instruction" not in payload
    assert payload["result_code"] == "OK"


async def test_rate_limit_returns_rpc_error(clock):
    async with custom_app(clock, mcp_rate_limit_rps=1) as (settings, bundle, client):
        headers = headers_for(settings, clock, "u1", "t1")
        first = await rpc(
            client, headers, "tools/call", {"name": "tidal_list_tasks", "arguments": {}}
        )
        second = await rpc(
            client, headers, "tools/call", {"name": "tidal_list_tasks", "arguments": {}}
        )
        assert first.json()["result"]["isError"] is False
        error = second.json()["error"]
        assert error["code"] == -32000
        assert error["data"]["code"] == "RATE_LIMITED"
        assert error["data"]["retry_after_ms"] == 1000


async def test_submit_approval_required(clock):
    async with custom_app(clock, mcp_submit_per_min=1) as (settings, bundle, client):
        headers = headers_for(settings, clock, "u1", "t1")
        first = await rpc(
            client,
            headers,
            "tools/call",
            {"name": "tidal_submit_task", "arguments": SUBMIT_ARGS},
        )
        assert first.json()["result"]["isError"] is False
        second = await rpc(
            client,
            headers,
            "tools/call",
            {
                "name": "tidal_submit_task",
                "arguments": {**SUBMIT_ARGS, "idempotency_key": "mcp-key-0002"},
            },
        )
        result = second.json()["result"]
        assert result["isError"] is True
        assert result["structuredContent"]["code"] == "APPROVAL_REQUIRED"
        assert result["structuredContent"]["retry_after_ms"] == 60000
        assert "budget" in result["structuredContent"]


async def test_protocol_framing(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    notification = await client.post(
        "/mcp/tidal",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers=headers,
    )
    assert notification.status_code == 202
    get_response = await client.get("/mcp/tidal", headers=headers)
    assert get_response.status_code == 405
    bad_json = await client.post(
        "/mcp/tidal",
        content=b"{",
        headers={**headers, "content-type": "application/json"},
    )
    assert bad_json.json()["error"]["code"] == -32700
    ghost = await rpc(client, headers, "nope/nope")
    assert ghost.json()["error"]["code"] == -32601
    unauth = await client.post(
        "/mcp/tidal", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}
    )
    assert unauth.status_code == 401
    assert unauth.json()["error"]["code"] == "AUTH_REQUIRED"
    assert json.loads(bad_json.text)["jsonrpc"] == "2.0"

async def test_invalid_task_params_return_invalid_argument(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    arguments = {
        "task_type": "review",
        "title": "bad params",
        "params": {"rules": ["security"]},
        "idempotency_key": "mcp-bad-params-1",
    }
    response = await rpc(
        client,
        auth("u1", "t1"),
        "tools/call",
        {"name": "tidal_submit_task", "arguments": arguments},
    )
    result = response.json()["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "INVALID_ARGUMENT"
