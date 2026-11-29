"""S-01: Redis leader election with owner-checked renew and fencing token."""

from __future__ import annotations

import fakeredis.aioredis
import pytest

from services.scheduler.leader import SchedulerLeader


@pytest.fixture
async def redis():
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


def leader(redis, **kwargs) -> SchedulerLeader:
    defaults = dict(
        key="tidal:scheduler:leader",
        ttl_s=15,
        fence_key="tidal:scheduler:fence",
        instance_id="node-a",
        boot_id="boot-1",
    )
    defaults.update(kwargs)
    return SchedulerLeader(redis, **defaults)


async def test_acquire_free_lock__becomes_leader_with_fence(redis) -> None:
    ldr = leader(redis)
    assert ldr.is_leader is False
    assert await ldr.try_acquire() is True
    assert ldr.is_leader is True
    assert ldr.fence == 1
    assert ldr.owner == "node-a:boot-1"
    assert 0 < await redis.pttl("tidal:scheduler:leader") <= 15_000


async def test_second_instance__cannot_acquire(redis) -> None:
    first = leader(redis)
    second = leader(redis, instance_id="node-b", boot_id="boot-2")
    assert await first.try_acquire() is True
    assert await second.try_acquire() is False
    assert second.is_leader is False


async def test_owner_renew_extends_ttl(redis) -> None:
    ldr = leader(redis)
    await ldr.try_acquire()
    await redis.pexpire("tidal:scheduler:leader", 1000)
    assert await ldr.renew() is True
    assert await redis.pttl("tidal:scheduler:leader") > 1000
    assert ldr.is_leader is True


async def test_renew_after_steal__degrades(redis) -> None:
    ldr = leader(redis)
    await ldr.try_acquire()
    await redis.set("tidal:scheduler:leader", "node-b:boot-2")
    assert await ldr.renew() is False
    assert ldr.is_leader is False
    assert await ldr.confirm() is False


async def test_confirm__held_vs_not_held(redis) -> None:
    ldr = leader(redis)
    await ldr.try_acquire()
    assert await ldr.confirm() is True
    await redis.set("tidal:scheduler:leader", "other")
    assert await ldr.confirm() is False
    assert ldr.is_leader is False


async def test_release_then_reacquire_by_other_increments_fence(redis) -> None:
    first = leader(redis)
    second = leader(redis, instance_id="node-b", boot_id="boot-2")
    assert await first.try_acquire() is True
    assert await first.release() is True
    assert first.is_leader is False
    assert await second.try_acquire() is True
    assert second.fence == 2


async def test_release_when_not_leader__false(redis) -> None:
    ldr = leader(redis)
    assert await ldr.release() is False


async def test_try_acquire_when_already_leader__renews(redis) -> None:
    ldr = leader(redis)
    await ldr.try_acquire()
    assert await ldr.try_acquire() is True
    assert ldr.fence == 1


async def test_different_boot_id__distinct_owner(redis) -> None:
    first = leader(redis)
    restarted = leader(redis, boot_id="boot-2")
    await first.try_acquire()
    assert await restarted.try_acquire() is False
    assert restarted.owner != first.owner
    await first.release()
    assert await restarted.try_acquire() is True