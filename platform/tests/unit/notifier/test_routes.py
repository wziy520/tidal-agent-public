"""Notifier internal API: service token, notify and preferences."""

from __future__ import annotations

import httpx
import pytest

from services.notifier.app import create_app
from services.notifier.config import NotifierSettings
from services.notifier.preferences import MemoryPreferenceStore
from services.notifier.service import NotifierService

from .conftest import RecordingMetrics

AUTH = {"Authorization": "Bearer notify-token"}


class FakeDispatcher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []

    async def notify(self, uid: str, event: str, payload: dict) -> bool:
        self.calls.append((uid, event, dict(payload)))
        return True


def make_client(*, token: str = "notify-token"):
    dispatcher = FakeDispatcher()
    store = MemoryPreferenceStore()
    service = NotifierService(dispatcher, store)
    app = create_app(service, NotifierSettings(service_token=token), RecordingMetrics())
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://notifier.test"
    )
    return client, dispatcher, store


@pytest.mark.asyncio
async def test_notify_requires_service_token():
    client, dispatcher, _ = make_client()
    async with client:
        missing = await client.post(
            "/internal/v1/notify", json={"uid": "u-1", "event": "e", "payload": {}}
        )
        wrong = await client.post(
            "/internal/v1/notify",
            json={"uid": "u-1", "event": "e", "payload": {}},
            headers={"Authorization": "Bearer nope"},
        )
    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert dispatcher.calls == []


@pytest.mark.asyncio
async def test_notify_fails_closed_without_configured_token():
    client, _, _ = make_client(token="")
    async with client:
        response = await client.post(
            "/internal/v1/notify",
            json={"uid": "u-1", "event": "e", "payload": {}},
            headers=AUTH,
        )
    assert response.status_code == 503


@pytest.mark.asyncio
async def test_notify_dispatches_and_returns_envelope():
    client, dispatcher, _ = make_client()
    async with client:
        response = await client.post(
            "/internal/v1/notify",
            json={"uid": "u-1", "event": "task.succeeded", "payload": {"task_id": "t"}},
            headers=AUTH,
        )
    assert response.status_code == 200
    assert response.json()["success"] is True
    assert dispatcher.calls == [("u-1", "task.succeeded", {"task_id": "t"})]


@pytest.mark.asyncio
async def test_invalid_notify_body_gets_error_envelope():
    client, _, _ = make_client()
    async with client:
        response = await client.post(
            "/internal/v1/notify", json={"uid": ""}, headers=AUTH
        )
    assert response.status_code == 400
    body = response.json()
    assert body["success"] is False
    assert body["error"]["code"] == "validation_error"


@pytest.mark.asyncio
async def test_preference_get_and_put():
    client, _, store = make_client()
    async with client:
        default = await client.get(
            "/internal/v1/notification-preferences/u-1", headers=AUTH
        )
        put = await client.put(
            "/internal/v1/notification-preferences/u-1",
            headers=AUTH,
            json={"channels": ["inapp"], "events": ["task.*"]},
        )
        fetched = await client.get(
            "/internal/v1/notification-preferences/u-1", headers=AUTH
        )
    assert default.status_code == 200
    assert default.json()["data"]["channels"] == ["inapp"]
    assert put.status_code == 200
    assert fetched.json()["data"]["events"] == ["task.*"]
    assert (await store.get("u-1")).events == ["task.*"]


@pytest.mark.asyncio
async def test_invalid_preference_is_rejected():
    client, _, store = make_client()
    async with client:
        response = await client.put(
            "/internal/v1/notification-preferences/u-1",
            headers=AUTH,
            json={"channels": ["im"]},
        )
    assert response.status_code == 400
    assert await store.get("u-1") is None


@pytest.mark.asyncio
async def test_health_ready_metrics():
    client, _, _ = make_client()
    async with client:
        health = await client.get("/healthz")
        ready = await client.get("/readyz")
        metrics = await client.get("/metrics")
    assert health.json()["status"] == "ok"
    assert ready.status_code == 200
    assert metrics.status_code == 200
    assert "notifier" in metrics.text