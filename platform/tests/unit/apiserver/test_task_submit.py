"""T-09/T-12: submit main path, transactionality and soft quota."""

from __future__ import annotations

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import (
    code_dev_payload,
    headers_for,
    make_settings,
    seed_tenant,
    seed_usage,
)


async def _submit(client, headers, **overrides):
    return await client.post(
        "/api/v1/tasks", json=code_dev_payload(**overrides), headers=headers
    )


async def test_submit_creates_queued_task(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await _submit(client, auth("u1", "t1"))
    assert response.status_code == 201
    task = response.json()["data"]
    assert task["state"] == "QUEUED"
    assert task["tenant_id"] == "t1"
    assert task["owner_uid"] == "u1"
    assert task["queue_position"] == 1
    assert task["queued_at"] is not None
    assert await bundle.queue.position(task["id"]) == 1
    depth = await bundle.queue.depth()
    assert depth["__global__"] == 1


async def test_submit_writes_audit_and_outbox(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await _submit(client, auth("u1", "t1"))
    task_id = response.json()["data"]["id"]
    entries, _ = await bundle.audits.query(None, 1, 50)
    submitted = [entry for entry in entries if entry.action == "task.submitted"]
    assert len(submitted) == 1
    assert submitted[0].payload["task_id"] == task_id
    outbox = await bundle.outbox.entries()
    assert [event.topic for event in outbox] == ["task.submitted"]
    assert outbox[0].payload["state"] == "QUEUED"
    assert bundle.events.events[-1].to_state.value == "QUEUED"


async def test_submit_rejects_forged_server_fields(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    payload = code_dev_payload(id="forged", state="RUNNING", owner_uid="someone")
    response = await client.post(
        "/api/v1/tasks", json=payload, headers=auth("u1", "t1")
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_submit_rolls_back_on_audit_failure(client, bundle, auth, monkeypatch):
    await seed_tenant(bundle, "t1", "u1")

    async def broken_append(entry):
        raise RuntimeError("audit store unavailable")

    monkeypatch.setattr(bundle.audits, "append", broken_append)
    response = await client.post(
        "/api/v1/tasks",
        json=code_dev_payload(),
        headers={**auth("u1", "t1"), "Idempotency-Key": "rollback-key-1"},
    )
    assert response.status_code == 500
    tasks, total = await bundle.tasks.list("t1", None, 1, 10)
    assert total == 0 and tasks == []
    assert (await bundle.queue.depth())["__global__"] == 0
    assert await bundle.idempotency.get("t1", "rollback-key-1") is None
    assert (await bundle.audits.query(None, 1, 10))[1] == 0


async def test_detail_matches_submit_response(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    created = (await _submit(client, auth("u1", "t1"))).json()["data"]
    detail = await client.get(
        f"/api/v1/tasks/{created['id']}", headers=auth("u1", "t1")
    )
    assert detail.status_code == 200
    assert detail.json()["data"]["id"] == created["id"]
    assert detail.json()["data"]["params"] == created["params"]


async def test_soft_cpu_quota_lowers_priority_not_rejects(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    await seed_usage(bundle, "t1", cpu_seconds=200 * 3600)
    response = await _submit(client, auth("u1", "t1"), priority=70)
    assert response.status_code == 201
    assert response.headers["x-tidal-quota-state"] == "soft_exceeded"
    assert response.json()["data"]["priority"] == 60
    entries, _ = await bundle.audits.query(None, 1, 50)
    soft = [entry for entry in entries if entry.action == "quota.soft_exceeded"]
    assert soft and soft[0].payload["metric"] == "daily_cpu_hours"


async def test_soft_token_quota(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    await seed_usage(bundle, "t1", tokens=20_000_000)
    response = await _submit(client, auth("u1", "t1"), priority=5)
    assert response.status_code == 201
    assert response.headers["x-tidal-quota-state"] == "soft_exceeded"
    assert response.json()["data"]["priority"] == 0


async def test_max_attempts_from_settings(clock):
    settings = make_settings(max_attempts=5)
    bundle = memory_bundle(clock=clock.now)
    app = create_app(settings, bundle)
    await seed_tenant(bundle, "t1", "u1")
    headers = headers_for(settings, clock, "u1", "t1")
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://t",
    ) as client:
        response = await client.post(
            "/api/v1/tasks", json=code_dev_payload(), headers=headers
        )
    assert response.json()["data"]["max_attempts"] == 5


async def test_submit_unknown_tenant_for_platform_admin(client, bundle, auth):
    headers = auth("root", "tadmin", role="platform-admin")
    response = await client.post(
        "/api/v1/tasks",
        json=code_dev_payload(),
        headers={**headers, "X-Tenant-Id": "missing"},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"