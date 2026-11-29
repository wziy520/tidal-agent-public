"""E7a: GET /api/v1/scheduling/live real-time volume values."""

from __future__ import annotations

from contextlib import asynccontextmanager

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from services.scheduler.policy_store import MemoryLiveStore, MemoryPolicyStore
from tests.unit.apiserver.conftest import (
    FixedClock,
    headers_for,
    make_settings,
    seed_task,
    seed_tenant,
)
from tidal.scheduling_policy import default_policy

SETTINGS = make_settings()


def auth(uid: str, tenant_id: str, role: str = "employee") -> dict[str, str]:
    return headers_for(SETTINGS, FixedClock(), uid, tenant_id, role)


@asynccontextmanager
async def make_client(*, live=None, policy_store=None):
    clock = FixedClock()
    bundle = memory_bundle(clock=clock.now)
    app = create_app(
        SETTINGS,
        bundle,
        scheduling_policy_store=policy_store or MemoryPolicyStore(),
        scheduling_live_store=live or MemoryLiveStore(),
    )
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        yield app, bundle, client


async def test_live_returns_scheduler_snapshot() -> None:
    live = MemoryLiveStore()
    await live.write(
        {
            "ts": "2026-11-22T12:00:00+00:00",
            "phase": "open",
            "running": 7,
            "admitted": 2,
            "queue_depth": 11,
            "depths": {"tenant-1": 11},
            "headroom": 0.42,
            "capacity_slots": 100,
            "available_slots": 9,
            "per_tenant_running": {"tenant-1": 7},
            "paused": False,
            "paused_tenants": [],
            "policy_version": 3,
        }
    )
    async with make_client(live=live) as (_app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        response = await client.get(
            "/api/v1/scheduling/live",
            headers=auth("admin", "tadmin", "platform-admin"),
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["running"] == 7
        assert data["admitted"] == 2
        assert data["queue_depth"] == 11
        assert data["headroom"] == 0.42
        assert data["available_slots"] == 9
        assert data["per_tenant_running"] == {"tenant-1": 7}
        assert data["policy_version"] == 3
        assert data["source"] == "scheduler"


async def test_live_falls_back_to_repository_counts() -> None:
    async with make_client() as (_app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        await seed_task(bundle, tenant_id="t1", owner_uid="emp1")
        response = await client.get(
            "/api/v1/scheduling/live",
            headers=auth("admin", "tadmin", "platform-admin"),
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["queue_depth"] == 1
        assert data["source"] == "pg"
        assert data["policy_version"] == 0


async def test_live_tenant_admin_sees_only_own_tenant() -> None:
    live = MemoryLiveStore()
    await live.write(
        {
            "running": 3,
            "admitted": 0,
            "queue_depth": 2,
            "per_tenant_running": {"t1": 2, "t2": 1},
            "paused": False,
            "paused_tenants": [],
            "policy_version": 1,
        }
    )
    async with make_client(live=live) as (_app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        await seed_tenant(bundle, "t2", "emp2")
        response = await client.get(
            "/api/v1/scheduling/live",
            headers=auth("admin1", "t1", "tenant-admin"),
        )
        assert response.status_code == 200
        assert response.json()["data"]["per_tenant_running"] == {"t1": 2}


async def test_live_auditor_can_read_employee_cannot() -> None:
    async with make_client() as (_app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        auditor = await client.get(
            "/api/v1/scheduling/live",
            headers=auth("aud", "taud", "auditor"),
        )
        employee = await client.get(
            "/api/v1/scheduling/live", headers=auth("emp1", "t1", "employee")
        )
        assert auditor.status_code == 200
        assert employee.status_code == 403


async def test_live_includes_policy_pause_state() -> None:
    store = MemoryPolicyStore()
    policy = default_policy(now=FixedClock().now())
    await store.save(
        policy.model_copy(
            update={
                "volume": policy.volume.model_copy(
                    update={"paused_tenants": ("t1",), "global_paused": True}
                )
            }
        )
    )
    async with make_client(policy_store=store) as (_app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        response = await client.get(
            "/api/v1/scheduling/live",
            headers=auth("admin", "tadmin", "platform-admin"),
        )
        data = response.json()["data"]
        assert data["paused"] is True
        assert data["paused_tenants"] == ["t1"]
        assert data["policy_version"] == 1