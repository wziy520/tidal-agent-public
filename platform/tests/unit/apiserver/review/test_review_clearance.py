"""Clearance-aware review: reviewer separation and adoption distribution (P0-6/7)."""

from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from tests.unit.apiserver.conftest import seed_tenant
from tests.unit.apiserver.review.test_review_api import seed_reviewable
from tidal.models import TaskType
from tidal.org import DataLevel


class FakeDistributor:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def distribute(self, task_id: str) -> list[Any]:
        self.calls.append(task_id)
        return []


class FakeNotifier:
    async def notify(self, uid: str, event: str, payload: dict[str, Any]) -> None:
        del uid, event, payload


@pytest.fixture
def wired(settings, bundle):
    distributor = FakeDistributor()
    app = create_app(settings, bundle, distributor=distributor, notifier=FakeNotifier())
    return app, distributor


@pytest.fixture
async def wired_client(wired):
    app, _distributor = wired
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        yield client


async def test_l3_queue_is_visible_to_assigned_reviewer(
    wired_client, bundle, auth
):
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        task_type=TaskType.DOC,
        clearance="L3",
        reviewer_uid="rev1",
        data_level=DataLevel.L3,
    )
    reviewer = await wired_client.get(
        "/api/v1/review/queue", headers=auth("rev1", "t1")
    )
    assert reviewer.status_code == 200
    assert [row["task_id"] for row in reviewer.json()["data"]] == [task.id]
    stranger = await wired_client.get(
        "/api/v1/review/queue", headers=auth("other", "t1")
    )
    assert stranger.json()["data"] == []


async def test_l3_owner_cannot_decide_but_reviewer_can(
    wired_client, bundle, auth
):
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        task_type=TaskType.DOC,
        clearance="L3",
        reviewer_uid="rev1",
        data_level=DataLevel.L3,
    )
    denied = await wired_client.post(
        f"/api/v1/review/{task.id}/adopt", headers=auth("emp1", "t1")
    )
    assert denied.status_code == 403
    assert "independent reviewer" in denied.json()["error"]["message"]

    allowed = await wired_client.post(
        f"/api/v1/review/{task.id}/adopt", headers=auth("rev1", "t1")
    )
    assert allowed.status_code == 200, allowed.text
    stored = await bundle.tasks.get(task.id)
    assert stored is not None and stored.review_state == "adopted"


async def test_l3_file_adoption_is_not_auto_synced(wired_client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        task_type=TaskType.DOC,
        clearance="L3",
        reviewer_uid="rev1",
        data_level=DataLevel.L3,
    )
    response = await wired_client.post(
        f"/api/v1/review/{task.id}/adopt", headers=auth("rev1", "t1")
    )
    assert response.status_code == 200, response.text
    stored = await bundle.tasks.get(task.id)
    assert stored is not None
    assert "distribution" not in stored.params


async def test_pre_migration_l3_row_is_not_downgraded_for_adoption(
    wired_client, bundle, auth
):
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        task_type=TaskType.DOC,
        clearance="L2",  # column default on rows created before 0014
        data_level=DataLevel.L3,
    )
    response = await wired_client.post(
        f"/api/v1/review/{task.id}/adopt", headers=auth("emp1", "t1")
    )
    assert response.status_code == 200, response.text
    stored = await bundle.tasks.get(task.id)
    assert stored is not None
    assert "distribution" not in stored.params


async def test_l4_adoption_rejects_export_targets(wired_client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        task_type=TaskType.DOC,
        clearance="L4",
        reviewer_uid="rev1",
        data_level=DataLevel.L4,
        params={
            "distribution": [
                {"kind": "file_sync", "path_prefix": "adopted/secret"}
            ]
        },
    )
    response = await wired_client.post(
        f"/api/v1/review/{task.id}/adopt", headers=auth("rev1", "t1")
    )
    assert response.status_code == 400
    assert "L4" in response.json()["error"]["message"]


async def test_l4_adoption_without_targets_stays_in_workbench(
    wired_client, bundle, auth
):
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(
        bundle,
        tenant_id="t1",
        owner_uid="emp1",
        task_type=TaskType.DOC,
        clearance="L4",
        reviewer_uid="rev1",
        data_level=DataLevel.L4,
    )
    response = await wired_client.post(
        f"/api/v1/review/{task.id}/adopt", headers=auth("rev1", "t1")
    )
    assert response.status_code == 200, response.text
    stored = await bundle.tasks.get(task.id)
    assert stored is not None
    assert "distribution" not in stored.params


async def test_l2_file_adoption_keeps_auto_sync(wired_client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_reviewable(
        bundle, tenant_id="t1", owner_uid="emp1", task_type=TaskType.DOC
    )
    response = await wired_client.post(
        f"/api/v1/review/{task.id}/adopt", headers=auth("emp1", "t1")
    )
    assert response.status_code == 200, response.text
    stored = await bundle.tasks.get(task.id)
    assert stored is not None
    assert stored.params["distribution"] == [
        {"kind": "file_sync", "path_prefix": f"adopted/{task.id}"}
    ]