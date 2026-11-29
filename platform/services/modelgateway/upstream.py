"""httpx plumbing for upstream OpenAI-compatible endpoints.

No retry logic lives here: this module only builds URLs/headers and performs a
single request so failover policy stays testable in ``proxy.py``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import httpx

from services.modelgateway.schemas import EndpointConfig

CHAT_PATH = "/chat/completions"


def upstream_url(endpoint: EndpointConfig) -> str:
    return f"{endpoint.base_url.rstrip('/')}{CHAT_PATH}"


def endpoint_headers(endpoint: EndpointConfig, *, stream: bool) -> dict[str, str]:
    """Build upstream headers; inbound sandbox credentials are never reused."""

    headers: dict[str, str] = {
        "content-type": "application/json",
        "accept": "text/event-stream" if stream else "application/json",
    }
    if endpoint.api_key_env:
        secret = os.environ.get(endpoint.api_key_env, "")
        if secret:
            headers["authorization"] = f"Bearer {secret}"
    headers.update(endpoint.headers)
    return headers


def request_timeout(settings, *, read_s: float | None = None) -> httpx.Timeout:
    read = settings.total_timeout_s if read_s is None else read_s
    return httpx.Timeout(
        connect=min(settings.connect_timeout_s, settings.total_timeout_s),
        read=read,
        write=settings.total_timeout_s,
        pool=settings.connect_timeout_s,
    )


@dataclass
class StreamSession:
    endpoint: EndpointConfig
    response: httpx.Response
    close: Any  # async callable
    latency_s: float = 0.0

    async def aclose(self) -> None:
        await self.close()


class UpstreamClient:
    def __init__(self, client: httpx.AsyncClient, settings) -> None:  # noqa: ANN001
        self._client = client
        self._settings = settings

    async def post(
        self,
        endpoint: EndpointConfig,
        payload: dict[str, Any],
        headers: dict[str, str],
        *,
        timeout_s: float,
    ) -> httpx.Response:
        return await self._client.post(
            upstream_url(endpoint),
            json=payload,
            headers=headers,
            timeout=request_timeout(self._settings, read_s=timeout_s),
        )

    def stream(
        self,
        endpoint: EndpointConfig,
        payload: dict[str, Any],
        headers: dict[str, str],
    ):
        return self._client.stream(
            "POST",
            upstream_url(endpoint),
            json=payload,
            headers=headers,
            timeout=request_timeout(self._settings, read_s=endpoint.stream_idle_timeout_s),
        )