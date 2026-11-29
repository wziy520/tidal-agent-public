"""Real Redis integration (skipped unless TIDAL_TEST_REDIS_URL is set).

Exercises the Lua-backed primitives in :mod:`tidal.adapters.redisx` against a
real server: distributed lock ownership under concurrency, monotonic fencing
tokens across clients, and the atomic token-bucket refill.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
import redis.asyncio as aioredis

from tidal.adapters.redisx import RedisFence, RedisLock, TokenBucket

URL = os.environ.get("TIDAL_TEST_REDIS_URL")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not URL, reason="TIDAL_TEST_REDIS_URL is not configured"),
]


@pytest.fixture
async def clients():
    first = aioredis.from_url(URL or "", decode_responses=True)
    second = aioredis.from_url(URL or "", decode_responses=True)
    yield first, second
    for client in (first, second):
        await client.aclose()


@pytest.fixture
def key() -> str:
    return f"it:{uuid.uuid4().hex}"


async def test_lock_has_single_holder_across_clients(clients, key):
    first, second = clients
    lock_a = RedisLock(first, f"{key}:lock", ttl_s=5)
    lock_b = RedisLock(second, f"{key}:lock", ttl_s=5)

    assert await lock_a.acquire() is True
    assert await lock_b.acquire() is False
    assert await lock_a.is_held() is True

    # A non-owner must not renew or release the lock.
    assert await lock_b.renew() is False
    assert await lock_b.release() is False
    assert await lock_a.is_held() is True

    assert await lock_a.release() is True
    assert await lock_b.acquire() is True


async def test_lock_ttl_expires_and_can_be_reacquired(clients, key):
    first, second = clients
    lock = RedisLock(first, f"{key}:ttl", ttl_s=0.2)
    assert await lock.acquire() is True

    await asyncio.sleep(0.35)
    assert await lock.is_held() is False
    assert await RedisLock(second, f"{key}:ttl", ttl_s=1).acquire() is True


async def test_fence_is_monotonic_across_clients(clients, key):
    first, second = clients
    fence_a = RedisFence(first, f"{key}:fence")
    fence_b = RedisFence(second, f"{key}:fence")

    values = [await fence_a.next(), await fence_b.next(), await fence_a.next()]
    assert values == [1, 2, 3]
    assert values == sorted(values)


async def test_token_bucket_drains_then_refills(clients, key):
    first, second = clients
    bucket_a = TokenBucket(first, f"{key}:bucket", capacity=3, refill_per_s=1)
    bucket_b = TokenBucket(second, f"{key}:bucket", capacity=3, refill_per_s=1)

    now = 1_000.0
    assert await bucket_a.try_acquire(2, now=now) is True
    # Second client shares the bucket state stored in Redis.
    assert await bucket_b.try_acquire(2, now=now) is False
    assert await bucket_b.try_acquire(1, now=now) is True
    # Refill is capped at capacity after a long idle period.
    assert await bucket_a.try_acquire(3, now=now + 100) is True
    assert await bucket_b.try_acquire(1, now=now + 100) is False