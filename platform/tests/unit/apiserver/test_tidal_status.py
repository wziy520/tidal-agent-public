"""T-17a: tidal status snapshot composition and queue position auth."""

from __future__ import annotations

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import MemoryCache, memory_bundle
from tests.unit.apiserver.conftest import (
    FIXED_NOW,
    headers_for,
    make_settings,
    seed_task,
    seed_tenant,
)
from tidal.statemachine import TaskState


async def test_missing_snapshot_returns_partial_data_and_warning(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await client.get("/api/v1/tidal/status", headers=auth("u1", "t1"))
    assert response.status_code == 200
    body = response.json()
    data = body["data"]
    assert data["window"]["state"] == "CLOSED"
    assert data["window"]["open"] is False
    assert data["headroom"]["headroom"] == 0.0
    assert data["summary"]["queued"] == 0
    assert data["quota"]["daily_cpu_hours_limit"] == 200.0
    assert body["meta"]["warning"] == "snapshot_unavailable"


async def test_snapshot_and_queue_counts(client, bundle, auth, settings):
    await seed_tenant(bundle, "t1", "u1")
    await seed_task(bundle, tenant_id="t1", owner_uid="u1", state=TaskState.RUNNING)
    await seed_task(bundle, tenant_id="t1", owner_uid="u1", state=TaskState.QUEUED)
    await bundle.cache.set_json(
        settings.status_cache_key,
        {
            "ts": FIXED_NOW.isoformat(),
            "margins": {"ttft": 0.8, "tpot": 0.9},
            "headroom": 0.8,
            "window_open": True,
            "admittable": True,
            "pool_thresholds": {"default": 0.35},
            "override": "force_open",
            "next_transition": "2026-11-21T00:00:00Z",
        },
    )
    response = await client.get("/api/v1/tidal/status", headers=auth("u1", "t1"))
    body = response.json()
    data = body["data"]
    assert data["window"]["open"] is True
    assert data["window"]["state"] == "OPEN"
    assert data["headroom"]["headroom"] == 0.8
    assert data["headroom"]["admittable"] is True
    assert data["window"]["override"] == "force_open"
    assert data["window"]["next_transition"] == "2026-11-21T00:00:00Z"
    assert data["summary"]["queued"] == 1
    assert data["summary"]["running"] == 1
    assert data["quota"]["daily_cpu_hours_limit"] == 200.0
    assert "warning" not in (body["meta"] or {})


async def test_cache_outage_returns_warning(clock):
    settings = make_settings()
    bundle = memory_bundle(clock=clock.now, cache=MemoryCache(fail=True))
    app = create_app(settings, bundle)
    await seed_tenant(bundle, "t1", "u1")
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://t",
    ) as client:
        response = await client.get(
            "/api/v1/tidal/status",
            headers=headers_for(settings, clock, "u1", "t1"),
        )
    assert response.status_code == 200
    body = response.json()
    assert body["data"]["headroom"]["headroom"] == 0.0
    assert body["data"]["window"]["state"] == "CLOSED"
    assert body["meta"]["warning"] == "cache_unavailable"


async def test_queue_position_is_owner_scoped(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    await seed_tenant(bundle, "t2", "u2")
    foreign = await seed_task(bundle, tenant_id="t2", owner_uid="u2")
    response = await client.get(
        f"/api/v1/queue/position/{foreign.id}", headers=auth("u1", "t1")
    )
    assert response.status_code == 404


async def test_tenant_header_rejected_for_employee(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await client.get(
        "/api/v1/tidal/status",
        headers={**auth("u1", "t1"), "X-Tenant-Id": "t2"},
    )
    assert response.status_code == 403

async def test_invalid_snapshot_reports_warning(client, bundle, auth, settings):
    await seed_tenant(bundle, "t1", "u1")
    await bundle.cache.set_json(settings.status_cache_key, {"headroom": "nope"})
    response = await client.get("/api/v1/tidal/status", headers=auth("u1", "t1"))
    assert response.status_code == 200
    body = response.json()
    assert body["meta"]["warning"] == "snapshot_invalid"
    assert body["data"]["headroom"]["headroom"] == 0.0
    assert body["data"]["window"]["state"] == "CLOSED"
