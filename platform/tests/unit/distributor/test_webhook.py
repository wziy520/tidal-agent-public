"""T9: webhook delivery with SSRF allowlist and HMAC signing."""

from __future__ import annotations

import hashlib
import hmac
import json

import httpx
import pytest

from services.distributor.webhook import WebhookSender
from services.mcpgateway.errors import BlockedDestination
from tidal.errors import UpstreamError


async def public_resolver(host: str, port: int) -> list[str]:
    return ["93.184.216.34"]


async def private_resolver(host: str, port: int) -> list[str]:
    return ["10.0.0.8"]


def sender(**overrides) -> tuple[WebhookSender, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    options = {
        "host_allowlist": ("hooks.example.com",),
        "resolver": public_resolver,
        "transport": httpx.MockTransport(handler),
    }
    options.update(overrides)
    return WebhookSender(**options), seen


@pytest.mark.asyncio
async def test_webhook_posts_json_and_signs_payload():
    webhook, seen = sender()
    await webhook.send(
        url="https://hooks.example.com/hooks/x",
        event="distribution.delivered",
        payload={"task_id": "t-1", "state": "delivered"},
        secret=bytearray(b"signing-key"),
    )
    body = seen[0].content
    expected = "sha256=" + hmac.new(b"signing-key", body, hashlib.sha256).hexdigest()
    assert seen[0].headers["x-tidal-signature"] == expected
    assert json.loads(body) == {
        "event": "distribution.delivered",
        "payload": {"task_id": "t-1", "state": "delivered"},
    }


@pytest.mark.asyncio
async def test_webhook_without_secret_has_no_signature():
    webhook, seen = sender()
    await webhook.send(
        url="https://hooks.example.com/hooks/x", event="e", payload={"a": 1}
    )
    assert "x-tidal-signature" not in seen[0].headers


@pytest.mark.asyncio
async def test_webhook_blocks_non_allowlisted_host_before_request():
    webhook, seen = sender()
    with pytest.raises(BlockedDestination):
        await webhook.send(url="https://evil.example.org/h", event="e", payload={})
    assert seen == []


@pytest.mark.asyncio
async def test_webhook_blocks_private_addresses():
    webhook, seen = sender(resolver=private_resolver)
    with pytest.raises(BlockedDestination):
        await webhook.send(
            url="https://hooks.example.com/hooks/x", event="e", payload={}
        )
    assert seen == []


@pytest.mark.asyncio
async def test_webhook_rejects_http_unless_enabled():
    webhook, seen = sender()
    with pytest.raises(BlockedDestination):
        await webhook.send(url="http://hooks.example.com/h", event="e", payload={})
    assert seen == []

    allowed, seen2 = sender(allow_http=True)
    await allowed.send(url="http://hooks.example.com/h", event="e", payload={})
    assert len(seen2) == 1


@pytest.mark.asyncio
async def test_webhook_upstream_error_is_sanitized():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="secret upstream body")

    webhook = WebhookSender(
        host_allowlist=("hooks.example.com",),
        resolver=public_resolver,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(UpstreamError) as info:
        await webhook.send(
            url="https://hooks.example.com/hooks/x", event="e", payload={}
        )
    assert "secret upstream body" not in str(info.value)


@pytest.mark.asyncio
async def test_webhook_transport_failure_is_upstream_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    webhook = WebhookSender(
        host_allowlist=("hooks.example.com",),
        resolver=public_resolver,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(UpstreamError):
        await webhook.send(
            url="https://hooks.example.com/hooks/x", event="e", payload={}
        )