"""Review → distribution closed loop (Spec 15 §1).

Written test-first: default MR for code artifacts, distribution receipts
(MR URL / commit / file URI) persisted and surfaced in pending/history views.
"""

from __future__ import annotations

from typing import Any

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from tests.unit.apiserver.conftest import seed_tenant
from tests.unit.apiserver.review.test_review_api import seed_reviewable
from tidal.distribution import DistributionRecord, DistributionTarget
from tidal.models import TaskType


class RecordingDistributor:
    """Return pre-built records; optionally derive them from the stored task."""

    def __init__(self, records_factory=None) -> None:
        self.calls: list[str] = []
        self._factory = records_factory

    async def distribute(self, task_id: str) -> list[DistributionRecord]:
        self.calls.append(task_id)
        if self._factory is None:
            return []
        return self._factory(task_id)


class FailingDistributor:
    async def distribute(self, task_id: str) -> list[Any]:
        raise RuntimeError(f"git host unavailable for {task_id}")


def _client(app, auth, uid: str, tenant_id: str):
    headers = auth(uid, tenant_id)
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
        headers=headers,
    )


def _git_record(task_id: str, owner_uid: str, now, *, state: str, ref: str):
    return DistributionRecord(
        id="dist-git-1",
        task_id=task_id,
        owner_uid=owner_uid,
        target=DistributionTarget(
            kind="git_push",
            host="git.example.com",
            repo="org/demo",
            branch="main",
            create_mr=True,
        ),
        state=state,
        result_ref=ref,
        created_at=now,
        updated_at=now,
    )


async def test_code_adoption_defaults_to_mr_from_repo_url(settings, bundle, auth):
    distributor = RecordingDistributor()
    app = create_app(settings, bundle, distributor=distributor)
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        task_type=TaskType.CODE_DEV,
        params={
            "repo_url": "https://git.example.com/org/demo.git",
            "ref": "release/1.0",
            "instruction": "fix the flaky test",
        },
    )

    async with _client(app, auth, "emp1", "t1") as client:
        resp = await client.post(f"/api/v1/review/{task.id}/adopt")
        assert resp.status_code == 200, resp.text

    stored = await bundle.tasks.get(task.id)
    targets = stored.params["distribution"]
    assert len(targets) == 1
    target = targets[0]
    assert target["kind"] == "git_push"
    assert target["host"] == "git.example.com"
    assert target["repo"] == "org/demo"
    assert target["branch"] == "release/1.0"
    assert target["create_mr"] is True
    assert distributor.calls == [task.id]


async def test_bare_workflow_distribution_kinds_are_normalised(
    settings, bundle, auth
):
    distributor = RecordingDistributor()
    app = create_app(settings, bundle, distributor=distributor)
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        params={
            "distribution": ["console", "git_push"],
            "repo_url": "git@git.example.com:org/demo.git",
            "ref": "main",
        },
    )

    async with _client(app, auth, "emp1", "t1") as client:
        resp = await client.post(f"/api/v1/review/{task.id}/adopt")
        assert resp.status_code == 200, resp.text

    stored = await bundle.tasks.get(task.id)
    targets = stored.params["distribution"]
    assert [target["kind"] for target in targets] == ["console", "git_push"]
    git_target = targets[1]
    assert git_target["host"] == "git.example.com"
    assert git_target["repo"] == "org/demo"
    assert git_target["branch"] == "main"
    assert git_target["create_mr"] is True
    assert distributor.calls == [task.id]


