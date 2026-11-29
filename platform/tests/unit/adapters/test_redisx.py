from __future__ import annotations

import pytest
from fakeredis import aioredis as fakeaioredis

from tidal.adapters.redisx import RedisFence, RedisLock, TokenBucket
from tidal.errors import ValidationError


@pytest.fixture
async def redis():
    client = fakeaioredis.FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


@pytest.mark.asyncio
async def test_lock__acquire_when_free(redis):
    lock = RedisLock(redis, "locks:test", ttl_s=10)
    assert await lock.acquire() is True
    assert await lock.is_held() is True
    assert await redis.pttl("locks:test") > 0


@pytest.mark.asyncio
async def test_lock__second_holder_denied(redis):
    first = RedisLock(redis, "locks:test")
    second = RedisLock(redis, "locks:test")
    assert await first.acquire() is True
    assert await second.acquire() is False


@pytest.mark.asyncio
async def test_lock__renew_only_by_owner(redis):
    lock = RedisLock(redis, "locks:test", ttl_s=10)
    await lock.acquire()
    other = RedisLock(
        redis, "locks:test", token=lock.token + "-other"
    )
    assert await lock.renew() is True
    assert await other.renew() is False


@pytest.mark.asyncio
async def test_lock__release_only_by_owner(redis):
    lock = RedisLock(redis, "locks:test")
    await lock.acquire()
    other = RedisLock(redis, "locks:test", token="someone-else")
    assert await other.release() is False
    assert await lock.release() is True
    assert await redis.get("locks:test") is None
    assert await lock.acquire() is True


@pytest.mark.asyncio
async def test_lock__invalid_ttl__validation_error(redis):
    with pytest.raises(ValidationError):
        RedisLock(redis, "locks:test", ttl_s=0)


@pytest.mark.asyncio
async def test_fence__monotonic_increment(redis):
    fence = RedisFence(redis, "tidal:scheduler:fence")
    assert [await fence.next() for _ in range(3)] == [1, 2, 3]
    other = RedisFence(redis, "tidal:other:fence")
    assert await other.next() == 1


@pytest.mark.asyncio
async def test_token_bucket__capacity_exhaustion(redis):
    bucket = TokenBucket(redis, "rl:tenant", capacity=2, refill_per_s=1.0)
    assert await bucket.try_acquire(now=1000.0) is True
    assert await bucket.try_acquire(now=1000.0) is True
    assert await bucket.try_acquire(now=1000.0) is False


@pytest.mark.asyncio
async def test_token_bucket__refills_over_time(redis):
    bucket = TokenBucket(redis, "rl:tenant", capacity=2, refill_per_s=1.0)
    assert await bucket.try_acquire(now=1000.0) is True
    assert await bucket.try_acquire(now=1000.0) is True
    assert await bucket.try_acquire(now=1000.5) is False
    assert await bucket.try_acquire(now=1001.6) is True


@pytest.mark.asyncio
async def test_token_bucket__refill_clamped_at_capacity(redis):
    bucket = TokenBucket(redis, "rl:tenant", capacity=1, refill_per_s=1.0)
    assert await bucket.try_acquire(now=1000.0) is True
    assert await bucket.try_acquire(now=2000.0) is True
    assert await bucket.try_acquire(now=2000.0) is False


@pytest.mark.asyncio
async def test_token_bucket__separate_keys_isolated(redis):
    bucket = TokenBucket(redis, "rl:a", capacity=1, refill_per_s=1.0)
    other = TokenBucket(redis, "rl:b", capacity=1, refill_per_s=1.0)
    assert await bucket.try_acquire(now=1000.0) is True
    assert await bucket.try_acquire(now=1000.0) is False
    assert await other.try_acquire(now=1000.0) is True


@pytest.mark.asyncio
async def test_token_bucket__amount_over_capacity__denied(redis):
    bucket = TokenBucket(redis, "rl:a", capacity=1, refill_per_s=1.0)
    assert await bucket.try_acquire(amount=2.0, now=1000.0) is False


@pytest.mark.asyncio
async def test_token_bucket__invalid_config_and_amount(redis):
    with pytest.raises(ValidationError):
        TokenBucket(redis, "rl:a", capacity=0, refill_per_s=1.0)
    with pytest.raises(ValidationError):
        TokenBucket(redis, "rl:a", capacity=1, refill_per_s=0.0)
    bucket = TokenBucket(redis, "rl:a", capacity=1, refill_per_s=1.0)
    with pytest.raises(ValidationError):
        await bucket.try_acquire(amount=0)


@pytest.mark.asyncio
async def test_lock__empty_key__validation_error(redis):
    with pytest.raises(ValidationError):
        RedisLock(redis, "")


@pytest.mark.asyncio
async def test_lock__key_property(redis):
    lock = RedisLock(redis, "locks:key")
    assert lock.key == "locks:key"


@pytest.mark.asyncio
async def test_fence__empty_key__validation_error(redis):
    with pytest.raises(ValidationError):
        RedisFence(redis, "")


@pytest.mark.asyncio
async def test_token_bucket__empty_key__validation_error(redis):
    with pytest.raises(ValidationError):
        TokenBucket(redis, "", capacity=1, refill_per_s=1.0)


@pytest.mark.asyncio
async def test_token_bucket__uses_redis_time_when_not_injected(redis):
    bucket = TokenBucket(redis, "rl:clock", capacity=1, refill_per_s=1.0)
    assert await bucket.try_acquire() is True
    assert await bucket.try_acquire() is False
