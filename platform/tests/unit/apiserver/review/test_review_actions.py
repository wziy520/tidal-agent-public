"""Review actions: adopt / reject / rerun / adopt-with-edits (Spec 15 §1).

Distribution, notification, audit and adoption events are asserted directly.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from tests.unit.apiserver.conftest import seed_tenant
from tests.unit.apiserver.review.test_review_api import seed_reviewable
from tidal.distribution import DistributionRecord, DistributionTarget
from tidal.models import TaskType
from tidal.statemachine import TaskState


class FakeDistributor:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def distribute(self, task_id: str) -> list[Any]:
        self.calls.append(task_id)
        return []


class FailingDistributor:
    async def distribute(self, task_id: str) -> list[Any]:
        raise RuntimeError(f"git host unavailable for {task_id}")


class PlanExecuteDistributor:
    """Legacy plan/execute Distributor protocol (no ``distribute`` facade)."""

    def __init__(self) -> None:
        self.planned: list[str] = []
        self.records: list[DistributionRecord] = []

    async def plan(self, task) -> list[DistributionRecord]:  # noqa: ANN001
        self.planned.append(task.id)
        now = task.updated_at
        record = DistributionRecord(
            id="dist-1",
            task_id=task.id,
            owner_uid=task.owner_uid,
            target=DistributionTarget(kind="console"),
            state="delivered",
            result_ref=f"console://tasks/{task.id}",
            created_at=now,
            updated_at=now,
        )
        self.records = [record]
        return self.records

    async def execute(self, record_id: str) -> DistributionRecord:
        return next(record for record in self.records if record.id == record_id)


class FakeNotifier:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, Any]]] = []

    async def notify(self, uid: str, event: str, payload: dict[str, Any]) -> None:
        self.events.append((uid, event, dict(payload)))


@pytest.fixture
def wired(settings, bundle):
    distributor, notifier = FakeDistributor(), FakeNotifier()
    app = create_app(settings, bundle, distributor=distributor, notifier=notifier)
    return app, distributor, notifier


@pytest.fixture
async def wired_client(wired):
    app, _distributor, _notifier = wired
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        yield client


async def _audit_actions(bundle) -> list[str]:
    entries, _total = await bundle.audits.query(None, 1, 500)
    return [entry.action for entry in entries]


async def test_adopt_marks_task_triggers_distribution_notification_and_audit(
    wired, wired_client, bundle, auth
):
    _app, distributor, notifier = wired
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(bundle, tenant_id="t1", owner_uid="emp1")

    resp = await wired_client.post(
        f"/api/v1/review/{task.id}/adopt", headers=auth("emp1", "t1")
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["data"]["task_id"] == task.id
    assert body["data"]["review_state"] == "adopted"
    assert body["data"]["adopted_at"].startswith("2026-11-20T13:00:00")

    stored = await bundle.tasks.get(task.id)
    assert stored.review_state == "adopted"
    assert stored.adopted_at == bundle.clock()
    item = await bundle.review_items.get_by_task(task.id)
    assert item.state == "adopted"
    assert item.adopted_at == bundle.clock()

    assert distributor.calls == [task.id]
    assert notifier.events == [
        (
            "emp1",
            "review.adopted",
            {
                "event": "review.adopted",
                "task_id": task.id,
                "tenant_id": "t1",
                "task_type": "review",
                "state": "adopted",
                "review_state": "adopted",
                "risk_level": "medium",
                "channels": ["inapp"],
            },
        )
    ]
    actions = await _audit_actions(bundle)
    assert "review.adopted" in actions
    outbox = await bundle.outbox.entries()
    assert outbox[-1].topic == "review.adopted"
    assert outbox[-1].payload["task_id"] == task.id


async def test_adopt_twice_is_a_conflict(wired_client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(bundle, tenant_id="t1", owner_uid="emp1")
    assert (
        await wired_client.post(
            f"/api/v1/review/{task.id}/adopt", headers=auth("emp1", "t1")
        )
    ).status_code == 200
    again = await wired_client.post(
        f"/api/v1/review/{task.id}/adopt", headers=auth("emp1", "t1")
    )
    assert again.status_code == 409
    assert again.json()["success"] is False


async def test_adopt_forces_mr_only_for_code_targets(wired, wired_client, bundle, auth):
    _app, distributor, _notifier = wired
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        params={
            "distribution": [
                {
                    "kind": "git_push",
                    "host": "git.example.com",
                    "repo": "org/demo",
                    "branch": "main",
                    "create_mr": False,
                }
            ]
        },
    )
    resp = await wired_client.post(
        f"/api/v1/review/{task.id}/adopt", headers=auth("emp1", "t1")
    )
    assert resp.status_code == 200
    stored = await bundle.tasks.get(task.id)
    assert stored.params["distribution"][0]["create_mr"] is True
    assert distributor.calls == [task.id]


async def test_adopt_promotes_held_back_distribution_only_at_review(
    wired, wired_client, bundle, auth
):
    _app, distributor, _notifier = wired
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        params={
            "adoption_distribution": [
                {
                    "kind": "git_push",
                    "host": "git.example.com",
                    "repo": "org/demo",
                    "branch": "main",
                    "create_mr": False,
                }
            ]
        },
    )
    # Nothing is delivered before a human decision.
    assert "distribution" not in task.params
    resp = await wired_client.post(
        f"/api/v1/review/{task.id}/adopt", headers=auth("emp1", "t1")
    )
    assert resp.status_code == 200
    stored = await bundle.tasks.get(task.id)
    assert stored.params["distribution"][0]["create_mr"] is True
    assert distributor.calls == [task.id]


async def test_adopt_file_task_auto_syncs_to_user_space(
    wired, wired_client, bundle, auth
):
    _app, distributor, _notifier = wired
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        task_type=TaskType.DOC,
    )
    resp = await wired_client.post(
        f"/api/v1/review/{task.id}/adopt", headers=auth("emp1", "t1")
    )
    assert resp.status_code == 200
    stored = await bundle.tasks.get(task.id)
    target = stored.params["distribution"][0]
    assert target["kind"] == "file_sync"
    assert target["path_prefix"] == f"adopted/{task.id}"
    assert distributor.calls == [task.id]


async def test_adopt_with_edits_records_the_edited_artifact(
    wired, wired_client, bundle, auth
):
    _app, distributor, _notifier = wired
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(bundle, tenant_id="t1", owner_uid="emp1")
    edited = "diff --git a/app.py b/app.py\n+print('reviewed')\n"
    resp = await wired_client.post(
        f"/api/v1/review/{task.id}/adopt-with-edits",
        headers=auth("emp1", "t1"),
        json={"edited_artifact": edited},
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["review_state"] == "adopted_edited"
    assert data["edited"] is True
    stored = await bundle.tasks.get(task.id)
    assert stored.review_state == "adopted_edited"
    # P1-7: distribution must deliver the reviewer revision, not the sandbox
    # original.  The edited text is persisted next to the original URI for
    # audit/version comparison.
    assert stored.params["edited_artifact"] == edited
    assert stored.params["original_result_uri"] == task.result_uri
    assert stored.result_override_bytes() == edited.encode("utf-8")
    item = await bundle.review_items.get_by_task(task.id)
    assert item.state == "adopted_edited"
    assert item.edited_artifact == edited
    assert distributor.calls == [task.id]
    assert "review.adopted_with_edits" in await _audit_actions(bundle)


async def test_adopt_with_edits_requires_non_empty_artifact(
    wired_client, bundle, auth
):
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(bundle, tenant_id="t1", owner_uid="emp1")
    resp = await wired_client.post(
        f"/api/v1/review/{task.id}/adopt-with-edits",
        headers=auth("emp1", "t1"),
        json={"edited_artifact": "   "},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_reject_rejects_task_without_rerun(wired_client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(bundle, tenant_id="t1", owner_uid="emp1")
    before, _total = await bundle.tasks.list(None, None, 1, 100)

    resp = await wired_client.post(
        f"/api/v1/review/{task.id}/reject",
        headers=auth("emp1", "t1"),
        json={"feedback": "wrong file", "rerun": False},
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["review_state"] == "rejected"
    assert data["rerun_task_id"] is None

    stored = await bundle.tasks.get(task.id)
    assert stored.review_state == "rejected"
    item = await bundle.review_items.get_by_task(task.id)
    assert item.state == "rejected"
    assert item.rejection_feedback == "wrong file"
    after, _total = await bundle.tasks.list(None, None, 1, 100)
    assert len(after) == len(before)
    assert "review.rejected" in await _audit_actions(bundle)
    outbox = await bundle.outbox.entries()
    assert outbox[-1].topic == "review.rejected"


async def test_reject_requires_feedback(wired_client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(bundle, tenant_id="t1", owner_uid="emp1")
    for feedback in ("", "   "):
        resp = await wired_client.post(
            f"/api/v1/review/{task.id}/reject",
            headers=auth("emp1", "t1"),
            json={"feedback": feedback, "rerun": False},
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_reject_with_rerun_creates_linked_queued_task(
    wired_client, bundle, auth
):
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(bundle, tenant_id="t1", owner_uid="emp1")

    resp = await wired_client.post(
        f"/api/v1/review/{task.id}/reject",
        headers=auth("emp1", "t1"),
        json={"feedback": "missing edge case", "rerun": True},
    )
    assert resp.status_code == 200
    rerun_id = resp.json()["data"]["rerun_task_id"]
    assert rerun_id and rerun_id != task.id

    rerun = await bundle.tasks.get(rerun_id)
    assert rerun is not None
    assert rerun.state is TaskState.QUEUED
    assert rerun.owner_uid == "emp1"
    assert rerun.tenant_id == "t1"
    assert rerun.params["rerun_of"] == task.id
    assert rerun.params["review_feedback"] == "missing edge case"
    assert rerun.title.startswith("[rerun]")
    assert await bundle.queue.position(rerun_id) >= 1

    actions = await _audit_actions(bundle)
    assert "review.rerun_requested" in actions
    outbox = await bundle.outbox.entries()
    submitted = [event for event in outbox if event.topic == "task.submitted"]
    assert submitted and submitted[-1].payload["task_id"] == rerun_id


async def test_reject_after_adopt_is_a_conflict(wired_client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(bundle, tenant_id="t1", owner_uid="emp1")
    await wired_client.post(
        f"/api/v1/review/{task.id}/adopt", headers=auth("emp1", "t1")
    )
    resp = await wired_client.post(
        f"/api/v1/review/{task.id}/reject",
        headers=auth("emp1", "t1"),
        json={"feedback": "late", "rerun": False},
    )
    assert resp.status_code == 409


async def test_review_actions_are_owner_isolated(wired_client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    await seed_tenant(bundle, "t2", "emp2")
    task = await seed_reviewable(bundle, tenant_id="t1", owner_uid="emp1")

    for action, body in (
        ("adopt", None),
        ("reject", {"feedback": "x", "rerun": False}),
        ("adopt-with-edits", {"edited_artifact": "x"}),
    ):
        kwargs = {"json": body} if body is not None else {}
        resp = await wired_client.post(
            f"/api/v1/review/{task.id}/{action}",
            headers=auth("emp2", "t2"),
            **kwargs,
        )
        assert resp.status_code == 404

    stored = await bundle.tasks.get(task.id)
    assert stored.review_state is None
    item = await bundle.review_items.get_by_task(task.id)
    assert item is None

async def test_adopt_survives_distribution_failure(settings, bundle, auth):
    app = create_app(settings, bundle, distributor=FailingDistributor())
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        await seed_tenant(bundle, "t1", "emp1")
        task = await seed_reviewable(bundle, tenant_id="t1", owner_uid="emp1")
        resp = await client.post(
            f"/api/v1/review/{task.id}/adopt", headers=auth("emp1", "t1")
        )
        assert resp.status_code == 200
        assert resp.json()["data"]["distribution"] == []
        stored = await bundle.tasks.get(task.id)
        assert stored.review_state == "adopted"
        actions = await _audit_actions(bundle)
        assert "review.distribution_failed" in actions


async def test_adopt_supports_legacy_plan_execute_distributor(
    settings, bundle, auth
):
    distributor = PlanExecuteDistributor()
    app = create_app(settings, bundle, distributor=distributor)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        await seed_tenant(bundle, "t1", "emp1")
        task = await seed_reviewable(bundle, tenant_id="t1", owner_uid="emp1")
        resp = await client.post(
            f"/api/v1/review/{task.id}/adopt", headers=auth("emp1", "t1")
        )
        assert resp.status_code == 200
        distribution = resp.json()["data"]["distribution"]
        assert len(distribution) == 1
        assert distribution[0]["id"] == "dist-1"
        assert distribution[0]["state"] == "delivered"
        assert distributor.planned == [task.id]
