"""S-09: scheduler metrics registry and health/readiness endpoints."""

from __future__ import annotations

import httpx
import pytest

from services.scheduler.app import create_app
from services.scheduler.metrics import SchedulerMetrics


def test_metrics__render_contains_contract_metrics() -> None:
    metrics = SchedulerMetrics()
    metrics.observe_cycle(0.25)
    metrics.set_leader(True)
    metrics.set_admission_batch(17)
    metrics.set_queue_claimed(10)
    metrics.launch_failure()
    metrics.launch_success()
    metrics.preemption_signaled(2)
    metrics.cq_patch("applied")
    metrics.set_queue_depth("tenant-1", 5)
    metrics.set_headroom(0.4)
    metrics.set_phase("open")
    metrics.cycle_error()
    text = metrics.render().decode()
    for name in (
        "tidal_scheduler_cycle_seconds",
        "tidal_scheduler_admission_batch",
        "tidal_scheduler_queue_claimed_total",
        "tidal_scheduler_launch_failures_total",
        "tidal_scheduler_cq_patch_total",
        "tidal_scheduler_leader_is_leader",
        "tidal_queue_depth",
        "tidal_headroom",
        "tidal_scheduler_gate_phase",
    ):
        assert name in text


async def get(app, path: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get(path)


async def test_healthz__always_ok() -> None:
    app = create_app("scheduler", {})
    response = await get(app, "/healthz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["service"] == "scheduler"


async def test_readyz__all_checks_pass() -> None:
    async def ok() -> bool:
        return True

    app = create_app("scheduler", {"pg": ok, "redis": ok})
    response = await get(app, "/readyz")
    assert response.status_code == 200
    assert response.json()["checks"] == {"pg": True, "redis": True}


async def test_readyz__one_check_fails__503() -> None:
    async def ok() -> bool:
        return True

    async def bad() -> bool:
        return False

    app = create_app("scheduler", {"pg": ok, "gate": bad})
    response = await get(app, "/readyz")
    assert response.status_code == 503
    assert response.json()["checks"] == {"pg": True, "gate": False}


async def test_readyz__check_raises__degraded_503() -> None:
    async def boom() -> bool:
        raise RuntimeError("db down")

    app = create_app("scheduler", {"pg": boom})
    response = await get(app, "/readyz")
    assert response.status_code == 503
    assert response.json()["checks"]["pg"] is False


async def test_metrics_endpoint__renders_registry() -> None:
    metrics = SchedulerMetrics()
    app = create_app("scheduler", {}, metrics=metrics)
    response = await get(app, "/metrics")
    assert response.status_code == 200
    assert "tidal_scheduler_cycle_seconds" in response.text


async def test_metrics_endpoint__absent_registry__placeholder() -> None:
    app = create_app("scheduler", {})
    response = await get(app, "/metrics")
    assert response.status_code == 200


@pytest.mark.parametrize("path", ["/healthz", "/readyz", "/metrics"])
def test_routes_registered(path: str) -> None:
    app = create_app("scheduler", {})
    assert path in {route.path for route in app.routes}