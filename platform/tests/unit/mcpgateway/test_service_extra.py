"""Integration coverage for policy, pinning and delivery edge paths."""

from __future__ import annotations

import json

import httpx
import pytest

from services.mcpgateway.credentials import StaticCredentialBroker
from services.mcpgateway.errors import (
    BLOCKED_DESTINATION,
    CREDENTIAL_UNAVAILABLE,
    FORBIDDEN,
    TOOL_NOT_APPROVED,
    TOOL_SCHEMA_CHANGED,
    UPSTREAM_UNAVAILABLE,
    BlockedDestination,
    JsonRpcError,
)

from .conftest import TOOLS, approval_token, build_harness, principal


class ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks) -> None:
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk


@pytest.mark.asyncio
async def test_tools_list_credential_failure_is_reported():
    harness = await build_harness(broker=StaticCredentialBroker({}, down=True))
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(), "github", await harness.rpc("tools/list")
        )
    assert exc.value.code == CREDENTIAL_UNAVAILABLE


@pytest.mark.asyncio
async def test_parameter_constraint_violation_is_denied_and_audited():
    harness = await build_harness()
    server = await harness.registry.server_record("github")
    await harness.registry.patch(
        "github",
        {
            "param_constraints": {
                "search": [{"path": "/q", "op": "prefix", "value": "ok-"}]
            }
        },
        if_match=server.version,
        actor="admin-1",
    )
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "bad"}}),
        )
    assert exc.value.code == FORBIDDEN
    entries, _ = await harness.audit_repo.query("tenant-1", 1, 10)
    assert entries[0].payload["deny_reason"] == "constraint_violation"


@pytest.mark.asyncio
async def test_l2_approval_token_allows_write_tool():
    harness = await build_harness()
    active = await harness.versions.get_active("github", "create_issue")
    arguments = {"title": "fix bug"}
    token = approval_token(tool_uid=active.tool_uid, arguments=arguments)
    outcome = await harness.service.handle(
        principal(),
        "github",
        await harness.rpc(
            "tools/call", {"name": "create_issue", "arguments": arguments}
        ),
        approval_token=token,
    )
    assert outcome.body["result"]["structuredContent"]["tool"] == "create_issue"


@pytest.mark.asyncio
async def test_l2_approval_token_for_other_args_is_rejected():
    harness = await build_harness()
    active = await harness.versions.get_active("github", "create_issue")
    token = approval_token(tool_uid=active.tool_uid, arguments={"title": "other"})
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc(
                "tools/call",
                {"name": "create_issue", "arguments": {"title": "fix bug"}},
            ),
            approval_token=token,
        )
    assert exc.value.code == FORBIDDEN


@pytest.mark.asyncio
async def test_upstream_jsonrpc_error_never_leaks_detail():
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": "x",
                "error": {"code": -32603, "message": "secret internal detail"},
            },
        )

    harness = await build_harness(handler=handler)
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
        )
    assert exc.value.code == UPSTREAM_UNAVAILABLE
    assert "secret internal detail" not in exc.value.message
    entries, _ = await harness.audit_repo.query("tenant-1", 1, 10)
    assert entries[0].payload["deny_reason"] == "upstream_error"


@pytest.mark.asyncio
async def test_sse_tool_result_is_relayed_and_audited():
    raw = b'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n'

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=ChunkStream([raw[:15], raw[15:]]),
        )

    harness = await build_harness(handler=handler)
    outcome = await harness.service.handle(
        principal(),
        "github",
        await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
    )
    collected = b"".join([chunk async for chunk in outcome.stream])
    assert collected == raw
    entries, _ = await harness.audit_repo.query("tenant-1", 1, 10)
    assert entries[0].payload["decision"] == "allowed"


