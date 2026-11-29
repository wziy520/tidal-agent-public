"""E7a: platform-admin scheduling policy API, pause/resume, RBAC and audit."""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from services.scheduler.policy_store import MemoryPolicyStore
from tests.unit.apiserver.conftest import (
    FixedClock,
    headers_for,
    make_settings,
)

SETTINGS = make_settings()


def auth(uid: str, tenant_id: str, role: str = "employee") -> dict[str, str]:
    return headers_for(SETTINGS, FixedClock(), uid, tenant_id, role)


@asynccontextmanager
async def make_client(*, store=None):
    clock = FixedClock()
    bundle = memory_bundle(clock=clock.now)
    policy_store = store or MemoryPolicyStore()
    app = create_app(
        SETTINGS, bundle, scheduling_policy_store=policy_store
    )
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        yield app, bundle, policy_store, client


def policy_body(**overrides):
    body = {
        "priority_bands": [
            {"name": "P0", "weight": 100.0, "match": {"priority_min": 90}},
            {"name": "P1", "weight": 50.0, "match": {"priority_min": 50}},
            {"name": "P2", "weight": 10.0, "match": {}},
        ],
        "task_type_defaults": {"code_dev": 1},
        "bu_weights": {"gpu": 2.0},
        "volume": {
            "global_concurrency_cap": 100,
            "admission_rate_per_cycle": 20,
            "cycle_interval_s": 5,
            "density_cap_per_node": 48,
            "batch_max": 100,
        },
        "mode": "enforce",
    }
    body.update(overrides)
    return body


