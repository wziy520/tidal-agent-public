"""MCP gateway JSON-RPC proxy; the sandbox never holds provider credentials."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable
from typing import Any

import httpx

from tidal_runtime.errors import FatalError, RetryableError


def _valid_identifier(value: str) -> bool:
    return bool(value) and all(
        char.isalnum() or char in "._-" for char in value
    )


class MCPClient:
    def __init__(
        self,
        base_url: str,
        token_provider: Callable[[], str | None],
        *,
        allowed_tools: Iterable[str] | None = None,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 60.0,
    ) -> None:
        if not base_url.startswith(("http://", "https://")):
            raise FatalError("invalid_mcp_gateway_url")
        self._base_url = base_url.rstrip("/")
        self._token_provider = token_provider
        self._allowed_tools = (
            None if allowed_tools is None else frozenset(allowed_tools)
        )
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout_s)

    def _headers(self) -> dict[str, str]:
        token = self._token_provider()
        return {"Authorization": f"Bearer {token}"} if token else {}

    def _check_tool(self, server: str, tool: str) -> None:
        if not _valid_identifier(server) or not _valid_identifier(tool):
            raise FatalError("mcp_invalid_tool")
        if self._allowed_tools is not None and tool not in self._allowed_tools:
            raise FatalError(f"mcp_tool_not_allowed: {tool}")

    async def call(
        self, server: str, tool: str, arguments: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        self._check_tool(server, tool)
        request = {
            "jsonrpc": "2.0",
            "id": uuid.uuid4().hex,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments or {}},
        }
        try:
            response = await self._client.post(
                f"{self._base_url}/mcp/{server}",
                json=request,
                headers=self._headers(),
            )
        except httpx.HTTPError as exc:
            raise RetryableError(f"mcp_transport: {exc}") from exc
        if response.status_code == 429 or response.status_code >= 500:
            raise RetryableError(f"mcp_status_{response.status_code}")
        if response.status_code >= 300:
            raise FatalError(f"mcp_status_{response.status_code}")
        payload = response.json()
        if "error" in payload:
            code = int(payload["error"].get("code", 0))
            if code == -32602:
                raise FatalError("mcp_invalid_params")
            raise RetryableError(f"mcp_error_{code}")
        result = payload.get("result", {})
        if not isinstance(result, dict):
            raise RetryableError("mcp_malformed_response")
        return result

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()