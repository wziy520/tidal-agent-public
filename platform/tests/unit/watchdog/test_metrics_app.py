"""Watchdog metrics registry and HTTP surface."""

from __future__ import annotations

import httpx

from services.watchdog.app import create_app
from services.watchdog.metrics import WatchdogMetrics


def test_metrics__render_contains_contract_metrics() -> None:
    metrics = WatchdogMetrics()
    metrics.observe_query("ttft_p99_s", 0.05)
    metrics.signal_stale("kv_free_ratio")
    metrics.set_headroom(0.4)
    metrics.set_phase("open")
    metrics.emergency("ttft_redline")
    metrics.gate_write_failure()
    metrics.emergency_publish_failure()
    metrics.observe_cycle(1.0)
    metrics.cycle_error()
    text = metrics.render().decode()
    for name in (
        "tidal_watchdog_query_seconds",
        "tidal_watchdog_signal_stale_total",
        "tidal_headroom",
        "tidal_watchdog_gate_phase",
        "tidal_emergency_total",
        "tidal_watchdog_gate_write_failures_total",
    ):
        assert name in text


async def get(app, path: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get(path)


async def test_healthz__ok() -> None:
    response = await get(create_app("watchdog", {}), "/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "watchdog"}


async def test_readyz__degraded_when_check_fails() -> None:
    async def ok() -> bool:
        return True

    async def bad() -> bool:
        return False

    response = await get(create_app("watchdog", {"prometheus": bad, "redis": ok}), "/readyz")
    assert response.status_code == 503
    assert response.json()["checks"] == {"prometheus": False, "redis": True}


async def test_metrics_endpoint() -> None:
    metrics = WatchdogMetrics()
    response = await get(create_app("watchdog", {}, metrics=metrics), "/metrics")
    assert response.status_code == 200
    assert "tidal_watchdog_cycles_total" in response.text