"""Adoption, value and showback metrics (Spec 15 §3)."""

from __future__ import annotations

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from tests.unit.apiserver.conftest import (
    make_settings,
    seed_task,
    seed_tenant,
)
from tests.unit.apiserver.review.test_review_api import seed_reviewable
from tidal.models import TaskType

PERIOD = "2026-11"


async def _decide(
    client, bundle, auth, task, action: str, *, uid: str = "emp1", tenant: str = "t1"
):
    if action == "adopt":
        return await client.post(
            f"/api/v1/review/{task.id}/adopt", headers=auth(uid, tenant)
        )
    return await client.post(
        f"/api/v1/review/{task.id}/reject",
        headers=auth(uid, tenant),
        json={"feedback": "no", "rerun": False},
    )


async def test_adoption_rate_counts_adopted_over_decided(client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    tasks = [
        await seed_reviewable(bundle, tenant_id="t1", owner_uid="emp1")
        for _ in range(4)
    ]
    for task in tasks[:2]:
        assert (await _decide(client, bundle, auth, task, "adopt")).status_code == 200
    assert (
        await _decide(client, bundle, auth, tasks[2], "reject")
    ).status_code == 200
    # Materialise the fourth card as pending.
    queue = await client.get(
        "/api/v1/review/queue", headers=auth("emp1", "t1")
    )
    assert queue.json()["meta"]["total"] == 1

    resp = await client.get(
        f"/api/v1/metrics/adoption?period={PERIOD}", headers=auth("emp1", "t1")
    )
    assert resp.status_code == 200
    body = resp.json()
    data = body["data"]
    assert data["period"] == PERIOD
    assert data["adopted"] == 2
    assert data["rejected"] == 1
    assert data["pending"] == 1
    assert data["decided"] == 3
    assert data["adoption_rate"] == 0.6667
    # North star (Q3): approvals over everything delivered, so un-reviewed
    # artifacts cannot make the rate look perfect.
    assert data["delivered"] == 4
    assert data["delivery_adoption_rate"] == 0.5
    assert data["trend"] == [
        {
            "date": "2026-11-20",
            "adoption_rate": 0.6667,
            "adopted": 2,
            "rejected": 1,
        }
    ]


async def test_adoption_rate_is_zero_without_decisions(client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    resp = await client.get(
        f"/api/v1/metrics/adoption?period={PERIOD}", headers=auth("emp1", "t1")
    )
    assert resp.json()["data"]["adoption_rate"] == 0.0
    assert resp.json()["data"]["trend"] == []


async def test_metrics_scope_by_role(client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    await seed_tenant(bundle, "t2", "emp2")
    own = await seed_reviewable(bundle, tenant_id="t1", owner_uid="emp1")
    other = await seed_reviewable(bundle, tenant_id="t2", owner_uid="emp2")
    assert (await _decide(client, bundle, auth, own, "adopt")).status_code == 200
    assert (
        await _decide(client, bundle, auth, other, "adopt", uid="emp2", tenant="t2")
    ).status_code == 200

    # Employee sees only their own decisions.
    emp = await client.get(
        f"/api/v1/metrics/adoption?period={PERIOD}", headers=auth("emp1", "t1")
    )
    assert emp.json()["data"]["adopted"] == 1

    # Tenant admin sees the whole tenant.
    admin = await client.get(
        f"/api/v1/metrics/adoption?period={PERIOD}",
        headers=auth("admin1", "t1", role="tenant-admin"),
    )
    assert admin.json()["data"]["adopted"] == 1

    # Cross-tenant query is forbidden for an employee.
    forbidden = await client.get(
        f"/api/v1/metrics/adoption?period={PERIOD}&tenant=t2",
        headers=auth("emp1", "t1"),
    )
    assert forbidden.status_code == 403

    # Platform admin sees everything unless filtered.
    platform = await client.get(
        f"/api/v1/metrics/adoption?period={PERIOD}",
        headers=auth("root", "platform", role="platform-admin"),
    )
    assert platform.json()["data"]["adopted"] == 2
    filtered = await client.get(
        f"/api/v1/metrics/adoption?period={PERIOD}&tenant=t2",
        headers=auth("root", "platform", role="platform-admin"),
    )
    assert filtered.json()["data"]["adopted"] == 1


async def test_value_uses_coefficients_and_feedback_calibration(
    client, bundle, auth
):
    await seed_tenant(bundle, "t1", "emp1")
    review_task = await seed_reviewable(
        bundle, tenant_id="t1", owner_uid="emp1", task_type=TaskType.REVIEW
    )
    await seed_reviewable(
        bundle, tenant_id="t1", owner_uid="emp1", task_type=TaskType.DOC
    )
    await seed_reviewable(
        bundle, tenant_id="t1", owner_uid="emp1", task_type=TaskType.CODE_EVAL
    )
    # A queued task must not count as delivered value.
    await seed_task(
        bundle, tenant_id="t1", owner_uid="emp1", task_type=TaskType.REVIEW
    )

    feedback = await client.post(
        f"/api/v1/tasks/{review_task.id}/feedback",
        headers=auth("emp1", "t1"),
        json={
            "time_saved_hours": 2.0,
            "quality_rating": 4,
            "usefulness": 4,
        },
    )
    assert feedback.status_code == 201

    resp = await client.get(
        f"/api/v1/metrics/value?period={PERIOD}", headers=auth("emp1", "t1")
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["task_count"] == 3
    assert data["succeeded_count"] == 3
    assert data["feedback_tasks"] == 1
    assert data["coefficient_hours"] == 1.3
    assert data["feedback_hours"] == 2.0
    assert data["hours_saved"] == 3.3
    assert data["time_saved_hours"] == 3.3
    # Nothing was adopted, so delivered candidate hours are not counted as
    # realised value (Q3).
    assert data["adopted_task_count"] == 0
    assert data["adopted_hours_saved"] == 0.0
    assert data["candidate_hours_saved"] == 3.3
    assert data["feedback_count"] == 1
    assert data["quality_avg"] == 4.0
    assert data["usefulness_avg"] == 4.0
    by_type = {row["task_type"]: row for row in data["by_task_type"]}
    assert by_type["review"]["hours_saved"] == 2.0
    assert by_type["doc"]["hours_saved"] == 0.3
    assert by_type["code_eval"]["hours_saved"] == 1.0


async def test_value_counts_only_adopted_artifacts_as_realised_hours(
    client, bundle, auth
):
    """Q3: rejected/unreviewed work must not inflate saved hours."""

    await seed_tenant(bundle, "t1", "emp1")
    adopted = await seed_reviewable(
        bundle, tenant_id="t1", owner_uid="emp1", task_type=TaskType.REVIEW
    )
    await seed_reviewable(
        bundle, tenant_id="t1", owner_uid="emp1", task_type=TaskType.DOC
    )
    assert (
        await _decide(client, bundle, auth, adopted, "adopt")
    ).status_code == 200

    data = (
        await client.get(
            f"/api/v1/metrics/value?period={PERIOD}",
            headers=auth("emp1", "t1"),
        )
    ).json()["data"]
    assert data["task_count"] == 2
    assert data["adopted_task_count"] == 1
    assert data["candidate_hours_saved"] == 0.8
    assert data["adopted_hours_saved"] == 0.5


async def test_value_coefficients_are_configurable(clock, bundle):
    settings = make_settings(
        value_hours_by_task_type={
            "review": 2.5,
            "code_dev": 1.0,
            "code_eval": 1.0,
            "doc": 0.3,
            "data": 0.3,
        }
    )
    app = create_app(settings, bundle)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        from tests.unit.apiserver.conftest import headers_for

        await seed_tenant(bundle, "t1", "emp1")
        await seed_reviewable(
            bundle, tenant_id="t1", owner_uid="emp1", task_type=TaskType.REVIEW
        )
        resp = await client.get(
            f"/api/v1/metrics/value?period={PERIOD}",
            headers=headers_for(settings, clock, "emp1", "t1"),
        )
        assert resp.json()["data"]["hours_saved"] == 2.5


async def test_showback_groups_by_department_and_tenant(client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    await seed_tenant(bundle, "t2", "emp2")
    await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        task_type=TaskType.DOC,
        org_unit_id="dept-a",
    )
    await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        task_type=TaskType.CODE_EVAL,
        org_unit_id="dept-a",
    )
    await seed_reviewable(
        bundle,
        tenant_id="t2",
        owner_uid="emp2",
        task_type=TaskType.REVIEW,
        org_unit_id="dept-b",
    )

    admin = await client.get(
        f"/api/v1/metrics/showback?period={PERIOD}",
        headers=auth("admin1", "t1", role="tenant-admin"),
    )
    assert admin.status_code == 200
    rows = admin.json()["data"]["rows"]
    assert len(rows) == 1
    assert rows[0]["tenant_id"] == "t1"
    assert rows[0]["org_unit_id"] == "dept-a"
    assert rows[0]["task_count"] == 2
    assert rows[0]["hours_saved"] == 1.3
    assert admin.json()["data"]["totals"]["task_count"] == 2
    departments = admin.json()["data"]["departments"]
    assert departments == [
        {
            "department": "dept-a",
            "tenant_count": 1,
            "task_count": 2,
            "adopted": 0,
            "adoption_rate": 0.0,
            "time_saved_hours": 1.3,
            "quality_avg": 0.0,
        }
    ]
    assert admin.json()["data"]["trend"] == []

    platform = await client.get(
        f"/api/v1/metrics/showback?period={PERIOD}",
        headers=auth("root", "platform", role="platform-admin"),
    )
    assert len(platform.json()["data"]["rows"]) == 2
    departments = platform.json()["data"]["departments"]
    assert len(departments) == 2
    # Console contract: departments rank by hours saved (descending).
    assert departments[0]["department"] == "dept-a"
    assert departments[0]["time_saved_hours"] >= departments[1]["time_saved_hours"]

    forbidden = await client.get(
        f"/api/v1/metrics/showback?period={PERIOD}", headers=auth("emp1", "t1")
    )
    assert forbidden.status_code == 403


async def test_metrics_reject_malformed_period(client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    resp = await client.get(
        "/api/v1/metrics/adoption?period=2026-13", headers=auth("emp1", "t1")
    )
    assert resp.status_code == 400
    assert resp.json()["success"] is False