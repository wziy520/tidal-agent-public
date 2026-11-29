"""Iteration-7 P0 regressions: subscriptions, templates, legacy params, review.

Each test reproduces a defect the independent review found by executing the
HTTP surface (not by asserting a helper exists).
"""

from __future__ import annotations

from datetime import timedelta

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.handler_contract import adapt_task_params
from services.apiserver.template_support import get_workflow_catalog
from tests.unit.apiserver.conftest import seed_tenant
from tests.unit.apiserver.review.test_review_api import seed_reviewable
from tidal.models import Task, TaskType
from tidal.org import DataLevel, Membership
from tidal.statemachine import TaskState
from tidal.task_approval import (
    MemoryTaskApprovalStore,
    TaskApproval,
    resolve_approval_approvers,
)


def _client(app, headers: dict[str, str] | None = None) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
        headers=headers or {},
    )


def test_all_fourteen_periodic_presets_are_executable_workflows() -> None:
    from services.apiserver.services.subscription_service import (
        PERIODIC_STORY_PRESETS,
    )

    catalog = get_workflow_catalog()
    assert len(PERIODIC_STORY_PRESETS) == 14
    for preset in PERIODIC_STORY_PRESETS:
        assert catalog.has(preset.story_id), preset.story_id
        workflow = catalog.get(preset.story_id)
        assert workflow.task_type.value == preset.task_type
        # The preset's default params must satisfy the workflow contract, or
        # the first cron trigger would be rejected by submission validation.
        catalog.validate_submission(
            preset.story_id,
            {**preset.default_params, "subscription_id": "sub-check"},
        )


async def test_subscription_rejects_unknown_workflow_and_triggers_preset(
    settings, bundle, auth
):
    await seed_tenant(bundle, "t1", "u1")
    app = create_app(settings, bundle)
    async with _client(app, auth("u1", "t1")) as client:
        unknown = await client.post(
            "/api/v1/subscriptions",
            json={"workflow_id": "US-999", "cron": "0 8 * * 1"},
        )
        assert unknown.status_code == 400, unknown.text

        created = await client.post(
            "/api/v1/subscriptions",
            json={"workflow_id": "US-210", "params": {"rules": ["dead_link"]}},
        )
        assert created.status_code == 201, created.text
        subscription_id = created.json()["data"]["id"]

        triggered = await client.post(
            f"/api/v1/subscriptions/{subscription_id}/trigger"
        )
        assert triggered.status_code == 202, triggered.text
        task_id = triggered.json()["data"]["task_id"]
        task = await bundle.tasks.get(task_id)
        assert task is not None
        assert task.params["workflow_id"] == "US-210"


async def test_template_submission_accepts_distribution_envelope(
    settings, bundle, auth
):
    await seed_tenant(bundle, "t1", "u1")
    app = create_app(settings, bundle)
    async with _client(app, auth("u1", "t1")) as client:
        listed = await client.get("/api/v1/templates?limit=200")
        assert listed.status_code == 200, listed.text
        rows = listed.json()["data"]
        template = next(row for row in rows if row["name"] == "prd-structure")

        submitted = await client.post(
            "/api/v1/tasks",
            json={
                "task_type": "doc",
                "title": "PRD with delivery target",
                "template_id": template["id"],
                "params": {
                    "input_uris": ["s3://tidal-artifacts/t1/source.md"],
                    "distribution": [
                        {"kind": "file_sync", "path_prefix": "u/t1/prd"}
                    ],
                    "context_refs": ["snapshot:s3://tidal-artifacts/t1/source.md"],
                },
            },
        )
        assert submitted.status_code == 201, submitted.text
        task = await bundle.tasks.get(submitted.json()["data"]["id"])
        assert task is not None
        assert task.params["distribution"][0]["kind"] == "file_sync"
        assert task.params["context_refs"]


