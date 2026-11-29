"""Webhook delivery with SSRF allowlist and optional HMAC signing."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import httpx

from services.mcpgateway.ssrf import Resolver, SsrfValidator
from tidal.errors import UpstreamError, ValidationError


class WebhookSender:
    def __init__(
        self,
        *,
        host_allowlist: tuple[str, ...] = (),
        allow_http: bool = False,
        resolver: Resolver | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 10.0,
        require_allowlist: bool = True,
    ) -> None:
        self._validator = SsrfValidator(
            host_allowlist=tuple(host_allowlist),
            require_allowlist=require_allowlist,
            allow_http=allow_http,
            resolver=resolver,
        )
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            transport=transport,
            timeout=timeout_s,
            # SSRF decisions are made on the validated URL; an environment
            # proxy or redirect would re-resolve and bypass them.
            trust_env=False,
            follow_redirects=False,
        )

    async def send(
        self,
        *,
        url: str,
        event: str,
        payload: dict[str, Any],
        secret: Any = None,
    ) -> None:
        await self._validator.validate(url)
        body = _body(event, payload)
        headers = {"content-type": "application/json"}
        if secret is not None:
            digest = hmac.new(_secret(secret), body, hashlib.sha256).hexdigest()
            headers["X-Tidal-Signature"] = f"sha256={digest}"
        try:
            response = await self._client.post(url, content=body, headers=headers)
        except httpx.HTTPError as exc:
            raise UpstreamError("webhook delivery failed") from exc
        if response.status_code >= 300:
            raise UpstreamError(
                f"webhook delivery failed with status {response.status_code}"
            )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def _body(event: str, payload: dict[str, Any]) -> bytes:
    try:
        return json.dumps(
            {"event": event, "payload": payload},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode()
    except (TypeError, ValueError) as exc:
        raise ValidationError("webhook payload is not JSON serialisable") from exc


def _secret(secret: Any) -> bytes:
    if not isinstance(secret, (bytes, bytearray)):
        raise ValidationError("webhook signing secret must be bytes")
    return bytes(secret)
