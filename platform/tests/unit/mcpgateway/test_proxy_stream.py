"""MCP-T10: upstream relay, timeout, size cap and redirect refusal (RED first)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest

from services.mcpgateway.errors import (
    RESULT_TOO_LARGE,
    UPSTREAM_UNAVAILABLE,
    BlockedDestination,
    JsonRpcError,
)
from services.mcpgateway.proxy import UpstreamProxy
from services.mcpgateway.schemas import McpServer

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
PAYLOAD = {"jsonrpc": "2.0", "id": "1", "method": "tools/call", "params": {"name": "x"}}
HEADERS = {"content-type": "application/json", "X-API-Key": "tenant-secret"}


class ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks, *, delay=None) -> None:
        self.chunks = chunks
        self.delay = delay or 0.0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            if self.delay:
                await asyncio.sleep(self.delay)
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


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


def _proxy(handler, *, settings=None, timeout_s: float = 5.0):
    from services.mcpgateway.config import McpGatewaySettings

    settings = settings or McpGatewaySettings(timeout_s=timeout_s)
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(5.0),
        trust_env=False,
        follow_redirects=False,
    )
    return UpstreamProxy(client, settings), client


@pytest.mark.asyncio
async def test_json_response_is_parsed_and_sized():
    body = {"jsonrpc": "2.0", "id": "1", "result": {"ok": True}}
    raw = json.dumps(body).encode()

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=raw, headers={"content-type": "application/json"})

    proxy, client = _proxy(handler)
    result = await proxy.call(_server(), PAYLOAD, HEADERS)
    assert result.body == body
    assert result.stream is None
    assert result.result_bytes == len(raw)
    await client.aclose()


@pytest.mark.asyncio
async def test_sse_is_relayed_byte_exact_and_closed():
    raw = b'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n'
    stream = ChunkStream([raw[:10], raw[10:60], raw[60:]])

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=stream
        )

    proxy, client = _proxy(handler)
    result = await proxy.call(_server(), PAYLOAD, HEADERS)
    collected = b"".join([chunk async for chunk in result.stream])
    assert collected == raw
    assert stream.closed is True
    await client.aclose()


@pytest.mark.asyncio
async def test_read_timeout_maps_to_upstream_unavailable():
    async def handler(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.3)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": "1", "result": {}})

    proxy, client = _proxy(handler, timeout_s=0.05)
    with pytest.raises(JsonRpcError) as exc:
        await proxy.call(_server(), PAYLOAD, HEADERS)
    assert exc.value.code == UPSTREAM_UNAVAILABLE
    await client.aclose()


@pytest.mark.asyncio
async def test_oversized_json_result_rejected():
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b'{"jsonrpc":"2.0","id":"1","result":"' + b"x" * 5000 + b'"}',
            headers={"content-type": "application/json"},
        )

    proxy, client = _proxy(handler)
    with pytest.raises(JsonRpcError) as exc:
        await proxy.call(_server(max_result_bytes=1024), PAYLOAD, HEADERS)
    assert exc.value.code == RESULT_TOO_LARGE
    await client.aclose()


@pytest.mark.asyncio
async def test_upstream_5xx_never_leaks_body():
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500, json={"error": "internal db password=hunter2"}
        )

    proxy, client = _proxy(handler)
    with pytest.raises(JsonRpcError) as exc:
        await proxy.call(_server(), PAYLOAD, HEADERS)
    assert exc.value.code == UPSTREAM_UNAVAILABLE
    assert "hunter2" not in exc.value.message
    await client.aclose()


@pytest.mark.asyncio
async def test_redirect_is_never_followed():
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://169.254.169.254/"})

    proxy, client = _proxy(handler)
    with pytest.raises(BlockedDestination):
        await proxy.call(_server(), PAYLOAD, HEADERS)
    await client.aclose()


@pytest.mark.asyncio
async def test_invalid_json_upstream_response_maps_to_upstream_error():
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not-json", headers={"content-type": "application/json"})

    proxy, client = _proxy(handler)
    with pytest.raises(JsonRpcError) as exc:
        await proxy.call(_server(), PAYLOAD, HEADERS)
    assert exc.value.code == UPSTREAM_UNAVAILABLE
    await client.aclose()