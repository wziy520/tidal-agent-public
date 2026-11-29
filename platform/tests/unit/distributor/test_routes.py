"""T11: internal distributor API contract (service token + envelopes)."""

from __future__ import annotations

import httpx
import pytest

from services.distributor.app import create_app
from services.distributor.config import DistributorSettings
from services.distributor.metrics import DistributorMetrics
from tidal.distribution import CredentialPurpose, DistributionTarget
from tidal.statemachine import TaskState

AUTH = {"Authorization": "Bearer svc-token"}


def client_for(stack, *, token: str = "svc-token") -> httpx.AsyncClient:
    settings = DistributorSettings(service_token=token)
    app = create_app(stack.service, settings, DistributorMetrics())
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://distributor.test"
    )


@pytest.mark.asyncio
async def test_distribute_requires_valid_service_token(stack):
    task = await stack.add_task(params={"distribution": [{"kind": "console"}]})
    async with client_for(stack) as client:
        missing = await client.post(f"/internal/v1/distribute/{task.id}")
        wrong = await client.post(
            f"/internal/v1/distribute/{task.id}",
            headers={"Authorization": "Bearer nope"},
        )
    assert missing.status_code == 401
    assert missing.json()["success"] is False
    assert wrong.status_code == 401


@pytest.mark.asyncio
async def test_distribute_fails_closed_without_configured_token(stack):
    task = await stack.add_task(params={"distribution": [{"kind": "console"}]})
    async with client_for(stack, token="") as client:
        response = await client.post(
            f"/internal/v1/distribute/{task.id}", headers=AUTH
        )
    assert response.status_code == 503


@pytest.mark.asyncio
async def test_distribute_endpoint_runs_plan_and_execution(stack):
    task = await stack.add_task(params={"distribution": [{"kind": "console"}]})
    async with client_for(stack) as client:
        response = await client.post(
            f"/internal/v1/distribute/{task.id}", headers=AUTH
        )
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["data"]["task_id"] == task.id
    assert body["data"]["records"][0]["state"] == "delivered"
    assert body["error"] is None


@pytest.mark.asyncio
async def test_distribute_rejects_non_terminal_task(stack):
    task = await stack.add_task(
        state=TaskState.RUNNING, params={"distribution": [{"kind": "console"}]}
    )
    async with client_for(stack) as client:
        response = await client.post(
            f"/internal/v1/distribute/{task.id}", headers=AUTH
        )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conflict"


@pytest.mark.asyncio
async def test_distribute_unknown_task_is_404(stack):
    async with client_for(stack) as client:
        response = await client.post("/internal/v1/distribute/missing", headers=AUTH)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


@pytest.mark.asyncio
async def test_retry_endpoint_executes_record(stack):
    target = DistributionTarget(
        kind="git_push", host="git.example.com", repo="org/repo", branch="feature/x"
    )
    task = await stack.add_task(
        params={"distribution": [target.model_dump(mode="json")]}
    )
    await stack.register_credential(CredentialPurpose.GIT_PUSH)
    record = (await stack.planner.plan(task))[0]
    async with client_for(stack) as client:
        response = await client.post(
            f"/internal/v1/distributions/{record.id}/retry", headers=AUTH
        )
    assert response.status_code == 200
    assert response.json()["data"]["state"] == "delivered"


@pytest.mark.asyncio
async def test_list_records_endpoint_is_idempotent(stack):
    task = await stack.add_task(params={"distribution": [{"kind": "console"}]})
    await stack.planner.plan(task)
    async with client_for(stack) as client:
        first = await client.get(
            f"/internal/v1/tasks/{task.id}/distributions", headers=AUTH
        )
        second = await client.get(
            f"/internal/v1/tasks/{task.id}/distributions", headers=AUTH
        )
    assert first.status_code == 200
    assert first.json()["data"] == second.json()["data"]
    assert first.json()["data"][0]["state"] == "pending"


@pytest.mark.asyncio
async def test_health_readiness_and_metrics(stack):
    async with client_for(stack) as client:
        health = await client.get("/healthz")
        ready = await client.get("/readyz")
        metrics = await client.get("/metrics")
    assert health.status_code == 200 and health.json()["status"] == "ok"
    assert ready.status_code == 200 and ready.json()["status"] == "ok"
    assert metrics.status_code == 200
    assert "distributions_total" in metrics.text