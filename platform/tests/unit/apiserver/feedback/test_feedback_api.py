"""User metric feedback API (Spec 15 §2): storage, validation, owner isolation."""

from __future__ import annotations

from tests.unit.apiserver.conftest import seed_task, seed_tenant
from tests.unit.apiserver.review.test_review_api import seed_reviewable


async def test_feedback_is_stored_and_listed(client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(bundle, tenant_id="t1", owner_uid="emp1")

    resp = await client.post(
        f"/api/v1/tasks/{task.id}/feedback",
        headers=auth("emp1", "t1"),
        json={
            "time_saved_hours": 1.5,
            "quality_rating": 5,
            "usefulness": 4,
            "suggestions": "add unit tests next time",
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["success"] is True
    data = body["data"]
    assert data["task_id"] == task.id
    assert data["owner_uid"] == "emp1"
    assert data["tenant_id"] == "t1"
    assert data["time_saved_hours"] == 1.5
    assert data["quality_rating"] == 5
    assert data["usefulness"] == 4
    assert data["suggestions"] == "add unit tests next time"
    assert data["created_at"]

    entries, _total = await bundle.audits.query(None, 1, 100)
    assert "feedback.submitted" in [entry.action for entry in entries]

    listed = await client.get(
        f"/api/v1/tasks/{task.id}/feedback", headers=auth("emp1", "t1")
    )
    assert listed.status_code == 200
    payload = listed.json()
    assert payload["meta"] is None
    assert payload["data"]["id"] == data["id"]


async def test_feedback_allows_partial_forms(client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_task(bundle, tenant_id="t1", owner_uid="emp1")
    resp = await client.post(
        f"/api/v1/tasks/{task.id}/feedback",
        headers=auth("emp1", "t1"),
        json={"suggestions": "nice"},
    )
    assert resp.status_code == 201
    assert resp.json()["data"]["quality_rating"] is None


async def test_feedback_validation_rejects_bad_values_and_empty_forms(
    client, bundle, auth
):
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_task(bundle, tenant_id="t1", owner_uid="emp1")

    for payload in (
        {"quality_rating": 6},
        {"usefulness": 0},
        {"time_saved_hours": -1},
        {"suggestions": "  "},
    ):
        resp = await client.post(
            f"/api/v1/tasks/{task.id}/feedback",
            headers=auth("emp1", "t1"),
            json=payload,
        )
        assert resp.status_code == 400, payload
        assert resp.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_feedback_is_owner_isolated(client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    await seed_tenant(bundle, "t2", "emp2")
    task = await seed_task(bundle, tenant_id="t1", owner_uid="emp1")

    post = await client.post(
        f"/api/v1/tasks/{task.id}/feedback",
        headers=auth("emp2", "t2"),
        json={"quality_rating": 5},
    )
    assert post.status_code == 404

    # Tenant admins can see the task in the generic task API but feedback is
    # private to the owner.
    get = await client.get(
        f"/api/v1/tasks/{task.id}/feedback",
        headers=auth("tenant-admin", "t1", role="tenant-admin"),
    )
    assert get.status_code == 404

    missing = await client.post(
        "/api/v1/tasks/nope/feedback",
        headers=auth("emp1", "t1"),
        json={"quality_rating": 5},
    )
    assert missing.status_code == 404


async def test_feedback_get_returns_the_latest_record(
    client, bundle, auth, clock
):
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_task(bundle, tenant_id="t1", owner_uid="emp1")
    empty = await client.get(
        f"/api/v1/tasks/{task.id}/feedback", headers=auth("emp1", "t1")
    )
    assert empty.status_code == 404
    assert empty.json()["error"]["code"] == "NOT_FOUND"

    first = await client.post(
        f"/api/v1/tasks/{task.id}/feedback",
        headers=auth("emp1", "t1"),
        json={"quality_rating": 3},
    )
    clock.advance(seconds=60)
    second = await client.post(
        f"/api/v1/tasks/{task.id}/feedback",
        headers=auth("emp1", "t1"),
        json={"quality_rating": 5, "time_saved_hours": 0.5},
    )
    assert first.status_code == 201 and second.status_code == 201

    listed = await client.get(
        f"/api/v1/tasks/{task.id}/feedback", headers=auth("emp1", "t1")
    )
    body = listed.json()
    assert body["data"]["quality_rating"] == 5
    assert body["data"]["time_saved_hours"] == 0.5