"""Channel adapters: in-app, IM webhook (SSRF) and email."""

from __future__ import annotations

import json

import httpx
import pytest

from services.mcpgateway.errors import BlockedDestination
from services.notifier.channels import (
    EmailChannel,
    ImWebhookChannel,
    InAppChannel,
    MemoryInAppStore,
)
from tidal.distribution import NotificationPreference
from tidal.errors import UpstreamError


async def public_resolver(host: str, port: int) -> list[str]:
    return ["93.184.216.34"]


async def private_resolver(host: str, port: int) -> list[str]:
    return ["127.0.0.1"]


class FakeEmailSender:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    async def send(self, to: str, subject: str, body: str) -> None:
        self.sent.append((to, subject, body))


def pref(**overrides) -> NotificationPreference:
    data = {
        "uid": "u-1",
        "channels": ["inapp"],
    }
    data.update(overrides)
    return NotificationPreference(**data)


@pytest.mark.asyncio
async def test_inapp_channel_appends_durable_notification():
    store = MemoryInAppStore()
    await InAppChannel(store).send("u-1", "task.succeeded", {"task_id": "t"}, pref())
    items = await store.list("u-1")
    assert len(items) == 1
    assert items[0].uid == "u-1"
    assert items[0].event == "task.succeeded"
    assert items[0].payload == {"task_id": "t"}


@pytest.mark.asyncio
async def test_inapp_store_is_uid_scoped():
    store = MemoryInAppStore()
    channel = InAppChannel(store)
    await channel.send("u-1", "e", {}, pref())
    await channel.send("u-2", "e", {}, pref())
    assert [item.uid for item in await store.list("u-1")] == ["u-1"]
    assert len(await store.list()) == 2


@pytest.mark.asyncio
async def test_im_webhook_posts_payload():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    channel = ImWebhookChannel(
        host_allowlist=("hooks.example.com",),
        resolver=public_resolver,
        transport=httpx.MockTransport(handler),
    )
    user = pref(
        channels=["im"], im_webhook="https://hooks.example.com/incoming"
    )
    await channel.send("u-1", "distribution.delivered", {"task_id": "t"}, user)
    assert json.loads(seen[0].content) == {
        "event": "distribution.delivered",
        "payload": {"task_id": "t"},
    }


@pytest.mark.asyncio
async def test_im_webhook_blocks_non_allowlisted_and_private():
    channel = ImWebhookChannel(
        host_allowlist=("hooks.example.com",),
        resolver=public_resolver,
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
    )
    with pytest.raises(BlockedDestination):
        await channel.send(
            "u-1",
            "e",
            {},
            pref(channels=["im"], im_webhook="https://evil.example.org/x"),
        )
    private = ImWebhookChannel(
        host_allowlist=("hooks.example.com",),
        resolver=private_resolver,
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
    )
    with pytest.raises(BlockedDestination):
        await private.send(
            "u-1",
            "e",
            {},
            pref(channels=["im"], im_webhook="https://hooks.example.com/x"),
        )


@pytest.mark.asyncio
async def test_im_webhook_rejects_http_and_upstream_failures():
    channel = ImWebhookChannel(
        host_allowlist=("hooks.example.com",),
        resolver=public_resolver,
        transport=httpx.MockTransport(lambda request: httpx.Response(500)),
    )
    with pytest.raises(BlockedDestination):
        await channel.send(
            "u-1",
            "e",
            {},
            pref(channels=["im"], im_webhook="http://hooks.example.com/x"),
        )
    with pytest.raises(UpstreamError):
        await channel.send(
            "u-1",
            "e",
            {},
            pref(channels=["im"], im_webhook="https://hooks.example.com/x"),
        )


@pytest.mark.asyncio
async def test_email_channel_uses_sender():
    sender = FakeEmailSender()
    user = pref(channels=["email"], email="user@example.com")
    await EmailChannel(sender).send("u-1", "task.succeeded", {"task_id": "t"}, user)
    to, subject, body = sender.sent[0]
    assert to == "user@example.com"
    assert "task.succeeded" in subject
    assert "t" in body