async def test_adoption_persists_mr_receipt_and_history_exposes_it(
    settings, bundle, auth
):
    mr_url = "https://git.example.com/org/demo/-/merge_requests/7"
    now = bundle.clock()
    distributor = RecordingDistributor(
        lambda task_id: [
            _git_record(
                task_id, "emp1", now, state="conflict_mr", ref=mr_url
            )
        ]
    )
    app = create_app(settings, bundle, distributor=distributor)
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
                    "create_mr": True,
                }
            ]
        },
    )

    async with _client(app, auth, "emp1", "t1") as client:
        resp = await client.post(f"/api/v1/review/{task.id}/adopt")
        assert resp.status_code == 200, resp.text
        receipt = resp.json()["data"]["distribution_receipt"]
        assert receipt[0]["mr_url"] == mr_url
        assert receipt[0]["state"] == "conflict_mr"

        history = await client.get("/api/v1/review/queue?state=adopted")
        rows = history.json()["data"]
        assert [row["task_id"] for row in rows] == [task.id]
        item = rows[0]
        assert item["review_state"] == "adopted"
        assert item["adopted_at"]
        assert item["distribution_receipt"][0]["mr_url"] == mr_url
        assert item["distribution"][0]["repo"] == "org/demo"

        detail = await client.get(f"/api/v1/review/{task.id}")
        detail_data = detail.json()["data"]
        assert detail_data["distribution_receipt"][0]["mr_url"] == mr_url

    stored = await bundle.tasks.get(task.id)
    assert stored.params["distribution_receipt"][0]["result_ref"] == mr_url


async def test_adoption_persists_file_sync_receipt(settings, bundle, auth):
    file_uri = "memory://tenants/t1/users/emp1/adopted/task.bin"
    now = bundle.clock()

    def records(task_id: str):
        return [
            DistributionRecord(
                id="dist-file-1",
                task_id=task_id,
                owner_uid="emp1",
                target=DistributionTarget(
                    kind="file_sync", path_prefix="adopted/task"
                ),
                state="delivered",
                result_ref=file_uri,
                created_at=now,
                updated_at=now,
            )
        ]

    app = create_app(
        settings, bundle, distributor=RecordingDistributor(records)
    )
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        task_type=TaskType.DOC,
    )

    async with _client(app, auth, "emp1", "t1") as client:
        resp = await client.post(f"/api/v1/review/{task.id}/adopt")
        assert resp.status_code == 200, resp.text
        history = await client.get("/api/v1/review/queue?state=adopted")
        item = history.json()["data"][0]
    receipt = item["distribution_receipt"][0]
    assert receipt["kind"] == "file_sync"
    assert receipt["uri"] == file_uri
    assert receipt["state"] == "delivered"


async def test_pending_queue_exposes_planned_mr_target(settings, bundle, auth):
    app = create_app(settings, bundle, distributor=RecordingDistributor())
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        task_type=TaskType.CODE_DEV,
        params={
            "repo_url": "https://git.example.com/org/demo",
            "ref": "main",
            "instruction": "add tests",
        },
    )

    async with _client(app, auth, "emp1", "t1") as client:
        queue = await client.get("/api/v1/review/queue")
        detail = await client.get(f"/api/v1/review/{task.id}")

    for payload in (queue.json()["data"][0], detail.json()["data"]):
        target = payload["distribution"][0]
        assert target["kind"] == "git_push"
        assert target["repo"] == "org/demo"
        assert target["create_mr"] is True
        assert payload["distribution_receipt"] == []


async def test_delivered_git_push_receipt_exposes_commit(settings, bundle, auth):
    commit = "c" * 40
    now = bundle.clock()
    distributor = RecordingDistributor(
        lambda task_id: [
            _git_record(
                task_id, "emp1", now, state="delivered", ref=commit
            )
        ]
    )
    app = create_app(settings, bundle, distributor=distributor)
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
                    "create_mr": True,
                }
            ]
        },
    )

    async with _client(app, auth, "emp1", "t1") as client:
        resp = await client.post(f"/api/v1/review/{task.id}/adopt")
        assert resp.status_code == 200, resp.text
        receipt = resp.json()["data"]["distribution_receipt"][0]

    assert receipt["state"] == "delivered"
    assert receipt["commit"] == commit
    assert receipt["mr_url"] is None


