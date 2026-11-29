"""MGW-T07: Redis Lua token bucket (RED first)."""

from __future__ import annotations

import asyncio

import pytest
from fakeredis import aioredis as fakeaioredis

from services.modelgateway.ratelimit import (
    RateLimitUnavailable,
    RedisTokenBucket,
    TenantRateLimiter,
)


class RecordingMetrics:
    def __init__(self) -> None:
        self.degraded = 0
        self.denied = 0

    def ratelimit_degraded(self) -> None:
        self.degraded += 1

    def ratelimit_denied(self, tenant: str) -> None:  # noqa: ARG002
        self.denied += 1


@pytest.fixture
async def redis():
    client = fakeaioredis.FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


@pytest.mark.asyncio
async def test_burst_then_denied_with_retry_after(redis):
    bucket = RedisTokenBucket(redis, "mgw:rl:t1", capacity=2, refill_per_s=1.0)
    first = await bucket.acquire(now_ms=1_000_000)
    second = await bucket.acquire(now_ms=1_000_000)
    third = await bucket.acquire(now_ms=1_000_000)

    assert (first.allowed, first.remaining) == (True, 1)
    assert (second.allowed, second.remaining) == (True, 0)
    assert third.allowed is False
    assert third.retry_after_ms >= 1000
    assert third.remaining == 0


@pytest.mark.asyncio
async def test_refill_after_one_second(redis):
    bucket = RedisTokenBucket(redis, "mgw:rl:t1", capacity=1, refill_per_s=1.0)
    assert (await bucket.acquire(now_ms=1000)).allowed is True
    assert (await bucket.acquire(now_ms=1000)).allowed is False
    assert (await bucket.acquire(now_ms=2000)).allowed is True


@pytest.mark.asyncio
async def test_refill_clamped_at_capacity(redis):
    bucket = RedisTokenBucket(redis, "mgw:rl:t1", capacity=2, refill_per_s=10.0)
    await bucket.acquire(now_ms=1000)
    result = await bucket.acquire(now_ms=100_000)
    assert result.allowed is True
    assert result.remaining == 1


@pytest.mark.asyncio
async def test_concurrent_race_yields_exactly_one_winner(redis):
    bucket = RedisTokenBucket(redis, "mgw:rl:race", capacity=1, refill_per_s=0.001)
    results = await asyncio.gather(
        *(bucket.acquire(now_ms=5000) for _ in range(20))
    )
    assert sum(1 for result in results if result.allowed) == 1


@pytest.mark.asyncio
async def test_tenant_limiter_resolves_independent_keys(redis):
    limiter = TenantRateLimiter(redis, rps=0.001, burst=1, fail_open=True)
    assert (await limiter.check("tenant-a", now_ms=1000)).allowed is True
    assert (await limiter.check("tenant-a", now_ms=1000)).allowed is False
    assert (await limiter.check("tenant-b", now_ms=1000)).allowed is True


@pytest.mark.asyncio
async def test_redis_failure_fail_open_marks_degraded():
    class BrokenRedis:
        def register_script(self, script):  # noqa: ARG002
            async def call(**_kwargs):
                raise ConnectionError("redis down")

            return call

    metrics = RecordingMetrics()
    limiter = TenantRateLimiter(BrokenRedis(), rps=1, burst=1, fail_open=True, metrics=metrics)
    result = await limiter.check("tenant-a", now_ms=1000)
    assert result.allowed is True
    assert metrics.degraded == 1


@pytest.mark.asyncio
async def test_redis_failure_fail_closed_raises():
    class BrokenRedis:
        def register_script(self, script):  # noqa: ARG002
            async def call(**_kwargs):
                raise ConnectionError("redis down")

            return call

    limiter = TenantRateLimiter(BrokenRedis(), rps=1, burst=1, fail_open=False)
    with pytest.raises(RateLimitUnavailable):
        await limiter.check("tenant-a")


@pytest.mark.asyncio
async def test_invalid_bucket_config():
    from tidal.errors import ValidationError

    class DummyRedis:
        def register_script(self, script):  # noqa: ARG002
            return None

    with pytest.raises(ValidationError):
        RedisTokenBucket(DummyRedis(), "k", capacity=0, refill_per_s=1)
    with pytest.raises(ValidationError):
        RedisTokenBucket(DummyRedis(), "k", capacity=1, refill_per_s=0)