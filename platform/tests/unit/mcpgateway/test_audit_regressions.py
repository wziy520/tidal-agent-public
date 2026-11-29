"""Regression tests for the 2026-11-23 gateway logic audit (mcp-gateway)."""

from __future__ import annotations

import json

import httpx
import pytest

from services.mcpgateway.audit import AuditWriter
from services.mcpgateway.errors import (
    BLOCKED_DESTINATION,
    INTERNAL_ERROR,
    RATE_LIMITED,
    TOOL_SCHEMA_CHANGED,
    JsonRpcError,
)
from services.mcpgateway.main import create_app
from services.mcpgateway.ratelimit import BucketResult
from services.mcpgateway.schemas import McpServer

from .common import TOOLS, approval_token, principal
from .conftest import build_harness, harness_settings
from .test_service_audit import BrokenAuditRepo


class ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks) -> None:
        self.chunks = list(chunks)

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk

    async def aclose(self) -> None:
        return None


def _sse_handler(frames: list[bytes], calls: list[dict]):
    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append({"url": str(request.url)})
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=ChunkStream(frames),
        )

    return handler


def _result_frame(text: str) -> bytes:
    payload = {
        "jsonrpc": "2.0",
        "id": "1",
        "result": {"content": [{"type": "text", "text": text}]},
    }
    return b"data: " + json.dumps(payload).encode() + b"\n\n"


async def _entries(harness):
    entries, _total = await harness.audit_repo.query("tenant-1", 1, 50)
    return entries


# --- P0-2: streaming tools/call audit is fail-closed -----------------------


@pytest.mark.asyncio
async def test_stream_start_record_exists_before_first_byte():
    harness = await build_harness(handler=_sse_handler([_result_frame("hello")], []))
    outcome = await harness.service.handle(
        principal(),
        "github",
        await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
    )
    entries = await _entries(harness)
    assert outcome.stream is not None
    assert len(entries) == 1
    payload = entries[0].payload
    assert payload["decision"] == "allowed"
    assert payload["phase"] == "started"
    assert payload["tool_uid"]
    await outcome.stream.aclose()


@pytest.mark.asyncio
async def test_stream_completion_and_client_abort_are_audited():
    harness = await build_harness(
        handler=_sse_handler([_result_frame("hello"), _result_frame("world")], [])
    )
    outcome = await harness.service.handle(
        principal(),
        "github",
        await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
    )
    iterator = outcome.stream.__aiter__()
    first = await iterator.__anext__()
    assert b"hello" in first
    await outcome.stream.aclose()  # simulate client disconnect mid-stream

    entries = await _entries(harness)
    phases = {entry.payload.get("phase") for entry in entries}
    assert "started" in phases
    assert "completed" in phases or "interrupted" in phases
    assert {entry.payload["decision"] for entry in entries} == {"allowed"}


@pytest.mark.asyncio
async def test_stream_is_refused_when_start_audit_fails():
    harness = await build_harness(
        audit_writer=AuditWriter(BrokenAuditRepo(), fail_mode="closed"),
        handler=_sse_handler([_result_frame("hello")], []),
    )
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
        )
    assert exc.value.code == INTERNAL_ERROR
    assert exc.value.data["code"] == "AUDIT_UNAVAILABLE"


# --- P1-6: every SSE payload is sanitised ----------------------------------


@pytest.mark.asyncio
async def test_non_dict_sse_result_is_wrapped_and_redacted():
    secret = "AKIA" + "A" * 16
    frames = [
        b'data: {"result": "' + secret.encode() + b'"}\n\n',
        b"data: not json " + ("sk-" + "x" * 24).encode() + b"\n\n",
        (
            b'data: {"jsonrpc":"2.0","method":"notifications/progress",'
            b'"params":{"message":"AKIA' + b"A" * 16 + b'"}}\n\n'
        ),
    ]
    harness = await build_harness(handler=_sse_handler(frames, []))
    outcome = await harness.service.handle(
        principal(),
        "github",
        await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
    )
    raw = b"".join([chunk async for chunk in outcome.stream])
    assert secret.encode() not in raw
    assert b"sk-xxxxxxxx" not in raw
    assert b"untrusted_tool_result" in raw
    assert b"[REDACTED:aws_key]" in raw
    entries = await _entries(harness)
    completed = [entry for entry in entries if entry.payload.get("phase") == "completed"]
    assert completed and completed[0].payload["redactions"] >= 2


# --- P1-7: tools/list re-validates SSRF on every call ----------------------


