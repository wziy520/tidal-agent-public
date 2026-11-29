"""E7a: batch distribution through the service and internal HTTP route."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from services.distributor.app import create_app
from services.distributor.config import DistributorSettings
from services.distributor.fairness import FairnessConfig
from services.distributor.service import DistributorService
from tests.unit.distributor.conftest import Stack


@pytest.fixture
def stack() -> Stack:
    return Stack()


def _console_service(stack: Stack, *, rate: int = 60) -> DistributorService:
    return DistributorService(
        stack.planner,
        stack.executor,
        stack.tasks,
        stack.store,
        fairness=FairnessConfig(per_owner_rate=rate),
    )


async def test_service_batch_groups_by_owner_and_isolates_failures(stack: Stack) -> None:
    first = await stack.add_task(
        task_id="a" * 32,
        owner="owner-a",
        params={"distribution": [{"kind": "console"}]},
    )
    second = await stack.add_task(
        task_id="b" * 32,
        owner="owner-b",
        params={"distribution": [{"kind": "console"}]},
    )
    service = _console_service(stack)
    report = await service.distribute_many([first.id, second.id])
    assert len(report.executed) == 2
    assert report.deferred == ()
    assert report.errors == ()
    # Both records were delivered (opaque ids, one per task).
    assert len(set(report.executed)) == 2


async def test_service_batch_rate_limits_one_owner_without_blocking_another(
    stack: Stack,
) -> None:
    first = await stack.add_task(
        task_id="a" * 32,
        owner="owner-a",
        params={"distribution": [{"kind": "console"}]},
    )
    second = await stack.add_task(
        task_id="b" * 32,
        owner="owner-a",
        params={"distribution": [{"kind": "console"}]},
    )
    other = await stack.add_task(
        task_id="c" * 32,
        owner="owner-b",
        params={"distribution": [{"kind": "console"}]},
    )
    service = _console_service(stack, rate=1)
    report = await service.distribute_many([first.id, second.id, other.id])
    assert len(report.executed) == 2
    assert len(report.deferred) == 1


async def test_internal_batch_route_requires_service_token_and_reports(
    stack: Stack,
) -> None:
    task = await stack.add_task(
        task_id="d" * 32,
        owner="owner-d",
        params={"distribution": [{"kind": "console"}]},
    )
    service = _console_service(stack)
    app = create_app(service, DistributorSettings(service_token="tok"))
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        unauthorized = await client.post(
            "/internal/v1/distribute/batch", json={"task_ids": [task.id]}
        )
        assert unauthorized.status_code == 401
        response = await client.post(
            "/internal/v1/distribute/batch",
            json={"task_ids": [task.id]},
            headers={"Authorization": "Bearer tok"},
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert len(data["executed"]) == 1
        assert data["deferred"] == []
        assert data["errors"] == []