"""JSON-RPC over streamable HTTP upstream client with strict SSRF-safe I/O.

Redirects are never followed, response bodies are size-capped, upstream error
details never reach the agent, and outbound headers are constructed only from
server-side credentials (inbound sandbox headers are not accepted here).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx

from services.mcpgateway.errors import (
    RESULT_TOO_LARGE,
    UPSTREAM_UNAVAILABLE,
    BlockedDestination,
    JsonRpcError,
)
from services.mcpgateway.schemas import McpServer

USER_AGENT = "tidal-mcp-gateway/0.1"


@dataclass(frozen=True)
class ProxyResult:
    status: int
    body: dict[str, Any] | None = None
    stream: AsyncIterator[bytes] | None = None
    result_bytes: int = 0


def outbound_headers(
    credential_headers: dict[str, str],
    method: str,
    tool_name: str | None = None,
) -> dict[str, str]:
    headers = {
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
        "user-agent": USER_AGENT,
        "Mcp-Method": method,
    }
    if tool_name:
        headers["Mcp-Name"] = tool_name
    headers.update(credential_headers)
    return headers


class UpstreamProxy:
    def __init__(
        self,
        client: httpx.AsyncClient,
        settings,  # noqa: ANN001
        metrics=None,  # noqa: ANN001
        *,
        validator=None,  # noqa: ANN001 - SsrfValidator-compatible
    ) -> None:
        self._client = client
        self._settings = settings
        self._metrics = metrics
        self._validator = validator

    async def call(
        self, server: McpServer, payload: dict[str, Any], headers: dict[str, str]
    ) -> ProxyResult:
        # Every outbound request (tools/call, tools/list and implicit
        # rediscovery) re-validates the destination, closing the TOCTOU gap
        # left by registration-time-only checks.
        if self._validator is not None:
            await self._validator.validate(server.base_url)
        context = self._client.stream(
            "POST",
            server.base_url,
            json=payload,
            headers=headers,
            timeout=httpx.Timeout(
                connect=self._settings.connect_timeout_s,
                read=self._settings.timeout_s,
                write=self._settings.timeout_s,
                pool=self._settings.connect_timeout_s,
            ),
        )
        try:
            response = await asyncio.wait_for(
                context.__aenter__(), timeout=self._settings.timeout_s
            )
        except (TimeoutError, httpx.TimeoutException) as exc:
            await self._close(context)
            raise JsonRpcError(UPSTREAM_UNAVAILABLE, "upstream timed out") from exc
        except httpx.TransportError as exc:
            await self._close(context)
            raise JsonRpcError(UPSTREAM_UNAVAILABLE, "upstream connection failed") from exc

        try:
            status = response.status_code
            if 300 <= status < 400:
                raise BlockedDestination("upstream redirected; redirects are not followed")
            if status >= 500 or status >= 400:
                raise JsonRpcError(UPSTREAM_UNAVAILABLE, "upstream returned an error")
            content_type = response.headers.get("content-type", "")
            if "text/event-stream" in content_type:
                return ProxyResult(status, stream=self._relay(context, response, server))
            if response.is_stream_consumed:
                raw = response.content
                if len(raw) > server.max_result_bytes:
                    raise JsonRpcError(RESULT_TOO_LARGE, "upstream result exceeds limit")
            else:
                raw = await self._read_limited(response, server.max_result_bytes)
        except BaseException:
            await self._close(context)
            raise
        await self._close(context)
        return ProxyResult(status, body=_parse_json(raw), result_bytes=len(raw))

    async def list_tools(
        self, server: McpServer, credential_headers: dict[str, str], *, trace_id: str
    ) -> list[dict[str, Any]]:
        payload = {
            "jsonrpc": "2.0",
            "id": trace_id,
            "method": "tools/list",
            "params": {},
        }
        result = await self.call(
            server, payload, outbound_headers(credential_headers, "tools/list")
        )
        body = result.body
        if result.stream is not None or not isinstance(body, dict) or "error" in body:
            raise JsonRpcError(UPSTREAM_UNAVAILABLE, "tools/list failed")
        tools = (body.get("result") or {}).get("tools")
        if not isinstance(tools, list):
            raise JsonRpcError(UPSTREAM_UNAVAILABLE, "tools/list returned no tools")
        return tools

    async def call_tool(
        self,
        server: McpServer,
        credential_headers: dict[str, str],
        tool_name: str,
        arguments: dict[str, Any],
        *,
        trace_id: str,
    ) -> ProxyResult:
        payload = {
            "jsonrpc": "2.0",
            "id": trace_id,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
        return await self.call(
            server,
            payload,
            outbound_headers(credential_headers, "tools/call", tool_name),
        )

    async def _read_limited(self, response: httpx.Response, limit: int) -> bytes:
        chunks: list[bytes] = []
        total = 0
        iterator = response.aiter_raw()
        while True:
            try:
                chunk = await asyncio.wait_for(
                    iterator.__anext__(), timeout=self._settings.timeout_s
                )
            except StopAsyncIteration:
                break
            except (TimeoutError, httpx.TimeoutException) as exc:
                raise JsonRpcError(UPSTREAM_UNAVAILABLE, "upstream timed out") from exc
            except httpx.TransportError as exc:
                raise JsonRpcError(UPSTREAM_UNAVAILABLE, "upstream read failed") from exc
            total += len(chunk)
            if total > limit:
                raise JsonRpcError(RESULT_TOO_LARGE, "upstream result exceeds limit")
            chunks.append(chunk)
        return b"".join(chunks)

    async def _relay(
        self, context, response: httpx.Response, server: McpServer
    ) -> AsyncIterator[bytes]:
        total = 0
        try:
            iterator = response.aiter_raw()
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        iterator.__anext__(), timeout=self._settings.timeout_s
                    )
                except StopAsyncIteration:
                    break
                except (TimeoutError, httpx.TimeoutException) as exc:
                    raise JsonRpcError(UPSTREAM_UNAVAILABLE, "upstream timed out") from exc
                except httpx.TransportError as exc:
                    raise JsonRpcError(UPSTREAM_UNAVAILABLE, "upstream stream failed") from exc
                total += len(chunk)
                if total > server.max_result_bytes:
                    raise JsonRpcError(RESULT_TOO_LARGE, "upstream result exceeds limit")
                yield chunk
        finally:
            await self._close(context)

    @staticmethod
    async def _close(context) -> None:  # noqa: ANN001
        try:
            await context.__aexit__(None, None, None)
        except Exception:  # noqa: BLE001 - closing must never mask the real error
            return


def _parse_json(raw: bytes) -> dict[str, Any]:
    try:
        body = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise JsonRpcError(UPSTREAM_UNAVAILABLE, "upstream returned invalid JSON") from exc
    if not isinstance(body, dict):
        raise JsonRpcError(UPSTREAM_UNAVAILABLE, "upstream returned a non-object response")
    return body