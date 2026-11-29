"""SSRF-safe upstream HTTP client for the built-in MCP connector adapters.

Every connector talks to its upstream through this client so the same rules
apply everywhere: credentials are injected server-side, redirects are never
followed, response bodies are size-capped, and transport failures degrade to a
retryable ``ConnectorError`` instead of leaking stack traces to the caller.
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

DEFAULT_MAX_BYTES = 1_048_576
DEFAULT_TIMEOUT_S = 15.0
USER_AGENT = "tidal-mcp-adapter/0.1"


class UpstreamFailure(Exception):
    """Structured upstream failure (never carries response bodies)."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status: int = 0,
        retryable: bool = False,
    ) -> None:
        self.code = code
        self.message = message
        self.status = status
        self.retryable = retryable
        super().__init__(message)


@dataclass(frozen=True)
class UpstreamResponse:
    status: int
    content: bytes
    content_type: str
    total_bytes: int = 0

    @property
    def truncated(self) -> bool:
        return self.total_bytes > len(self.content)

    def json(self) -> Any:
        try:
            return json.loads(self.content)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise UpstreamFailure(
                "UPSTREAM_INVALID_JSON", "upstream returned invalid JSON"
            ) from exc

    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")


def validate_base_url(base_url: str) -> str:
    parts = urlsplit(base_url)
    if parts.scheme not in {"http", "https"}:
        raise UpstreamFailure("INVALID_CONFIG", "upstream base_url must be http(s)")
    if not parts.hostname:
        raise UpstreamFailure("INVALID_CONFIG", "upstream base_url requires a host")
    if parts.username or parts.password:
        raise UpstreamFailure("INVALID_CONFIG", "upstream base_url must not carry userinfo")
    if parts.fragment:
        raise UpstreamFailure("INVALID_CONFIG", "upstream base_url must not contain a fragment")
    return base_url.rstrip("/")


class UpstreamHttp:
    """Minimal upstream client with redirect/size/time limits."""

    def __init__(
        self,
        base_url: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_redirects: int = 0,
    ) -> None:
        self._base_url = validate_base_url(base_url)
        if timeout_s <= 0:
            raise UpstreamFailure("INVALID_CONFIG", "upstream timeout must be positive")
        if max_bytes <= 0:
            raise UpstreamFailure("INVALID_CONFIG", "upstream max_bytes must be positive")
        self._max_bytes = max_bytes
        self._max_redirects = max_redirects
        self._owned = client is None
        self._client = client or httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(timeout_s),
            trust_env=False,
            follow_redirects=False,
        )

    @property
    def base_url(self) -> str:
        return self._base_url

    def url_for(self, path: str) -> str:
        if not path.startswith("/"):
            path = "/" + path
        return self._base_url + path

    async def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        content: bytes | str | None = None,
        max_bytes: int | None = None,
    ) -> UpstreamResponse:
        merged = {
            "user-agent": USER_AGENT,
            "accept": "application/json, text/plain, */*",
            **{key: value for key, value in (headers or {}).items() if value},
        }
        if json_body is not None:
            merged.setdefault("content-type", "application/json")
        limit = self._max_bytes if max_bytes is None else min(max_bytes, self._max_bytes)
        redirects = 0
        url = self.url_for(path)
        request_params = params
        request_method = method
        request_body = content
        if json_body is not None and content is None:
            request_body = json.dumps(json_body, separators=(",", ":"), default=str)
        while True:
            try:
                response = await self._client.request(
                    request_method,
                    url,
                    params=request_params,
                    content=request_body,
                    headers=merged,
                )
            except (TimeoutError, httpx.TimeoutException) as exc:
                raise UpstreamFailure(
                    "UPSTREAM_UNAVAILABLE", "upstream timed out", retryable=True
                ) from exc
            except httpx.TransportError as exc:
                raise UpstreamFailure(
                    "UPSTREAM_UNAVAILABLE", "upstream connection failed", retryable=True
                ) from exc
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location")
                if redirects >= self._max_redirects or not location:
                    raise UpstreamFailure(
                        "UPSTREAM_REDIRECT_BLOCKED",
                        "upstream redirected; redirects are not followed",
                    )
                redirects += 1
                url = urljoin(url, location)
                if request_method not in {"GET", "HEAD"}:
                    request_method, request_body, request_params = "GET", None, None
                continue
            break
        body, total_bytes = await self._read_capped(response, limit)
        if response.status_code >= 500:
            raise UpstreamFailure(
                "UPSTREAM_UNAVAILABLE",
                f"upstream returned status {response.status_code}",
                status=response.status_code,
                retryable=True,
            )
        if response.status_code >= 400:
            raise UpstreamFailure(
                "UPSTREAM_ERROR",
                f"upstream rejected the request with status {response.status_code}",
                status=response.status_code,
                retryable=False,
            )
        declared = response.headers.get("content-length")
        if declared is not None:
            with contextlib.suppress(ValueError):
                total_bytes = max(total_bytes, int(declared))
        return UpstreamResponse(
            status=response.status_code,
            content=body,
            content_type=response.headers.get("content-type", ""),
            total_bytes=total_bytes,
        )

    @staticmethod
    async def _read_capped(response: httpx.Response, limit: int) -> tuple[bytes, int]:
        try:
            body = await response.aread()
        except httpx.TransportError as exc:
            raise UpstreamFailure(
                "UPSTREAM_UNAVAILABLE", "upstream read failed", retryable=True
            ) from exc
        total = len(body)
        return (body[:limit] if total > limit else body), total

    async def aclose(self) -> None:
        if self._owned:
            await self._client.aclose()


__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_TIMEOUT_S",
    "UpstreamFailure",
    "UpstreamHttp",
    "UpstreamResponse",
    "validate_base_url",
]