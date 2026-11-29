"""Review workbench read APIs: owner isolation, risk ordering, detail (Spec 15 §1).

Written test-first (RED before the review router/service landed).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from tests.unit.apiserver.conftest import seed_task, seed_tenant
from tidal.models import Task, TaskType
from tidal.org import DataLevel
from tidal.statemachine import TaskState


async def seed_reviewable(
    bundle,
    *,
    tenant_id: str,
    owner_uid: str,
    task_id: str | None = None,
    task_type: TaskType = TaskType.REVIEW,
    risk: str | None = None,
    result_uri: bool = True,
    params: dict[str, Any] | None = None,
    cache: dict[str, Any] | None = None,
    created_at: datetime | None = None,
    org_unit_id: str | None = None,
    clearance: str = "L2",
    reviewer_uid: str | None = None,
    data_level: DataLevel = DataLevel.L2,
) -> Task:
    """Persist a SUCCEEDED task with (optionally) a produced artifact."""

    tid = task_id or uuid.uuid4().hex
    now = bundle.clock()
    created = created_at or now
    merged: dict[str, Any] = {
        "instruction": "review the change",
        "diff_summary": "2 files changed, 10 insertions(+), 3 deletions(-)",
    }
    if risk is not None:
        merged["risk_level"] = risk
    if params:
        merged.update(params)
    task = Task(
        id=tid,
        tenant_id=tenant_id,
        owner_uid=owner_uid,
        task_type=task_type,
        title=f"task {tid}",
        params=merged,
        state=TaskState.SUCCEEDED,
        created_at=created,
        updated_at=created,
        queued_at=created,
        started_at=created,
        finished_at=created,
        result_uri=(
            f"s3://tidal-artifacts/{tenant_id}/{tid}/review.md"
            if result_uri
            else None
        ),
        org_unit_id=org_unit_id,
        clearance=clearance,
        reviewer_uid=reviewer_uid,
        data_level=data_level,
    )
    await bundle.tasks.save(task)
    if cache is not None:
        await bundle.cache.set_json(f"task:artifacts:{tid}", cache)
    return task


async def test_review_queue_is_owner_scoped_and_requires_artifacts(
    client, bundle, auth
):
    await seed_tenant(bundle, "t1", "emp1")
    await seed_tenant(bundle, "t2", "emp2")
    own = await seed_reviewable(bundle, tenant_id="t1", owner_uid="emp1")
    await seed_reviewable(bundle, tenant_id="t2", owner_uid="emp2")
    await seed_reviewable(
        bundle, tenant_id="t1", owner_uid="emp1", result_uri=False
    )
    await seed_task(bundle, tenant_id="t1", owner_uid="emp1")

    resp = await client.get(
        "/api/v1/review/queue", headers=auth("emp1", "t1")
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True and body["error"] is None
    assert [row["task_id"] for row in body["data"]] == [own.id]
    assert body["meta"] == {"total": 1, "page": 1, "limit": 50}
    item = body["data"][0]
    assert item["task_type"] == "review"
    assert item["artifact_uri"].endswith("/review.md")
    assert item["risk_level"] in {"high", "medium", "low"}
    assert item["state"] == "pending"
    assert item["review_state"] == "pending"
    assert item["id"] and item["tenant_id"] == "t1" and item["owner_uid"] == "emp1"
    assert item["document_preview"] is None
    assert item["diff_summary"]
    assert item["ai_self_review"]
    assert item["created_at"]

    # Another owner in the same tenant sees nothing of emp1's queue.
    await seed_tenant(bundle, "t3", "emp3")
    resp = await client.get(
        "/api/v1/review/queue", headers=auth("emp3", "t3")
    )
    assert resp.json()["meta"]["total"] == 0


async def test_review_queue_sorts_risk_high_to_low(client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    low = await seed_reviewable(
        bundle, tenant_id="t1", owner_uid="emp1", risk="low"
    )
    high = await seed_reviewable(
        bundle, tenant_id="t1", owner_uid="emp1", risk="high"
    )
    medium = await seed_reviewable(
        bundle, tenant_id="t1", owner_uid="emp1", risk="medium"
    )

    resp = await client.get(
        "/api/v1/review/queue", headers=auth("emp1", "t1")
    )
    ids = [row["task_id"] for row in resp.json()["data"]]
    assert ids == [high.id, medium.id, low.id]


async def test_review_queue_filters_by_risk_and_state(client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    high = await seed_reviewable(
        bundle, tenant_id="t1", owner_uid="emp1", risk="high"
    )
    await seed_reviewable(
        bundle, tenant_id="t1", owner_uid="emp1", risk="low"
    )

    resp = await client.get(
        "/api/v1/review/queue?risk=high", headers=auth("emp1", "t1")
    )
    assert [row["task_id"] for row in resp.json()["data"]] == [high.id]

    adopted = await client.post(
        f"/api/v1/review/{high.id}/adopt", headers=auth("emp1", "t1")
    )
    assert adopted.status_code == 200

    pending = await client.get(
        "/api/v1/review/queue", headers=auth("emp1", "t1")
    )
    assert high.id not in [row["task_id"] for row in pending.json()["data"]]

    done = await client.get(
        "/api/v1/review/queue?state=adopted", headers=auth("emp1", "t1")
    )
    assert [row["task_id"] for row in done.json()["data"]] == [high.id]


async def test_review_queue_paginates(client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    for _ in range(3):
        await seed_reviewable(bundle, tenant_id="t1", owner_uid="emp1")

    resp = await client.get(
        "/api/v1/review/queue?page=2&limit=2", headers=auth("emp1", "t1")
    )
    body = resp.json()
    assert body["meta"] == {"total": 3, "page": 2, "limit": 2}
    assert len(body["data"]) == 1


async def test_review_detail_returns_preview_self_review_and_steps(
    client, bundle, auth
):
    await seed_tenant(bundle, "t1", "emp1")
    cache = {
        "artifacts": [
            {
                "name": "review.md",
                "path": "review.md",
                "kind": "file",
                "size": 12,
                "sha256": "a" * 64,
            }
        ],
        "manifest": {"version": "v1"},
        "diff_summary": "1 file changed",
        "ai_self_review": "Looks safe; one low-severity nit.",
    }
    task = await seed_reviewable(
        bundle, tenant_id="t1", owner_uid="emp1", risk="medium", cache=cache
    )

    resp = await client.get(
        f"/api/v1/review/{task.id}", headers=auth("emp1", "t1")
    )
    assert resp.status_code == 200
    body = resp.json()
    data = body["data"]
    assert data["task_id"] == task.id
    assert data["diff_summary"] == "1 file changed"
    assert data["ai_self_review"] == "Looks safe; one low-severity nit."
    assert data["risk_level"] == "medium"
    assert data["task"]["id"] == task.id
    assert data["artifacts"][0]["path"] == "review.md"
    assert data["steps"], "detail must include the task lifecycle steps"
    assert isinstance(data["risk_flags"], list)


async def test_document_tasks_expose_a_preview(client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        task_type=TaskType.DOC,
        cache={
            "artifacts": [{"name": "report.md", "path": "report.md"}],
            "document_preview": "# 接口一致性报告\n- 24 个接口",
        },
    )
    queue = await client.get(
        "/api/v1/review/queue", headers=auth("emp1", "t1")
    )
    card = next(row for row in queue.json()["data"] if row["task_id"] == task.id)
    assert card["document_preview"].startswith("# 接口一致性报告")
    detail = await client.get(
        f"/api/v1/review/{task.id}", headers=auth("emp1", "t1")
    )
    assert detail.json()["data"]["document_preview"].startswith("# 接口一致性报告")


async def test_review_detail_hides_other_owners_and_unfinished_tasks(
    client, bundle, auth
):
    await seed_tenant(bundle, "t1", "emp1")
    await seed_tenant(bundle, "t2", "emp2")
    foreign = await seed_reviewable(bundle, tenant_id="t2", owner_uid="emp2")
    unfinished = await seed_task(bundle, tenant_id="t1", owner_uid="emp1")

    foreign_resp = await client.get(
        f"/api/v1/review/{foreign.id}", headers=auth("emp1", "t1")
    )
    assert foreign_resp.status_code == 404
    unfinished_resp = await client.get(
        f"/api/v1/review/{unfinished.id}", headers=auth("emp1", "t1")
    )
    assert unfinished_resp.status_code == 404
    missing = await client.get(
        "/api/v1/review/does-not-exist", headers=auth("emp1", "t1")
    )
    assert missing.status_code == 404


async def test_review_queue_requires_authentication(client):
    resp = await client.get("/api/v1/review/queue")
    assert resp.status_code == 401
    assert resp.json()["success"] is False


async def test_review_submission_accepts_held_back_adoption_distribution(
    client, bundle, auth
):
    await seed_tenant(bundle, "t1", "emp1")
    resp = await client.post(
        "/api/v1/tasks",
        headers=auth("emp1", "t1"),
        json={
            "task_type": "review",
            "title": "review MR",
            "params": {
                "source_uri": "s3://tidal-artifacts/t1/mr.diff",
                "rules": ["bug"],
                "adoption_distribution": [
                    {
                        "kind": "git_push",
                        "host": "git.example.com",
                        "repo": "org/demo",
                        "branch": "main",
                        "create_mr": True,
                    }
                ],
            },
        },
    )
    assert resp.status_code == 201, resp.text
    task_id = resp.json()["data"]["id"]
    task = await bundle.tasks.get(task_id)
    assert task.params["adoption_distribution"][0]["kind"] == "git_push"
    # Nothing is pushed until adoption (no live distribution targets yet).
    assert not task.params.get("distribution")