async def test_adoption_failure_is_recorded_as_receipt(settings, bundle, auth):
    app = create_app(settings, bundle, distributor=FailingDistributor())
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(bundle, tenant_id="t1", owner_uid="emp1")

    async with _client(app, auth, "emp1", "t1") as client:
        resp = await client.post(f"/api/v1/review/{task.id}/adopt")
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["distribution"] == []
        history = await client.get("/api/v1/review/queue?state=adopted")
        receipt = history.json()["data"][0]["distribution_receipt"]

    assert receipt[0]["state"] == "failed"
    assert "git host unavailable" in receipt[0]["error"]
    stored = await bundle.tasks.get(task.id)
    assert stored.review_state == "adopted"


async def test_rejected_history_exposes_feedback(settings, bundle, auth):
    app = create_app(settings, bundle)
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(bundle, tenant_id="t1", owner_uid="emp1")

    async with _client(app, auth, "emp1", "t1") as client:
        rejected = await client.post(
            f"/api/v1/review/{task.id}/reject",
            json={"feedback": "wrong file", "rerun": False},
        )
        assert rejected.status_code == 200
        history = await client.get("/api/v1/review/queue?state=rejected")
        item = history.json()["data"][0]

    assert item["review_state"] == "rejected"
    assert item["rejection_feedback"] == "wrong file"
    assert item["rejected_at"]


async def test_adopted_history_filter_includes_adopted_edited(
    settings, bundle, auth
):
    app = create_app(settings, bundle)
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(bundle, tenant_id="t1", owner_uid="emp1")

    async with _client(app, auth, "emp1", "t1") as client:
        edited = await client.post(
            f"/api/v1/review/{task.id}/adopt-with-edits",
            json={"edited_artifact": "diff --git a/x b/x\n+fixed\n"},
        )
        assert edited.status_code == 200
        history = await client.get("/api/v1/review/queue?state=adopted")

    assert [row["task_id"] for row in history.json()["data"]] == [task.id]
    assert history.json()["data"][0]["review_state"] == "adopted_edited"


async def test_card_diff_falls_back_to_cached_artifact_patch(
    settings, bundle, auth
):
    app = create_app(settings, bundle)
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        params={"instruction": "review the change"},
        cache={
            "artifacts": [
                {
                    "name": "change.patch",
                    "path": "change.patch",
                    "diff": "diff --git a/app.py b/app.py\n+print('hi')\n",
                }
            ]
        },
    )

    async with _client(app, auth, "emp1", "t1") as client:
        queue = await client.get("/api/v1/review/queue")

    item = queue.json()["data"][0]
    assert item["task_id"] == task.id
    assert "diff --git a/app.py" in item["diff_summary"]
    assert "+print('hi')" in item["diff_summary"]


async def test_ai_self_review_falls_back_to_review_artifact_preview(
    settings, bundle, auth
):
    app = create_app(settings, bundle)
    await seed_tenant(bundle, "t1", "emp1")
    await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        cache={
            "artifacts": [
                {
                    "name": "review.md",
                    "path": "review.md",
                    "preview": "发现 2 处并发风险；建议合入前确认幂等键。",
                }
            ]
        },
    )

    async with _client(app, auth, "emp1", "t1") as client:
        queue = await client.get("/api/v1/review/queue")

    assert "2 处并发风险" in queue.json()["data"][0]["ai_self_review"]


async def test_document_preview_falls_back_to_artifact_preview(
    settings, bundle, auth
):
    app = create_app(settings, bundle)
    await seed_tenant(bundle, "t1", "emp1")
    await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        task_type=TaskType.DOC,
        cache={
            "artifacts": [
                {
                    "name": "report.md",
                    "path": "report.md",
                    "preview": "# 报告\n- 结论",
                }
            ]
        },
    )

    async with _client(app, auth, "emp1", "t1") as client:
        queue = await client.get("/api/v1/review/queue")

    assert queue.json()["data"][0]["document_preview"].startswith("# 报告")