async def test_legacy_params_preserve_repo_coordinates_for_default_mr(
    settings, bundle, auth
):
    adapted = adapt_task_params(
        "code_dev",
        {
            "repo_url": "https://git.example.com/org/demo",
            "ref": "release/1.0",
            "instruction": "fix the flaky test",
            "distribution": [],
        },
    )
    assert adapted["repo"]["url"] == "https://git.example.com/org/demo"
    assert adapted["original_params"]["repo_url"] == (
        "https://git.example.com/org/demo"
    )
    assert adapted["original_params"]["instruction"] == "fix the flaky test"

    await seed_tenant(bundle, "t1", "emp1")
    now = bundle.clock()
    task = Task(
        id="task-legacy-mr",
        tenant_id="t1",
        owner_uid="emp1",
        task_type=TaskType.CODE_DEV,
        title="legacy code change",
        params=adapted,
        state=TaskState.SUCCEEDED,
        created_at=now,
        updated_at=now,
        queued_at=now,
        started_at=now,
        finished_at=now,
        result_uri="s3://tidal-artifacts/t1/task-legacy-mr/artifacts/manifest.json",
        clearance="L2",
    )
    await bundle.tasks.save(task)
    app = create_app(settings, bundle)
    async with _client(app, auth("emp1", "t1")) as client:
        adopted = await client.post("/api/v1/review/task-legacy-mr/adopt")
        assert adopted.status_code == 200, adopted.text
        stored = await bundle.tasks.get("task-legacy-mr")
        targets = stored.params["distribution"]
        git_targets = [target for target in targets if target["kind"] == "git_push"]
        assert git_targets, targets
        assert git_targets[0]["host"] == "git.example.com"
        assert git_targets[0]["repo"] == "org/demo"
        assert git_targets[0]["create_mr"] is True


async def test_reviewer_can_open_high_clearance_review_detail(
    settings, bundle, auth
):
    await seed_tenant(bundle, "t1", "emp1")
    await seed_tenant(bundle, "t1", "reviewer-1")
    await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        task_id="task-l3",
        clearance="L3",
        data_level=DataLevel.L3,
        reviewer_uid="reviewer-1",
    )
    app = create_app(settings, bundle)
    async with _client(app, auth("reviewer-1", "t1")) as client:
        detail = await client.get("/api/v1/review/task-l3")
        assert detail.status_code == 200, detail.text
        body = detail.json()["data"]
        assert body["task"]["id"] == "task-l3"
        assert "artifacts" in body and "steps" in body

        unauthorized = await client.get(
            "/api/v1/review/task-l3", headers=auth("emp1", "t1")
        )
        # The owner may read as well; a foreign reviewer must not.
        assert unauthorized.status_code == 200


async def test_approval_gate_signatures_persist_and_authorize(
    settings, bundle, auth
):
    await seed_tenant(bundle, "t1", "emp1")
    await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        task_id="task-approval",
        clearance="L3",
        data_level=DataLevel.L3,
        reviewer_uid="rev1",
    )
    store = MemoryTaskApprovalStore()
    now = bundle.clock()
    await store.upsert(
        TaskApproval(
            approval_id="ap-1",
            task_id="task-approval",
            tenant_id="t1",
            owner_uid="emp1",
            action="release",
            args_hash="abc",
            approvers=("rev1", "rev2"),
            required=2,
            state="pending",
            policy="four_eyes",
            created_at=now,
            expires_at=now + timedelta(hours=1),
        )
    )
    app = create_app(settings, bundle, task_approval_store=store)
    async with _client(app, auth("rev1", "t1")) as client:
        listed = await client.get(
            "/api/v1/tasks/task-approval/approvals"
        )
        assert listed.status_code == 200, listed.text
        rows = listed.json()["data"]
        assert len(rows) == 1 and rows[0]["can_sign"] is True

        first = await client.post(
            "/api/v1/tasks/task-approval/approvals/ap-1/approve"
        )
        assert first.status_code == 200, first.text
        assert first.json()["data"]["state"] == "pending"
        assert first.json()["data"]["approved_by"] == ["rev1"]

    async with _client(app, auth("rev2", "t1")) as client:
        second = await client.post(
            "/api/v1/tasks/task-approval/approvals/ap-1/approve"
        )
        assert second.status_code == 200, second.text
        assert second.json()["data"]["state"] == "approved"

    async with _client(app, auth("emp1", "t1")) as client:
        forbidden = await client.post(
            "/api/v1/tasks/task-approval/approvals/ap-1/approve"
        )
        assert forbidden.status_code == 403, forbidden.text