async def test_get_default_policy_for_platform_admin() -> None:
    async with make_client() as (_app, _bundle, _store, client):
        response = await client.get(
            "/api/v1/admin/scheduling-policy",
            headers=auth("admin", "tadmin", "platform-admin"),
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["version"] == 0
        assert [band["name"] for band in data["priority_bands"]] == ["P0", "P1", "P2"]
        assert data["volume"]["global_concurrency_cap"] == 10000


@pytest.mark.parametrize("role", ["employee", "tenant-admin", "auditor"])
async def test_only_platform_admin_can_read_or_edit(role: str) -> None:
    async with make_client() as (_app, _bundle, _store, client):
        headers = auth("someone", "t1", role)
        read = await client.get("/api/v1/admin/scheduling-policy", headers=headers)
        write = await client.put(
            "/api/v1/admin/scheduling-policy", json=policy_body(), headers=headers
        )
        assert read.status_code == 403
        assert write.status_code == 403
        assert write.json()["error"]["code"] == "FORBIDDEN"


async def test_put_bumps_version_and_writes_audit() -> None:
    async with make_client() as (app, _bundle, store, client):
        headers = auth("admin", "tadmin", "platform-admin")
        first = await client.put(
            "/api/v1/admin/scheduling-policy", json=policy_body(), headers=headers
        )
        assert first.status_code == 200
        saved = first.json()["data"]
        assert saved["version"] == 1
        assert saved["updated_by"] == "admin"
        assert saved["volume"]["admission_rate_per_cycle"] == 20
        assert (await store.load()).version == 1  # type: ignore[union-attr]

        second = await client.put(
            "/api/v1/admin/scheduling-policy",
            json={**policy_body(), "expected_version": 1},
            headers=headers,
        )
        assert second.status_code == 200
        assert second.json()["data"]["version"] == 2

        entries, _ = await app.state.audit_service.query(
            tenant_id=None, action="scheduling.policy.updated", page=1, limit=10
        )
        assert len(entries) == 2
        # Audit queries return newest first.
        assert entries[0].payload["version"] == 2
        assert entries[0].actor == "admin"


async def test_put_accepts_console_roundtrip_document() -> None:
    """The console PUTs the GET document back; metadata must not 400."""

    async with make_client() as (_app, _bundle, store, client):
        headers = auth("admin", "tadmin", "platform-admin")
        first = await client.put(
            "/api/v1/admin/scheduling-policy", json=policy_body(), headers=headers
        )
        current = first.json()["data"]
        current["volume"] = {
            **current["volume"],
            "per_tenant_overrides": {"t1": {"max_concurrent": 3, "rate": 2}},
        }
        saved = await client.put(
            "/api/v1/admin/scheduling-policy", json=current, headers=headers
        )
        assert saved.status_code == 200
        data = saved.json()["data"]
        assert data["version"] == 2
        assert data["volume"]["per_tenant_overrides"]["t1"] == {
            "max_concurrent": 3,
            "rate": 2,
        }
        loaded = await store.load()
        assert loaded is not None
        assert loaded.volume.tenant_rate("t1") == 2


async def test_put_version_conflict_is_409() -> None:
    async with make_client() as (_app, _bundle, _store, client):
        headers = auth("admin", "tadmin", "platform-admin")
        await client.put(
            "/api/v1/admin/scheduling-policy",
            json={**policy_body(), "expected_version": 0},
            headers=headers,
        )
        conflict = await client.put(
            "/api/v1/admin/scheduling-policy",
            json={**policy_body(), "expected_version": 0},
            headers=headers,
        )
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "CONFLICT"


async def test_put_rejects_invalid_bands() -> None:
    async with make_client() as (_app, _bundle, _store, client):
        response = await client.put(
            "/api/v1/admin/scheduling-policy",
            json=policy_body(
                priority_bands=[
                    {"name": "P0", "weight": 0.0, "match": {}},
                ]
            ),
            headers=auth("admin", "tadmin", "platform-admin"),
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_pause_and_resume_global() -> None:
    async with make_client() as (_app, _bundle, store, client):
        headers = auth("admin", "tadmin", "platform-admin")
        paused = await client.post(
            "/api/v1/admin/scheduling/pause", json={"global": True}, headers=headers
        )
        assert paused.status_code == 200
        payload = paused.json()["data"]
        assert payload["global_paused"] is True
        assert payload["paused_tenants"] == []
        current = await store.load()
        assert current is not None and current.volume.global_paused is True
        assert current.version == 1

        resumed = await client.post(
            "/api/v1/admin/scheduling/resume", json={"global": True}, headers=headers
        )
        assert resumed.status_code == 200
        current = await store.load()
        assert current is not None and current.volume.global_paused is False


async def test_pause_and_resume_tenant_with_drain() -> None:
    async with make_client() as (_app, _bundle, store, client):
        headers = auth("admin", "tadmin", "platform-admin")
        paused = await client.post(
            "/api/v1/admin/scheduling/pause",
            json={"tenant_id": "t1", "drain": True},
            headers=headers,
        )
        assert paused.status_code == 200
        assert paused.json()["data"]["paused_tenants"] == ["t1"]
        current = await store.load()
        assert current is not None
        assert "t1" in current.volume.paused_tenants
        assert current.volume.drain_on_pause is True

        resumed = await client.post(
            "/api/v1/admin/scheduling/resume",
            json={"tenant_id": "t1"},
            headers=headers,
        )
        assert resumed.status_code == 200
        current = await store.load()
        assert current is not None and "t1" not in current.volume.paused_tenants


async def test_pause_requires_exactly_one_scope() -> None:
    async with make_client() as (_app, _bundle, _store, client):
        headers = auth("admin", "tadmin", "platform-admin")
        neither = await client.post(
            "/api/v1/admin/scheduling/pause", json={}, headers=headers
        )
        both = await client.post(
            "/api/v1/admin/scheduling/pause",
            json={"global": True, "tenant_id": "t1"},
            headers=headers,
        )
        assert neither.status_code == 400
        assert both.status_code == 400


async def test_pause_is_audited_with_scope_and_drain() -> None:
    async with make_client() as (app, _bundle, _store, client):
        headers = auth("admin", "tadmin", "platform-admin")
        await client.post(
            "/api/v1/admin/scheduling/pause",
            json={"tenant_id": "t1", "drain": True},
            headers=headers,
        )
        entries, _ = await app.state.audit_service.query(
            tenant_id=None, action="scheduling.paused", page=1, limit=10
        )
        assert entries and entries[0].payload["tenant_id"] == "t1"
        assert entries[0].payload["drain"] is True


async def test_put_preserves_existing_pause_state() -> None:
    async with make_client() as (_app, _bundle, store, client):
        headers = auth("admin", "tadmin", "platform-admin")
        await client.post(
            "/api/v1/admin/scheduling/pause",
            json={"tenant_id": "t1"},
            headers=headers,
        )
        edited = await client.put(
            "/api/v1/admin/scheduling-policy",
            json=policy_body(volume={**policy_body()["volume"], "batch_max": 7}),
            headers=headers,
        )
        assert edited.status_code == 200
        current = await store.load()
        assert current is not None
        assert current.volume.batch_max == 7
        assert "t1" in current.volume.paused_tenants