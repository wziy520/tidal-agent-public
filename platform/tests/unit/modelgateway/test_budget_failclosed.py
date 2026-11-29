"""E3-T1/T4: budget checks are fail-closed, circuit-broken and layered (RED)."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from services.modelgateway.budget import MultiBudgetGuard
from services.modelgateway.circuit import BreakerState, CircuitBreaker
from services.modelgateway.main import create_app

from .conftest import (
    FirstChoiceRng,
    endpoint,
    endpoint_set,
    make_token,
    service_settings,
)

OK_BODY = {
    "id": "chatcmpl-budget",
    "object": "chat.completion",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
    "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
}


class BrokenRedis:
    def register_script(self, script):  # noqa: ANN001, ARG002
        async def _call(*args, **kwargs):  # noqa: ANN002, ANN003
            raise ConnectionError("redis down")

        return _call

    async def get(self, key):  # noqa: ARG002
        raise ConnectionError("redis down")

    async def set(self, *args, **kwargs):  # noqa: ANN002, ANN003
        raise ConnectionError("redis down")

    async def incrby(self, *args, **kwargs):  # noqa: ANN002, ANN003
        raise ConnectionError("redis down")

    async def expire(self, *args, **kwargs):  # noqa: ANN002, ANN003
        raise ConnectionError("redis down")

    async def time(self):
        raise ConnectionError("redis down")


class FlakyRedis:
    def __init__(self) -> None:
        self.healthy = False
        self.gets = 0

    async def get(self, key):  # noqa: ARG002
        self.gets += 1
        if not self.healthy:
            raise ConnectionError("redis down")
        return None

    async def incrby(self, key, amount):  # noqa: ARG002
        return amount

    async def expire(self, key, ttl):  # noqa: ARG002
        return True


class RecordingMetrics:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def budget_decision(self, result: str, scope: str) -> None:
        self.calls.append(("decision", result, scope))

    def budget_unavailable(self) -> None:
        self.calls.append(("unavailable",))

    def model_denied(self, reason: str) -> None:
        self.calls.append(("model_denied", reason))


class FixedMonotonic:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Principal:
    def __init__(
        self,
        *,
        task_id="task-1",
        budget=1000,
        tenant="tenant-1",
        key_id=None,
        rpm=None,
        tpm=None,
        model_budgets=None,
    ) -> None:
        self.task_id = task_id
        self.token_budget = budget
        self.tenant_id = tenant
        self.allowed_models = None
        self.key_id = key_id
        self.rpm = rpm
        self.tpm = tpm
        self.model_budgets = model_budgets


def _client(app, handler):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1000)),
        base_url="http://gateway.test",
    )


def _app(handler, *, redis, usage_repo, settings=None):
    from tidal.adapters.memory import MemoryUsageRepo

    return create_app(
        settings or service_settings(ratelimit_fail_open=True),
        endpoint_set=endpoint_set(endpoint("ep-a", models=["m1"])),
        usage_repo=usage_repo or MemoryUsageRepo(),
        redis=redis,
        transport=httpx.MockTransport(handler),
        rng=FirstChoiceRng(),
    )


@pytest.mark.asyncio
async def test_redis_outage_returns_503_and_never_calls_upstream():
    from tidal.adapters.memory import MemoryUsageRepo

    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=OK_BODY)

    app = _app(handler, redis=BrokenRedis(), usage_repo=MemoryUsageRepo())
    token = make_token(task="task-1", budget=1000)
    async with _client(app, handler) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "m1", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "budget_unavailable"
    assert response.headers["Retry-After"] == "5"
    assert calls == 0


@pytest.mark.asyncio
async def test_explicit_degrade_uses_usage_repo_for_tenant_daily_quota():
    from tidal.adapters.memory import MemoryUsageRepo

    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=OK_BODY)

    settings = service_settings(degrade_to_usage_repo=True)
    app = _app(
        handler,
        redis=BrokenRedis(),
        usage_repo=MemoryUsageRepo(),
        settings=settings,
    )
    # No task/model limit in the token: only the daily aggregate matters and
    # the authoritative UsageRepo is readable.
    token = make_token()
    async with _client(app, handler) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "m1", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 200
    assert calls == 1


@pytest.mark.asyncio
async def test_degrade_still_denies_when_usage_repo_is_down():
    from tidal.adapters.memory import MemoryUsageRepo

    class BrokenRepo(MemoryUsageRepo):
        async def daily_totals(self, tenant_id, day):  # noqa: ARG002
            raise RuntimeError("pg down")

    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=OK_BODY)

    settings = service_settings(degrade_to_usage_repo=True)
    app = _app(handler, redis=BrokenRedis(), usage_repo=BrokenRepo(), settings=settings)
    token = make_token()
    async with _client(app, handler) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "m1", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "budget_unavailable"
    assert calls == 0


@pytest.mark.asyncio
async def test_budget_breaker_opens_and_half_opens_after_cooldown():
    clock = FixedMonotonic()
    redis = FlakyRedis()
    breaker = CircuitBreaker(
        "budget", failure_threshold=2, open_s=10.0, clock=clock
    )
    metrics = RecordingMetrics()
    guard = MultiBudgetGuard(
        redis, breaker=breaker, metrics=metrics, fail_mode="closed"
    )
    principal = Principal()

    assert (await guard.check(principal, "m1")).code == "budget_unavailable"
    assert (await guard.check(principal, "m1")).code == "budget_unavailable"
    assert breaker.state is BreakerState.OPEN
    gets = redis.gets

    # Open breaker fails fast: no more Redis round trips.
    assert (await guard.check(principal, "m1")).code == "budget_unavailable"
    assert redis.gets == gets

    clock.now = 11.0
    redis.healthy = True
    assert (await guard.check(principal, "m1")).allowed is True
    assert breaker.state is BreakerState.CLOSED
    assert ("unavailable",) in metrics.calls


@pytest.mark.asyncio
async def test_model_and_tpm_limits_and_add_counters():
    class Redis:
        def __init__(self) -> None:
            self.values: dict[str, int] = {}

        async def get(self, key):
            return str(self.values[key]) if key in self.values else None

        async def incrby(self, key, amount):
            self.values[key] = self.values.get(key, 0) + int(amount)
            return self.values[key]

        async def expire(self, key, ttl):  # noqa: ARG002
            return True

    redis = Redis()
    guard = MultiBudgetGuard(
        redis,
        model_limits={"m1": 10},
        clock=lambda: datetime(2026, 11, 22, 12, 0, tzinfo=UTC),
    )

    principal = Principal(task_id=None, budget=None)
    principal.model_budgets = {"m1": 10}
    await guard.add(principal, "m1", 10)
    result = await guard.check(principal, "m1")
    assert result.allowed is False
    assert result.code == "model_budget_exceeded"

    tpm_guard = MultiBudgetGuard(
        redis,
        clock=lambda: datetime(2026, 11, 22, 12, 0, tzinfo=UTC),
    )
    principal = Principal(key_id="key-1", task_id=None, budget=None, tpm=5)
    await tpm_guard.add(principal, "m1", 5)
    result = await tpm_guard.check(principal, "m1")
    assert result.allowed is False
    assert result.code == "key_tpm_exceeded"


@pytest.mark.asyncio
async def test_budget_key_contains_tenant_task_and_model():
    class Redis:
        def __init__(self) -> None:
            self.keys: list[str] = []

        async def get(self, key):
            self.keys.append(key)
            return None

        async def incrby(self, key, amount):
            self.keys.append(key)
            return amount

        async def expire(self, key, ttl):  # noqa: ARG002
            return True

    redis = Redis()
    guard = MultiBudgetGuard(redis, model_limits={"m1": 100})
    principal = Principal(task_id="task-1", budget=1000)
    await guard.check(principal, "m1")
    await guard.add(principal, "m1", 3)
    assert any(
        "tenant-1" in key and "task-1" in key and "m1" in key for key in redis.keys
    )


@pytest.mark.asyncio
async def test_concurrent_add_is_atomic_and_over_limit_check_does_not_add():
    class Redis:
        def __init__(self) -> None:
            self.values: dict[str, int] = {}

        async def get(self, key):
            return str(self.values[key]) if key in self.values else None

        async def incrby(self, key, amount):
            self.values[key] = self.values.get(key, 0) + int(amount)
            return self.values[key]

        async def expire(self, key, ttl):  # noqa: ARG002
            return True

    redis = Redis()
    guard = MultiBudgetGuard(
        redis,
        model_limits={},
        clock=lambda: datetime(2026, 11, 22, 12, 0, tzinfo=UTC),
    )
    principal = Principal(task_id="task-1", budget=10)
    await guard.add(principal, "m1", 10)
    assert (await guard.check(principal, "m1")).allowed is False
    assert (await redis.get("mgw:budget:task-1")) == "10"

    await guard_many_add(guard, principal)
    assert (await redis.get("mgw:budget:task-1")) == "1010"


async def guard_many_add(guard, principal):
    import asyncio

    await asyncio.gather(*(guard.add(principal, "m1", 1) for _ in range(1000)))

def test_guard_constructor_rejects_unknown_fail_modes():
    from services.modelgateway.quota import DailyQuotaGuard

    with pytest.raises(ValueError):
        MultiBudgetGuard(BrokenRedis(), fail_mode="sometimes")
    from tidal.adapters.memory import MemoryUsageRepo

    with pytest.raises(ValueError):
        DailyQuotaGuard(
            MemoryUsageRepo(), BrokenRedis(), daily_limit=1, fail_mode="sometimes"
        )


@pytest.mark.asyncio
async def test_explicit_open_mode_keeps_requests_flowing_for_dev():
    guard = MultiBudgetGuard(BrokenRedis(), fail_mode="open", metrics=None)
    principal = Principal()
    assert (await guard.check(principal, "m1")).allowed is True


@pytest.mark.asyncio
async def test_daily_quota_open_mode_and_breaker_degrade_paths():
    from datetime import UTC, datetime

    from services.modelgateway.quota import DailyQuotaGuard
    from tidal.adapters.memory import MemoryUsageRepo

    fixed = lambda: datetime(2026, 11, 22, 12, 0, tzinfo=UTC)  # noqa: E731
    open_guard = DailyQuotaGuard(
        MemoryUsageRepo(),
        BrokenRedis(),
        daily_limit=100,
        fail_mode="open",
        clock=fixed,
    )
    await open_guard.check("tenant-1")  # no quota data -> explicit dev allow

    breaker = CircuitBreaker("budget", failure_threshold=1, open_s=3600)
    closed_guard = DailyQuotaGuard(
        MemoryUsageRepo(),
        BrokenRedis(),
        daily_limit=100,
        breaker=breaker,
        clock=fixed,
    )
    assert breaker.allow() is True
    breaker.record_failure()
    with pytest.raises(Exception) as exc:
        await closed_guard.check("tenant-1")
    assert getattr(exc.value, "code", None) == "budget_unavailable"

    degraded = DailyQuotaGuard(
        MemoryUsageRepo(),
        BrokenRedis(),
        daily_limit=100,
        breaker=CircuitBreaker("budget", failure_threshold=1, open_s=3600),
        degrade_to_usage_repo=True,
        clock=fixed,
    )
    degraded._breaker.record_failure()
    await degraded.check("tenant-1")