"""MGW-T09: token budget and daily tenant quota gates (RED first)."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import fakeredis.aioredis
import pytest

from services.modelgateway.quota import (
    BudgetExceeded,
    BudgetUnavailable,
    DailyQuotaGuard,
    TokenBudgetGuard,
)
from tidal.adapters.memory import MemoryUsageRepo
from tidal.errors import QuotaExceeded
from tidal.models import UsageRecord

SHANGHAI = ZoneInfo("Asia/Shanghai")


@pytest.fixture
async def redis():
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


@pytest.mark.asyncio
async def test_token_budget_blocks_at_limit(redis):
    guard = TokenBudgetGuard(redis)
    assert (await guard.check("task-1", 100)).allowed is True
    await guard.add("task-1", 100)
    result = await guard.check("task-1", 100)
    assert result.allowed is False
    assert result.code == "token_budget_exceeded"


@pytest.mark.asyncio
async def test_token_budget_disabled_below_limit_and_after_increment(redis):
    guard = TokenBudgetGuard(redis)
    await guard.add("task-1", 40)
    assert (await guard.check("task-1", 100)).allowed is True
    assert await guard.check("task-1", None) == guard.unlimited()


@pytest.mark.asyncio
async def test_token_budget_redis_failure_is_fail_closed():
    class BrokenRedis:
        async def get(self, key):  # noqa: ARG002
            raise ConnectionError("down")

        async def incrby(self, key, amount):  # noqa: ARG002
            raise ConnectionError("down")

    guard = TokenBudgetGuard(BrokenRedis())
    result = await guard.check("task-1", 1)
    assert result.allowed is False
    assert result.code == "budget_unavailable"


@pytest.mark.asyncio
async def test_token_budget_explicit_open_mode_still_allowed():
    class BrokenRedis:
        async def get(self, key):  # noqa: ARG002
            raise ConnectionError("down")

    guard = TokenBudgetGuard(BrokenRedis(), fail_mode="open")
    assert (await guard.check("task-1", 1)).allowed is True


class CountingUsageRepo(MemoryUsageRepo):
    def __init__(self) -> None:
        super().__init__()
        self.daily_calls = 0

    async def daily_totals(self, tenant_id, day):
        self.daily_calls += 1
        return await super().daily_totals(tenant_id, day)


def _fixed_clock(now: datetime):
    return lambda: now


@pytest.mark.asyncio
async def test_daily_quota_rejects_at_limit(redis):
    repo = CountingUsageRepo()
    await repo.record(
        UsageRecord(
            tenant_id="tenant-1",
            task_id="t",
            ts=datetime(2026, 11, 22, 1, 0, tzinfo=UTC),
            tokens=100,
        )
    )
    guard = DailyQuotaGuard(
        repo,
        redis,
        daily_limit=100,
        clock=_fixed_clock(datetime(2026, 11, 22, 12, 0, tzinfo=SHANGHAI)),
    )
    with pytest.raises(QuotaExceeded) as exc:
        await guard.check("tenant-1")
    assert exc.value.code == "quota_exceeded"
    assert 1 <= exc.value.retry_after_s <= 86400


@pytest.mark.asyncio
async def test_daily_quota_cache_avoids_repeated_repo_reads(redis):
    repo = CountingUsageRepo()
    guard = DailyQuotaGuard(
        repo,
        redis,
        daily_limit=1000,
        clock=_fixed_clock(datetime(2026, 11, 22, 12, 0, tzinfo=SHANGHAI)),
    )
    await guard.check("tenant-1")
    await guard.check("tenant-1")
    assert repo.daily_calls == 1


@pytest.mark.asyncio
async def test_daily_quota_redis_failure_is_fail_closed_by_default():
    class BrokenRedis:
        async def get(self, key):  # noqa: ARG002
            raise ConnectionError("down")

        async def set(self, *args, **kwargs):  # noqa: ARG002
            raise ConnectionError("down")

    repo = CountingUsageRepo()
    guard = DailyQuotaGuard(
        repo,
        BrokenRedis(),
        daily_limit=1000,
        clock=_fixed_clock(datetime(2026, 11, 22, 12, 0, tzinfo=SHANGHAI)),
    )
    with pytest.raises(BudgetUnavailable) as exc:
        await guard.check("tenant-1")
    assert exc.value.code == "budget_unavailable"
    assert exc.value.http_status == 503
    assert repo.daily_calls == 0


@pytest.mark.asyncio
async def test_daily_quota_redis_failure_falls_back_to_repo_when_explicit():
    class BrokenRedis:
        async def get(self, key):  # noqa: ARG002
            raise ConnectionError("down")

        async def set(self, *args, **kwargs):  # noqa: ARG002
            raise ConnectionError("down")

    repo = CountingUsageRepo()
    guard = DailyQuotaGuard(
        repo,
        BrokenRedis(),
        daily_limit=1000,
        degrade_to_usage_repo=True,
        clock=_fixed_clock(datetime(2026, 11, 22, 12, 0, tzinfo=SHANGHAI)),
    )
    await guard.check("tenant-1")
    await guard.check("tenant-1")
    assert repo.daily_calls == 2


@pytest.mark.asyncio
async def test_daily_quota_repo_failure_is_fail_closed_even_when_degraded():
    class BrokenRedis:
        async def get(self, key):  # noqa: ARG002
            raise ConnectionError("down")

        async def set(self, *args, **kwargs):  # noqa: ARG002
            raise ConnectionError("down")

    class BrokenRepo:
        async def daily_totals(self, tenant_id, day):  # noqa: ARG002
            raise RuntimeError("pg down")

    guard = DailyQuotaGuard(
        BrokenRepo(),
        BrokenRedis(),
        daily_limit=1000,
        degrade_to_usage_repo=True,
        clock=_fixed_clock(datetime(2026, 11, 22, 12, 0, tzinfo=SHANGHAI)),
    )
    with pytest.raises(BudgetUnavailable):
        await guard.check("tenant-1")


@pytest.mark.asyncio
async def test_budget_exceeded_error_carries_code():
    exc = BudgetExceeded()
    assert exc.code == "token_budget_exceeded"