@pytest.mark.asyncio
async def test_tools_list_runs_runtime_ssrf_check():
    harness = await build_harness()

    async def blocked(_host: str, _port: int) -> list[str]:
        return ["127.0.0.1"]

    harness.validator._resolve = blocked
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(), "github", await harness.rpc("tools/list")
        )
    assert exc.value.code == BLOCKED_DESTINATION
    assert harness.calls == []


# --- P1-11: approval tokens are bound to the confirming subject ------------


@pytest.mark.asyncio
async def test_approval_token_cannot_be_replayed_by_another_user():
    harness = await build_harness()
    arguments = {"title": "x"}
    tool = next(item for item in TOOLS if item["name"] == "create_issue")
    from services.mcpgateway.hashing import schema_hash, tool_uid

    uid = tool_uid("github", "create_issue", schema_hash(tool))
    token = approval_token(tool_uid=uid, arguments=arguments)

    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(sub="u-2"),
            "github",
            await harness.rpc(
                "tools/call", {"name": "create_issue", "arguments": arguments}
            ),
            approval_token=token,
        )
    assert exc.value.data["code"] == "APPROVAL_INVALID"
    assert harness.calls == []

    outcome = await harness.service.handle(
        principal(sub="u-1"),
        "github",
        await harness.rpc(
            "tools/call", {"name": "create_issue", "arguments": arguments}
        ),
        approval_token=token,
    )
    assert outcome.status == 200


# --- P2-7: request body size limit ----------------------------------------


@pytest.mark.asyncio
async def test_oversized_request_body_is_rejected_with_413():
    harness = await build_harness()
    settings = harness_settings().model_copy(update={"max_request_bytes": 1024})
    app = create_app(settings, service=harness.service, metrics=harness.metrics)
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "search", "arguments": {"q": "x" * 5000}},
        }
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://mcp.test"
    ) as client:
        token = harness.settings.dev_auth_secret
        response = await client.post(
            "/mcp/github",
            content=body.encode(),
            headers={
                "Authorization": f"Bearer {_bearer(token)}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == -32600


def _bearer(secret: str) -> str:
    from .common import make_token

    return make_token(secret=secret)


# --- P2-9: rate limiting happens before credential fetch/discovery ---------


class _DenyLimiter:
    def __init__(self) -> None:
        self.calls = 0

    async def check_call(self, _tenant: str, _server: str):
        self.calls += 1
        return BucketResult(False, 0, 1000)

    async def check_discovery(self, _tenant: str, _server: str):
        return BucketResult(True, 1, 0)


class _CountingBroker:
    def __init__(self) -> None:
        self.fetches = 0

    async def fetch(self, _tenant, _server, _auth_type, _auth_ref):
        self.fetches += 1
        raise AssertionError("credential fetch must not happen when rate limited")


@pytest.mark.asyncio
async def test_rate_limit_denies_before_credential_fetch_and_upstream():
    broker = _CountingBroker()
    limiter = _DenyLimiter()
    harness = await build_harness(broker=broker, limiter=limiter)
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
        )
    assert exc.value.code == RATE_LIMITED
    assert limiter.calls == 1
    assert broker.fetches == 0
    assert harness.calls == []


# --- P3-6: missing pin snapshot is a deny ---------------------------------


@pytest.mark.asyncio
async def test_missing_pin_snapshot_freezes_the_tool():
    harness = await build_harness()
    server = await harness.servers.get("github")
    await harness.servers.save(
        McpServer.model_validate(
            {**server.model_dump(), "tool_hashes": {}, "version": server.version + 1}
        )
    )
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
        )
    assert exc.value.code == TOOL_SCHEMA_CHANGED
    assert harness.calls == []

# --- P2-9: implicit rediscovery consumes the discovery bucket --------------


class _DiscoveryDenyLimiter:
    def __init__(self) -> None:
        self.call_checks = 0
        self.discovery_checks = 0

    async def check_call(self, _tenant: str, _server: str):
        self.call_checks += 1
        return BucketResult(True, 10, 0)

    async def check_discovery(self, _tenant: str, _server: str):
        self.discovery_checks += 1
        return BucketResult(False, 0, 250)


@pytest.mark.asyncio
async def test_implicit_rediscovery_is_rate_limited_before_credentials():
    broker = _CountingBroker()
    limiter = _DiscoveryDenyLimiter()
    harness = await build_harness(
        broker=broker,
        limiter=limiter,
        settings=harness_settings().model_copy(
            update={"rediscover_s": 0, "discovery_rps": 1.0}
        ),
    )
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
        )
    assert exc.value.code == RATE_LIMITED
    assert limiter.call_checks == 1
    assert limiter.discovery_checks == 1
    assert broker.fetches == 0
    assert harness.calls == []
