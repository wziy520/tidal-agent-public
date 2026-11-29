"""Additional proxy paths: streamed JSON, SSE errors, helper calls."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest

from services.mcpgateway.credentials import UpstreamCredential
from services.mcpgateway.errors import (
    RESULT_TOO_LARGE,
    UPSTREAM_UNAVAILABLE,
    JsonRpcError,
)
from services.mcpgateway.proxy import UpstreamProxy
from services.mcpgateway.schemas import McpServer

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


class ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks, *, fail_at=None, delay=0.0) -> None:
        self._chunks = chunks
        self._fail_at = fail_at
        self._delay = delay

    async def __aiter__(self):
        for index, chunk in enumerate(self._chunks):
            if self._delay:
                await asyncio.sleep(self._delay)
            if self._fail_at is not None and index == self._fail_at:
                raise httpx.RemoteProtocolError("stream broke")
            yield chunk


class FakeSettings:
    connect_timeout_s = 1.0
    timeout_s = 0.1
    max_result_chars = 1000


def _server(**overrides) -> McpServer:
    data = {
        "name": "github",
        "base_url": "https://git.example.com/mcp",
        "enabled": True,
        "created_at": NOW,
        "updated_at": NOW,
    }
    data.update(overrides)
    return McpServer(**data)


def _proxy(handler, settings=None):
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(5.0),
        follow_redirects=False,
        trust_env=False,
    )
    return UpstreamProxy(client, settings or FakeSettings()), client


@pytest.mark.asyncio
async def test_streamed_json_body_is_read_with_limit():
    raw = json.dumps({"jsonrpc": "2.0", "id": "1", "result": {"ok": True}}).encode()

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=ChunkStream([raw[:5], raw[5:]]),
        )

    proxy, client = _proxy(handler)
    result = await proxy.call(_server(), {"jsonrpc": "2.0"}, {})
    assert result.body["result"] == {"ok": True}
    assert result.result_bytes == len(raw)
    await client.aclose()


@pytest.mark.asyncio
async def test_sse_oversize_raises_while_streaming():
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=ChunkStream([b"x" * 2000, b"y" * 2000]),
        )

    proxy, client = _proxy(handler)
    result = await proxy.call(_server(max_result_bytes=1024), {"jsonrpc": "2.0"}, {})
    with pytest.raises(JsonRpcError) as exc:
        async for _chunk in result.stream:
            pass
    assert exc.value.code == RESULT_TOO_LARGE
    await client.aclose()


@pytest.mark.asyncio
async def test_sse_midstream_failure_maps_to_upstream_error():
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=ChunkStream([b"data: 1\n\n", b"data: 2\n\n"], fail_at=1),
        )

    proxy, client = _proxy(handler)
    result = await proxy.call(_server(), {"jsonrpc": "2.0"}, {})
    with pytest.raises(JsonRpcError) as exc:
        async for _chunk in result.stream:
            pass
    assert exc.value.code == UPSTREAM_UNAVAILABLE
    await client.aclose()


@pytest.mark.asyncio
async def test_sse_idle_timeout_maps_to_upstream_error():
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=ChunkStream([b"data: 1\n\n", b"data: 2\n\n"], delay=0.3),
        )

    proxy, client = _proxy(handler)
    result = await proxy.call(_server(), {"jsonrpc": "2.0"}, {})
    with pytest.raises(JsonRpcError) as exc:
        async for _chunk in result.stream:
            pass
    assert exc.value.code == UPSTREAM_UNAVAILABLE
    await client.aclose()


@pytest.mark.asyncio
async def test_list_tools_and_call_tool_helpers():
    seen: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        data = json.loads(request.content)
        seen.append({"body": data, "headers": dict(request.headers)})
        if data["method"] == "tools/list":
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": data["id"], "result": {"tools": [{"name": "x"}]}}
            )
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": data["id"], "result": {"content": []}}
        )

    proxy, client = _proxy(handler)
    credential = UpstreamCredential({"X-API-Key": "secret"}, NOW, "lease")
    tools = await proxy.list_tools(_server(), credential.headers, trace_id="t1")
    result = await proxy.call_tool(
        _server(), credential.headers, "x", {"a": 1}, trace_id="t2"
    )
    assert tools == [{"name": "x"}]
    assert result.body["result"] == {"content": []}
    assert seen[0]["headers"]["mcp-method"] == "tools/list"
    assert seen[1]["headers"]["mcp-name"] == "x"
    assert seen[1]["body"]["params"] == {"name": "x", "arguments": {"a": 1}}
    await client.aclose()


@pytest.mark.asyncio
async def test_non_object_json_maps_to_upstream_error():
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=["array"])

    proxy, client = _proxy(handler)
    with pytest.raises(JsonRpcError):
        await proxy.call(_server(), {"jsonrpc": "2.0"}, {})
    await client.aclose()


@pytest.mark.asyncio
async def test_4xx_and_3xx_status_paths():
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "no"})

    proxy, client = _proxy(handler)
    with pytest.raises(JsonRpcError) as exc:
        await proxy.call(_server(), {"jsonrpc": "2.0"}, {})
    assert exc.value.code == UPSTREAM_UNAVAILABLE
    await client.aclose()


@pytest.mark.asyncio
async def test_list_tools_rejects_error_and_stream_responses():
    async def error_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": "1", "error": {"code": -1}}
        )

    proxy, client = _proxy(error_handler)
    with pytest.raises(JsonRpcError):
        await proxy.list_tools(_server(), {}, trace_id="t")
    await client.aclose()

    async def stream_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=ChunkStream([b"data: {}\n\n"]),
        )

    proxy, client = _proxy(stream_handler)
    with pytest.raises(JsonRpcError):
        await proxy.list_tools(_server(), {}, trace_id="t")
    await client.aclose()