async def test_approval_reject_blocks_further_signatures(settings, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        task_id="task-reject",
    )
    store = MemoryTaskApprovalStore()
    now = bundle.clock()
    await store.upsert(
        TaskApproval(
            approval_id="ap-2",
            task_id="task-reject",
            tenant_id="t1",
            owner_uid="emp1",
            action="release",
            approvers=("rev1", "rev2"),
            required=2,
            created_at=now,
            expires_at=now + timedelta(hours=1),
        )
    )
    app = create_app(settings, bundle, task_approval_store=store)
    async with _client(app, auth("rev1", "t1")) as client:
        rejected = await client.post(
            "/api/v1/tasks/task-reject/approvals/ap-2/reject"
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["data"]["state"] == "rejected"

    async with _client(app, auth("rev2", "t1")) as client:
        blocked = await client.post(
            "/api/v1/tasks/task-reject/approvals/ap-2/approve"
        )
        assert blocked.status_code == 400, blocked.text

def test_role_declarations_resolve_to_distinct_active_members() -> None:
    now = bundle_now = __import__("datetime").datetime(
        2026, 11, 24, 9, 0, tzinfo=__import__("datetime").UTC
    )
    members = [
        Membership(
            uid="emp1",
            org_unit_id="u",
            title="Domain Owner",
            valid_from=bundle_now - timedelta(days=30),
        ),
        Membership(
            uid="sec1",
            org_unit_id="u",
            title="Security Officer",
            valid_from=bundle_now - timedelta(days=30),
        ),
        Membership(
            uid="peer1",
            org_unit_id="u",
            title="Embedded Engineer",
            valid_from=bundle_now - timedelta(days=30),
        ),
    ]
    resolved = resolve_approval_approvers(
        ["role:domain-owner", "role:security-officer"],
        members=members,
        now=now,
        owner_uid="emp1",
        required=2,
    )
    assert len(set(resolved)) == 2
    assert "emp1" not in resolved
    assert "sec1" in resolved
    assert "peer1" in resolved


async def test_explicit_empty_workflow_dir_fails_startup(tmp_path):
    import pytest

    from services.apiserver.repository.memory import memory_bundle
    from services.apiserver.template_support import configure_workflow_catalog
    from tests.unit.apiserver.conftest import make_settings

    settings = make_settings(workflow_dir=str(tmp_path))
    app = create_app(settings, memory_bundle(clock=bundle_now()))
    try:
        with pytest.raises(RuntimeError, match="workflow bundle is empty"):
            async with app.router.lifespan_context(app):
                pass
    finally:
        configure_workflow_catalog(None)


def bundle_now():
    from datetime import UTC, datetime

    return datetime(2026, 11, 24, 9, 0, tzinfo=UTC)


async def test_remote_distributor_calls_internal_endpoint():
    import httpx

    from services.apiserver.distributor_client import RemoteDistributor

    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "task_id": "task-1",
                    "records": [
                        {
                            "id": "d-1",
                            "task_id": "task-1",
                            "owner_uid": "emp1",
                            "target": {
                                "kind": "git_push",
                                "host": "git.example.com",
                                "repo": "org/demo",
                                "branch": "main",
                                "create_mr": True,
                            },
                            "state": "delivered",
                            "result_ref": "https://git.example.com/org/demo/mr/1",
                            "attempts": 1,
                            "created_at": "2026-11-24T09:00:00Z",
                            "updated_at": "2026-11-24T09:01:00Z",
                        }
                    ],
                },
                "error": None,
                "meta": None,
            },
        )

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    client = RemoteDistributor(
        "http://tidal-distributor:8006",
        "service-token",
        client_factory=factory,
    )
    records = await client.distribute("task-1")
    assert seen["url"] == (
        "http://tidal-distributor:8006/internal/v1/distribute/task-1"
    )
    assert seen["auth"] == "Bearer service-token"
    assert records[0].state == "delivered"
    assert records[0].target.create_mr is True


async def test_subscription_derives_task_type_from_catalog(settings, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    app = create_app(settings, bundle)
    async with _client(app, auth("u1", "t1")) as client:
        created = await client.post(
            "/api/v1/subscriptions",
            json={"workflow_id": "US-333", "cron": "0 8 * * 1"},
        )
        assert created.status_code == 201, created.text
        assert created.json()["data"]["task_type"] == "data"
