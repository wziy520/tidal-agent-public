"""T-10: Idempotency-Key replay, conflict, tenancy and concurrency."""

from __future__ import annotations

import asyncio

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import (
    code_dev_payload,
    headers_for,
    make_settings,
    seed_tenant,
)

KEY = "idem-key-0001"


async def _submit(client, headers, key: str | None = KEY, payload=None):
    merged = dict(headers)
    if key is not None:
        merged["Idempotency-Key"] = key
    return await client.post(
        "/api/v1/tasks", json=payload or code_dev_payload(), headers=merged
    )


async def test_same_key_same_body_replays(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    first = await _submit(client, headers)
    second = await _submit(client, headers)
    assert first.status_code == 201
    assert second.status_code == 200
    assert second.headers["idempotent-replayed"] == "true"
    assert second.json()["data"]["id"] == first.json()["data"]["id"]
    tasks, total = await bundle.tasks.list("t1", None, 1, 10)
    assert total == 1
    assert (await bundle.queue.depth())["__global__"] == 1
    entries, _ = await bundle.audits.query(None, 1, 50)
    actions = [entry.action for entry in entries]
    assert actions.count("task.submitted") == 1
    assert actions.count("task.submit_replayed") == 1


async def test_same_key_different_body_conflicts(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    first = await _submit(client, headers)
    conflict = await _submit(
        client, headers, payload=code_dev_payload(title="different title")
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    original = await bundle.tasks.get(first.json()["data"]["id"])
    assert original.title == "Fix the flaky test"
    entries, _ = await bundle.audits.query(None, 1, 50)
    assert any(entry.action == "task.idempotency_conflict" for entry in entries)


async def test_same_key_different_tenants(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    await seed_tenant(bundle, "t2", "u2")
    first = await _submit(client, auth("u1", "t1"))
    second = await _submit(client, auth("u2", "t2"))
    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["data"]["id"] != second.json()["data"]["id"]


async def test_invalid_key_rejected(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await _submit(client, auth("u1", "t1"), key="short")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_no_key_creates_each_time(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    first = await _submit(client, headers, key=None)
    second = await _submit(client, headers, key=None)
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["data"]["id"] != second.json()["data"]["id"]
    assert (await bundle.tasks.list("t1", None, 1, 10))[1] == 2


async def test_concurrent_same_key_creates_one_task(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    responses = await asyncio.gather(*[_submit(client, headers) for _ in range(5)])
    statuses = [response.status_code for response in responses]
    assert statuses.count(201) == 1
    assert statuses.count(200) == 4
    task_ids = {response.json()["data"]["id"] for response in responses}
    assert len(task_ids) == 1
    tasks, total = await bundle.tasks.list("t1", None, 1, 10)
    assert total == 1
    assert (await bundle.queue.depth())["__global__"] == 1


async def test_idempotency_key_persisted_on_task(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await _submit(client, auth("u1", "t1"))
    task = await bundle.tasks.get(response.json()["data"]["id"])
    assert task.idempotency_key == KEY
    record = await bundle.idempotency.get("t1", KEY)
    assert record is not None and record.task_id == task.id


async def test_replay_precedes_rate_limit_and_quota(clock):
    """Defect 11: a replay must not consume or be rejected by submit quota."""

    settings = make_settings(submit_rate_per_min=1)
    bundle = memory_bundle(clock=clock.now)
    app = create_app(settings, bundle)
    await seed_tenant(bundle, "t1", "u1")
    headers = headers_for(settings, clock, "u1", "t1")
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://t",
    ) as client:
        first = await _submit(client, headers)
        replay = await _submit(client, headers)

    assert first.status_code == 201
    assert replay.status_code == 200
    assert replay.headers["idempotent-replayed"] == "true"
    assert replay.json()["data"]["id"] == first.json()["data"]["id"]


async def test_replay_by_another_owner_forbidden(client, bundle, auth):
    """Defect 11: a same-tenant colleague must not read another user's task."""

    await seed_tenant(bundle, "t1", "u1")
    first = await _submit(client, auth("u1", "t1"))
    response = await _submit(client, auth("u2", "t1"))

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "IDEMPOTENCY_FORBIDDEN"
    assert response.json()["data"] is None
    tasks, total = await bundle.tasks.list("t1", None, 1, 10)
    assert total == 1
    assert tasks[0].id == first.json()["data"]["id"]