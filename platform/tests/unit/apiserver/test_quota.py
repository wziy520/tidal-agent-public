"""T-12: soft quota never rejects; hard quotas map to stable 4xx codes."""

from __future__ import annotations

from contextlib import asynccontextmanager

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import MemoryCache, memory_bundle
from tests.unit.apiserver.conftest import (
    code_dev_payload,
    headers_for,
    make_settings,
    seed_task,
    seed_tenant,
    seed_usage,
)


@asynccontextmanager
async def custom_app(clock, cache=None, **overrides):
    settings = make_settings(**overrides)
    bundle = memory_bundle(clock=clock.now, cache=cache)
    app = create_app(settings, bundle)
    await seed_tenant(bundle, "t1", "u1")
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://t",
    ) as client:
        yield settings, bundle, client


async def _submit(client, headers, **overrides):
    return await client.post(
        "/api/v1/tasks", json=code_dev_payload(**overrides), headers=headers
    )


async def test_rate_limit_is_429_rate_limited(clock):
    async with custom_app(clock, submit_rate_per_min=1) as (settings, bundle, client):
        headers = headers_for(settings, clock, "u1", "t1")
        first = await _submit(client, headers)
        second = await _submit(client, headers)
        assert first.status_code == 201
        assert second.status_code == 429
        assert second.json()["error"]["code"] == "RATE_LIMITED"
        entries, _ = await bundle.audits.query(None, 1, 50)
        rejected = [entry for entry in entries if entry.action == "quota.rejected"]
        assert rejected[0].payload["reason"] == "submit_rate_per_min"


async def test_queue_depth_limit(clock):
    async with custom_app(clock, max_queue_depth_per_tenant=1) as (
        settings,
        bundle,
        client,
    ):
        await seed_task(bundle, tenant_id="t1", owner_uid="other")
        headers = headers_for(settings, clock, "u1", "t1")
        response = await _submit(client, headers)
        assert response.status_code == 429
        assert response.json()["error"]["code"] == "QUOTA_EXCEEDED"


async def test_per_task_cpu_limit(clock):
    async with custom_app(clock, max_task_cpu=4.0) as (settings, bundle, client):
        headers = headers_for(settings, clock, "u1", "t1")
        response = await _submit(client, headers, est_cpu=6.0)
        assert response.status_code == 429
        assert response.json()["error"]["code"] == "QUOTA_EXCEEDED"
        entries, _ = await bundle.audits.query(None, 1, 50)
        rejected = [entry for entry in entries if entry.action == "quota.rejected"]
        assert rejected[0].payload["reason"] == "max_task_cpu"


async def test_per_task_memory_limit(clock):
    async with custom_app(clock, max_task_mem_gb=8.0) as (settings, bundle, client):
        headers = headers_for(settings, clock, "u1", "t1")
        response = await _submit(client, headers, est_mem_gb=16.0)
        assert response.status_code == 429
        assert response.json()["error"]["code"] == "QUOTA_EXCEEDED"


async def test_suspended_tenant_is_403_and_audits(clock):
    async with custom_app(clock) as (settings, bundle, client):
        from tidal.models import TenantQuota

        await seed_tenant(
            bundle, "tsusp", "u1", status="suspended", quota=TenantQuota()
        )
        headers = headers_for(settings, clock, "u1", "tsusp")
        response = await _submit(client, headers)
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "FORBIDDEN"


async def test_soft_quota_never_rejects(clock):
    async with custom_app(clock) as (settings, bundle, client):
        await seed_usage(bundle, "t1", cpu_seconds=1_000_000)
        headers = headers_for(settings, clock, "u1", "t1")
        response = await _submit(client, headers, priority=100)
        assert response.status_code == 201
        assert response.headers["x-tidal-quota-state"] == "soft_exceeded"
        assert response.json()["data"]["priority"] == 90


async def test_cache_outage_degrades_open_and_sets_metric(clock):
    cache = MemoryCache(fail=True)
    async with custom_app(clock, cache=cache, submit_rate_per_min=1) as (
        settings,
        bundle,
        client,
    ):
        headers = headers_for(settings, clock, "u1", "t1")
        response = await _submit(client, headers)
        assert response.status_code == 201
        entries, _ = await bundle.audits.query(None, 1, 50)
        actions = [entry.action for entry in entries]
        assert "ratelimit.degraded" in actions
        metrics = await client.get("/metrics")
        assert "tidal_ratelimit_degraded_total 1.0" in metrics.text