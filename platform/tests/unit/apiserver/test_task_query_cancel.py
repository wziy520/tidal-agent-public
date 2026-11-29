"""T-11: task list/detail/cancel and queue position."""

from __future__ import annotations

from datetime import timedelta

import pytest

from tests.unit.apiserver.conftest import seed_task, seed_tenant
from tidal.statemachine import TaskState


async def test_list_pagination_and_ordering(client, bundle, auth, clock):
    await seed_tenant(bundle, "t1", "u1")
    now = clock.now()
    first = await seed_task(
        bundle, tenant_id="t1", owner_uid="u1", created_at=now - timedelta(minutes=3)
    )
    second = await seed_task(
        bundle, tenant_id="t1", owner_uid="u1", created_at=now - timedelta(minutes=2)
    )
    third = await seed_task(
        bundle, tenant_id="t1", owner_uid="u1", created_at=now - timedelta(minutes=1)
    )
    page_one = await client.get(
        "/api/v1/tasks?page=1&limit=2", headers=auth("u1", "t1")
    )
    body = page_one.json()
    assert body["meta"] == {"total": 3, "page": 1, "limit": 2}
    assert [row["id"] for row in body["data"]] == [third.id, second.id]
    page_two = await client.get(
        "/api/v1/tasks?page=2&limit=2", headers=auth("u1", "t1")
    )
    assert [row["id"] for row in page_two.json()["data"]] == [first.id]


async def test_state_filter(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    queued = await seed_task(bundle, tenant_id="t1", owner_uid="u1")
    await seed_task(
        bundle, tenant_id="t1", owner_uid="u1", state=TaskState.SUCCEEDED
    )
    response = await client.get(
        "/api/v1/tasks?state=QUEUED", headers=auth("u1", "t1")
    )
    assert [row["id"] for row in response.json()["data"]] == [queued.id]
    invalid = await client.get("/api/v1/tasks?state=NOPE", headers=auth("u1", "t1"))
    assert invalid.status_code == 400


async def test_employee_only_sees_own_tasks_in_tenant(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    own = await seed_task(bundle, tenant_id="t1", owner_uid="u1")
    await seed_task(bundle, tenant_id="t1", owner_uid="colleague")
    response = await client.get("/api/v1/tasks", headers=auth("u1", "t1"))
    assert [row["id"] for row in response.json()["data"]] == [own.id]


async def test_detail_contains_queue_position(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    task = await seed_task(bundle, tenant_id="t1", owner_uid="u1")
    response = await client.get(
        f"/api/v1/tasks/{task.id}", headers=auth("u1", "t1")
    )
    assert response.json()["data"]["queue_position"] == 1
    position = await client.get(
        f"/api/v1/queue/position/{task.id}", headers=auth("u1", "t1")
    )
    assert position.json()["data"]["position"] == 1


async def test_queue_position_zero_for_running(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    task = await seed_task(
        bundle, tenant_id="t1", owner_uid="u1", state=TaskState.RUNNING
    )
    response = await client.get(
        f"/api/v1/queue/position/{task.id}", headers=auth("u1", "t1")
    )
    assert response.json()["data"]["position"] == 0
    assert response.json()["data"]["state"] == "RUNNING"


async def test_cancel_queued_task_writes_audit_and_outbox(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    task = await seed_task(bundle, tenant_id="t1", owner_uid="u1")
    response = await client.post(
        f"/api/v1/tasks/{task.id}/cancel",
        json={"reason": "no longer needed"},
        headers=auth("u1", "t1"),
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["state"] == "CANCELLED"
    assert data["already_cancelled"] is False
    assert data["cancelled_at"] is not None
    stored = await bundle.tasks.get(task.id)
    assert stored.state is TaskState.CANCELLED
    entries, _ = await bundle.audits.query(None, 1, 50)
    cancelled = [entry for entry in entries if entry.action == "task.cancelled"]
    assert cancelled[0].payload["from_state"] == "QUEUED"
    assert cancelled[0].payload["reason"] == "no longer needed"
    outbox = await bundle.outbox.entries()
    assert [event.topic for event in outbox] == ["task.cancel_requested"]


@pytest.mark.parametrize(
    "state",
    [TaskState.ADMITTED, TaskState.CHECKPOINTED, TaskState.PREEMPTED],
)
async def test_cancel_job_backed_states_emits_revoke_event(
    client, bundle, auth, state
):
    """D-012 / defect 7: cancel must work and request Job teardown."""

    await seed_tenant(bundle, "t1", "u1")
    task = await seed_task(
        bundle, tenant_id="t1", owner_uid="u1", state=state
    )

    response = await client.post(
        f"/api/v1/tasks/{task.id}/cancel",
        json={"reason": "user abort"},
        headers=auth("u1", "t1"),
    )

    assert response.status_code == 200
    assert response.json()["data"]["state"] == "CANCELLED"
    stored = await bundle.tasks.get(task.id)
    assert stored.state is TaskState.CANCELLED
    assert stored.finished_at is not None

    outbox = await bundle.outbox.entries()
    assert [event.topic for event in outbox] == ["task.cancel_requested"]
    payload = outbox[0].payload
    assert payload["task_id"] == task.id
    assert payload["from_state"] == state.value

    event = bundle.events.events[-1]
    assert event.task_id == task.id
    assert event.from_state is state
    assert event.to_state is TaskState.CANCELLED
    assert event.reason == "user abort"


async def test_cancel_running_task_allowed(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    task = await seed_task(
        bundle, tenant_id="t1", owner_uid="u1", state=TaskState.RUNNING
    )
    response = await client.post(
        f"/api/v1/tasks/{task.id}/cancel", headers=auth("u1", "t1")
    )
    assert response.status_code == 200
    assert response.json()["data"]["state"] == "CANCELLED"


async def test_cancel_terminal_task_conflict(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    task = await seed_task(
        bundle, tenant_id="t1", owner_uid="u1", state=TaskState.SUCCEEDED
    )
    response = await client.post(
        f"/api/v1/tasks/{task.id}/cancel", headers=auth("u1", "t1")
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INVALID_TRANSITION"


async def test_cancel_unknown_task(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await client.post(
        "/api/v1/tasks/missing/cancel", headers=auth("u1", "t1")
    )
    assert response.status_code == 404


async def test_cancel_foreign_task_hidden(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    await seed_tenant(bundle, "t2", "u2")
    foreign = await seed_task(bundle, tenant_id="t2", owner_uid="u2")
    response = await client.post(
        f"/api/v1/tasks/{foreign.id}/cancel", headers=auth("u1", "t1")
    )
    assert response.status_code == 404