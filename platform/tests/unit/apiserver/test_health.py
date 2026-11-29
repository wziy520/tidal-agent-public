"""T-01: app factory, health/readiness and Prometheus metrics."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import MemoryReadiness, memory_bundle
from tests.unit.apiserver.conftest import (
    code_dev_payload,
    make_settings,
    seed_tenant,
)


async def test_healthz_alive(client):
    response = await client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["x-request-id"]


async def test_readyz_ready(client):
    response = await client.get("/readyz")
    assert response.status_code == 200
    assert response.json()["checks"] == {"postgres": True, "redis": True}


async def test_readyz_degraded(clock):
    settings = make_settings()
    bundle = memory_bundle(
        clock=clock.now, readiness=MemoryReadiness({"postgres": False, "redis": True})
    )
    app = create_app(settings, bundle)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        response = await client.get("/readyz")
    assert response.status_code == 503
    assert response.json()["status"] == "degraded"
    assert response.json()["checks"]["postgres"] is False


async def test_metrics_prometheus_text(client):
    await client.get("/healthz")
    response = await client.get("/metrics")
    assert response.status_code == 200
    assert "text/plain" in response.headers["content-type"]
    body = response.text
    assert "tidal_api_requests_total" in body
    assert 'route="/healthz"' in body
    assert "tidal_api_request_duration_seconds" in body


async def test_app_instances_do_not_share_state(clock):
    settings = make_settings()
    bundle_one = memory_bundle(clock=clock.now)
    bundle_two = memory_bundle(clock=clock.now)
    app_one = create_app(settings, bundle_one)
    app_two = create_app(settings, bundle_two)
    async with AsyncClient(transport=ASGITransport(app=app_one), base_url="http://t") as c1:
        await seed_tenant(bundle_one, "tenant-a", "user-a")
        token = (
            await c1.post(
                "/api/v1/auth/dev-token", json={"uid": "user-a", "role": "employee"}
            )
        ).json()["data"]["token"]
        created = await c1.post(
            "/api/v1/tasks",
            json=code_dev_payload(),
            headers={"Authorization": f"Bearer {token}"},
        )
        assert created.status_code == 201
    async with AsyncClient(transport=ASGITransport(app=app_two), base_url="http://t") as c2:
        token = (
            await c2.post(
                "/api/v1/auth/dev-token", json={"uid": "user-a", "role": "employee"}
            )
        ).json()["data"]["token"]
        listing = await c2.get(
            "/api/v1/tasks", headers={"Authorization": f"Bearer {token}"}
        )
    assert listing.json()["meta"]["total"] == 0


@pytest.mark.parametrize("path", ["/healthz", "/readyz", "/metrics"])
async def test_probe_responses_are_not_enveloped(client, path):
    response = await client.get(path)
    assert "success" not in response.text or path == "/metrics"