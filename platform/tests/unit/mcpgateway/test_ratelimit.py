"""MCP-T12: tenant/server/discovery token buckets (RED first)."""

from __future__ import annotations

import pytest

from services.mcpgateway.ratelimit import McpRateLimiter, RateLimitUnavailable

from .conftest import RecordingMetrics


def _limiter(redis, **overrides) -> McpRateLimiter:
    data = {
        "rps": 0.001,
        "burst": 2,
        "server_rps": 0.001,
        "server_burst": 100,
        "discovery_rps": 0.001,
        "discovery_burst": 10,
        "fail_open": True,
    }
    data.update(overrides)
    return McpRateLimiter(redis, **data)


class BrokenRedis:
    def register_script(self, script):  # noqa: ARG002
        async def call(**_kwargs):
            raise ConnectionError("redis down")

        return call


@pytest.mark.asyncio
async def test_tenant_bucket_burst_then_denied(redis):
    limiter = _limiter(redis, burst=2)
    first = await limiter.check_call("tenant-a", "github", now_ms=1000)
    second = await limiter.check_call("tenant-a", "github", now_ms=1000)
    third = await limiter.check_call("tenant-a", "github", now_ms=1000)

    assert first.allowed is True
    assert second.allowed is True
    assert third.allowed is False
    assert third.retry_after_ms > 0


@pytest.mark.asyncio
async def test_different_tenants_have_separate_buckets(redis):
    limiter = _limiter(redis, burst=1, server_burst=100)
    assert (await limiter.check_call("tenant-a", "github", now_ms=1000)).allowed is True
    assert (await limiter.check_call("tenant-a", "github", now_ms=1000)).allowed is False
    assert (await limiter.check_call("tenant-b", "github", now_ms=1000)).allowed is True


@pytest.mark.asyncio
async def test_server_global_bucket_blocks_every_tenant(redis):
    limiter = _limiter(redis, burst=100, server_burst=1)
    assert (await limiter.check_call("tenant-a", "github", now_ms=1000)).allowed is True
    denied = await limiter.check_call("tenant-b", "github", now_ms=1000)
    assert denied.allowed is False
    assert denied.retry_after_ms > 0


@pytest.mark.asyncio
async def test_discovery_bucket_is_independent(redis):
    limiter = _limiter(redis, discovery_burst=1, burst=100, server_burst=100)
    assert (await limiter.check_discovery("tenant-a", "github", now_ms=1000)).allowed is True
    assert (await limiter.check_discovery("tenant-a", "github", now_ms=1000)).allowed is False
    # discovery exhaustion must not consume call buckets
    assert (await limiter.check_call("tenant-a", "github", now_ms=1000)).allowed is True


@pytest.mark.asyncio
async def test_redis_failure_fail_open_and_degraded_metric():
    metrics = RecordingMetrics()
    limiter = McpRateLimiter(
        BrokenRedis(),
        rps=1,
        burst=1,
        server_rps=1,
        server_burst=1,
        discovery_rps=1,
        discovery_burst=1,
        fail_open=True,
        metrics=metrics,
    )
    result = await limiter.check_call("tenant-a", "github")
    assert result.allowed is True
    assert any(call[0] == "ratelimit_degraded" for call in metrics.calls)


@pytest.mark.asyncio
async def test_redis_failure_fail_closed_raises():
    limiter = McpRateLimiter(
        BrokenRedis(),
        rps=1,
        burst=1,
        server_rps=1,
        server_burst=1,
        discovery_rps=1,
        discovery_burst=1,
        fail_open=False,
    )
    with pytest.raises(RateLimitUnavailable):
        await limiter.check_call("tenant-a", "github")


@pytest.mark.asyncio
async def test_denials_are_counted(redis):
    metrics = RecordingMetrics()
    limiter = _limiter(redis, burst=1)
    limiter._metrics = metrics
    await limiter.check_call("tenant-a", "github", now_ms=1000)
    await limiter.check_call("tenant-a", "github", now_ms=1000)
    assert any(call[0] == "ratelimit_denied" for call in metrics.calls)