"""Notification preferences and per-uid task-event fan-out (US-026, Q-013)."""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.auth.jwt import issue_token
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import (
    FixedClock,
    headers_for,
    make_settings,
    seed_task,
    seed_tenant,
)
from tidal.statemachine import TaskState

SETTINGS = make_settings()


def auth(uid: str, tenant_id: str, role: str = "employee") -> dict[str, str]:
    return headers_for(SETTINGS, FixedClock(), uid, tenant_id, role)


def service_auth(clock) -> dict[str, str]:
    token, _ = issue_token(
        SETTINGS,
        uid="service:distributor",
        tenant_id="platform",
        role="platform-admin",
        now=clock.now(),
        service="distributor",
    )
    return {"Authorization": f"Bearer {token}"}


class FakeNotifier:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[tuple[str, str, dict]] = []

    async def notify(self, uid: str, event: str, payload: dict) -> None:
        if self.fail:
            raise RuntimeError("notifier down")
        self.calls.append((uid, event, dict(payload)))


@asynccontextmanager
async def make_client(clock, notifier=None, settings=SETTINGS):
    bundle = memory_bundle(clock=clock.now)
    app = create_app(settings, bundle, notifier=notifier)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        yield bundle, client


async def test_default_preferences(client, clock):
    notifier = FakeNotifier()
    async with make_client(clock, notifier) as (_bundle, client):
        response = await client.get(
            "/api/v1/notifications/preferences", headers=auth("emp1", "t1")
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["uid"] == "emp1"
        assert data["channels"] == ["inapp"]
        assert "task.failed" in data["events"]


async def test_put_preferences_persists_and_audits(clock):
    notifier = FakeNotifier()
    async with make_client(clock, notifier) as (bundle, client):
        response = await client.put(
            "/api/v1/notifications/preferences",
            json={
                "channels": ["email"],
                "events": ["task.failed", "task.cancelled"],
                "email": "emp1@example.com",
            },
            headers=auth("emp1", "t1"),
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["channels"] == ["email"]
        fetched = await client.get(
            "/api/v1/notifications/preferences", headers=auth("emp1", "t1")
        )
        assert fetched.json()["data"]["events"] == ["task.failed", "task.cancelled"]
        entries, _ = await bundle.audits.query(None, 1, 50)
        assert "notification.preferences_updated" in [e.action for e in entries]


async def test_preferences_reject_uid_spoofing(client, clock):
    notifier = FakeNotifier()
    async with make_client(clock, notifier) as (_bundle, client):
        response = await client.put(
            "/api/v1/notifications/preferences",
            json={"uid": "other", "channels": ["inapp"]},
            headers=auth("emp1", "t1"),
        )
        assert response.status_code == 400


@pytest.mark.parametrize(
    "payload",
    [
        {"channels": ["im"], "events": []},
        {"channels": ["email"], "events": []},
        {"channels": ["inapp", "inapp"], "events": []},
    ],
)
async def test_invalid_channel_configuration(client, clock, payload):
    notifier = FakeNotifier()
    async with make_client(clock, notifier) as (_bundle, client):
        response = await client.put(
            "/api/v1/notifications/preferences",
            json=payload,
            headers=auth("emp1", "t1"),
        )
        assert response.status_code == 400


async def test_preferences_are_per_uid(client, clock):
    notifier = FakeNotifier()
    async with make_client(clock, notifier) as (_bundle, client):
        await client.put(
            "/api/v1/notifications/preferences",
            json={"channels": ["inapp"], "events": ["task.failed"]},
            headers=auth("emp1", "t1"),
        )
        other = await client.get(
            "/api/v1/notifications/preferences", headers=auth("emp2", "t2")
        )
        assert other.json()["data"]["uid"] == "emp2"
        assert other.json()["data"]["events"] != ["task.failed"]


async def test_submit_fans_out_to_owner(clock):
    notifier = FakeNotifier()
    async with make_client(clock, notifier) as (bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        response = await client.post(
            "/api/v1/tasks",
            json={
                "task_type": "code_dev",
                "title": "notify me",
                "params": {
                    "repo_url": "https://github.com/example/repo",
                    "instruction": "x",
                },
            },
            headers=auth("emp1", "t1"),
        )
        assert response.status_code == 201
    assert notifier.calls
    uid, event, payload = notifier.calls[0]
    assert uid == "emp1" and event == "task.queued"
    assert payload["task_id"] == response.json()["data"]["id"]
    assert "params" not in payload


async def test_event_filter_skips_unsubscribed(client, clock):
    notifier = FakeNotifier()
    async with make_client(clock, notifier) as (bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        await client.put(
            "/api/v1/notifications/preferences",
            json={"channels": ["inapp"], "events": ["task.cancelled"]},
            headers=auth("emp1", "t1"),
        )
        await client.post(
            "/api/v1/tasks",
            json={
                "task_type": "code_dev",
                "title": "quiet",
                "params": {
                    "repo_url": "https://github.com/example/repo",
                    "instruction": "x",
                },
            },
            headers=auth("emp1", "t1"),
        )
        assert notifier.calls == []
        task = await seed_task(bundle, tenant_id="t1", owner_uid="emp1")
        await client.post(
            f"/api/v1/tasks/{task.id}/cancel", headers=auth("emp1", "t1")
        )
    assert [call[1] for call in notifier.calls] == ["task.cancelled"]


async def test_notifier_failure_does_not_break_submit(clock):
    notifier = FakeNotifier(fail=True)
    async with make_client(clock, notifier) as (bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        response = await client.post(
            "/api/v1/tasks",
            json={
                "task_type": "code_dev",
                "title": "still works",
                "params": {
                    "repo_url": "https://github.com/example/repo",
                    "instruction": "x",
                },
            },
            headers=auth("emp1", "t1"),
        )
        assert response.status_code == 201
        entries, _ = await bundle.audits.query(None, 1, 50)
        assert "notification.failed" in [e.action for e in entries]


async def test_cancel_fans_out_task_cancelled(clock):
    notifier = FakeNotifier()
    async with make_client(clock, notifier) as (bundle, client):
        task = await seed_task(bundle, tenant_id="t1", owner_uid="emp1")
        response = await client.post(
            f"/api/v1/tasks/{task.id}/cancel", headers=auth("emp1", "t1")
        )
        assert response.status_code == 200
    assert notifier.calls[0][1] == "task.cancelled"
    entries, _ = await bundle.audits.query(None, 1, 50)
    assert "notification.dispatched" in [e.action for e in entries]


async def test_internal_task_event_requires_service_token(clock):
    notifier = FakeNotifier()
    async with make_client(clock, notifier) as (bundle, client):
        task = await seed_task(
            bundle,
            tenant_id="t1",
            owner_uid="emp1",
            state=TaskState.SUCCEEDED,
        )
        body = {"task_id": task.id, "to_state": "SUCCEEDED"}
        denied = await client.post(
            "/internal/v1/notifications/task-event",
            json=body,
            headers=auth("emp1", "t1"),
        )
        assert denied.status_code == 403
        allowed = await client.post(
            "/internal/v1/notifications/task-event",
            json=body,
            headers=service_auth(clock),
        )
        assert allowed.status_code == 200
        assert allowed.json()["data"]["event"] == "task.succeeded"
        assert allowed.json()["data"]["delivered"] is True
    assert notifier.calls[0][0] == "emp1"
    assert notifier.calls[0][1] == "task.succeeded"


async def test_internal_notify_endpoint_filters_and_sanitizes(clock):
    notifier = FakeNotifier()
    async with make_client(clock, notifier) as (_bundle, client):
        body = {
            "uid": "emp1",
            "event": "distribution.delivered",
            "payload": {"task_id": "t1", "secret": "must-not-pass"},
        }
        response = await client.post(
            "/internal/v1/notify", json=body, headers=service_auth(clock)
        )
        assert response.status_code == 200
        assert response.json()["data"]["delivered"] is True
    _uid, _event, payload = notifier.calls[0]
    assert "secret" not in payload
    assert payload["task_id"] == "t1"


async def test_internal_notify_respects_event_subscription(clock):
    notifier = FakeNotifier()
    async with make_client(clock, notifier) as (_bundle, client):
        await client.put(
            "/api/v1/notifications/preferences",
            json={"channels": ["inapp"], "events": ["task.failed"]},
            headers=auth("emp1", "t1"),
        )
        response = await client.post(
            "/internal/v1/notify",
            json={"uid": "emp1", "event": "distribution.delivered", "payload": {}},
            headers=service_auth(clock),
        )
        assert response.status_code == 200
        assert response.json()["data"]["delivered"] is False
    assert notifier.calls == []