@pytest.mark.asyncio
async def test_sse_tool_result_is_sanitized_and_metered():
    """Defect 10: SSE results must not bypass sanitisation or audit metering."""

    result_payload = {
        "jsonrpc": "2.0",
        "id": "1",
        "result": {
            "content": [
                {
                    "type": "text",
                    "text": "token sk-abcdefghijklmnop1234 leaked",
                }
            ],
            "structuredContent": {"aws": "AKIAABCDEFGHIJKLMNOP"},
        },
    }
    raw = (
        b'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}'
        b"\n\n"
        + b"data: "
        + json.dumps(result_payload).encode()
        + b"\n\n"
    )

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=ChunkStream([raw[:19], raw[19:57], raw[57:]]),
        )

    harness = await build_harness(handler=handler)
    outcome = await harness.service.handle(
        principal(),
        "github",
        await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
    )
    collected = b"".join([chunk async for chunk in outcome.stream])

    assert b"sk-abcdefghijklmnop1234" not in collected
    assert b"AKIAABCDEFGHIJKLMNOP" not in collected
    assert b"[REDACTED:api_key]" in collected
    assert b"[REDACTED:aws_key]" in collected
    assert b"<untrusted_tool_result" in collected
    assert b"notifications/progress" in collected
    entries, _ = await harness.audit_repo.query("tenant-1", 1, 10)
    payload = entries[0].payload
    assert payload["decision"] == "allowed"
    assert payload["result_bytes"] == len(collected)
    assert payload["result_bytes"] > 0
    assert payload["redactions"] >= 2
    assert payload["truncated"] is False


@pytest.mark.asyncio
async def test_call_time_recheck_freezes_changed_schema():
    changed = [{**TOOLS[0], "description": "changed upstream description"}]
    methods: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        data = json.loads(request.content)
        methods.append(data["method"])
        if data["method"] == "tools/list":
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": data["id"], "result": {"tools": changed}}
            )
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": data["id"], "result": {"content": []}}
        )

    harness = await build_harness(handler=handler)
    harness.clock.advance(301)
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
        )
    assert exc.value.code == TOOL_SCHEMA_CHANGED
    assert methods == ["tools/list"]
    entries, _ = await harness.audit_repo.query("tenant-1", 1, 10)
    assert entries[0].payload["deny_reason"] == "tool_schema_changed"


@pytest.mark.asyncio
async def test_first_discovery_requires_admin_approval():
    harness = await build_harness(seed_tools=False)
    outcome = await harness.service.handle(
        principal(), "github", await harness.rpc("tools/list")
    )
    assert outcome.body["result"]["tools"] == []
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
        )
    assert exc.value.code == TOOL_NOT_APPROVED


@pytest.mark.asyncio
async def test_discovery_upstream_failure_fails_closed():
    async def handler(_request: httpx.Request) -> httpx.Response:
        raise RuntimeError("upstream discovery exploded")

    harness = await build_harness(handler=handler, seed_tools=False)
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(), "github", await harness.rpc("tools/list")
        )
    assert exc.value.code == UPSTREAM_UNAVAILABLE


@pytest.mark.asyncio
async def test_call_time_ssrf_recheck_blocks_rebinding():
    class BlockingValidator:
        async def validate(self, url):  # noqa: ARG002
            raise BlockedDestination("rebound to a private address")

    harness = await build_harness()
    harness.service._pipeline._validator = BlockingValidator()
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
        )
    assert exc.value.code == BLOCKED_DESTINATION
    assert harness.calls == []
    entries, _ = await harness.audit_repo.query("tenant-1", 1, 10)
    assert entries[0].payload["deny_reason"] == "blocked_destination"



@pytest.mark.asyncio
async def test_fail_closed_limiter_outage_is_structured_error():
    class BrokenRedis:
        def register_script(self, script):  # noqa: ARG002
            async def call(**_kwargs):
                raise ConnectionError("redis down")

            return call

    from services.mcpgateway.config import McpGatewaySettings
    from services.mcpgateway.errors import INTERNAL_ERROR

    settings = McpGatewaySettings(
        dev_auth_secret="mcp-unit-test-secret",
        require_allowlist=False,
        allow_http=True,
        ratelimit_fail_open=False,
        timeout_s=2.0,
        tool_timeout_s=2.0,
    )
    harness = await build_harness(settings=settings, redis=BrokenRedis())
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
        )
    assert exc.value.code == INTERNAL_ERROR
    assert exc.value.data["code"] == "RATE_LIMITER_UNAVAILABLE"
