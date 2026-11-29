"""Token budget (per task) and daily tenant quota gates.

Budgets are hard safety gates: a Redis (or authoritative repo) read failure is
``budget_unavailable`` and the request is rejected with HTTP 503.  The old
"degrade to unlimited" behaviour is only reachable through the explicit
development switch ``fail_mode="open"`` / ``degrade_to_usage_repo=true``.

Both guards share an injectable circuit breaker so a sustained Redis outage
fails fast instead of hammering the backend; recovery is a single half-open
probe, never a bulk release.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from tidal.errors import QuotaExceeded, TidalError

BUDGET_KEY_PREFIX = "mgw:budget:"
QUOTA_KEY_PREFIX = "mgw:quota:"
QUOTA_CACHE_TTL_S = 60
BUDGET_UNAVAILABLE_RETRY_S = 5


class BudgetExceeded(TidalError):
    code = "token_budget_exceeded"
    http_status = 429


class BudgetUnavailable(TidalError):
    code = "budget_unavailable"
    http_status = 503

    def __init__(self, message: str = "budget backend unavailable", *, retry_after_s: int = 5) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


@dataclass(frozen=True)
class BudgetResult:
    allowed: bool
    code: str | None = None
    retry_after_s: int | None = None


def _unavailable(retry_after_s: int = BUDGET_UNAVAILABLE_RETRY_S) -> BudgetResult:
    return BudgetResult(False, "budget_unavailable", retry_after_s)


class TokenBudgetGuard:
    def __init__(
        self,
        redis,  # noqa: ANN001 - duck-typed redis client
        key_prefix: str = BUDGET_KEY_PREFIX,
        *,
        fail_mode: str = "closed",
        breaker=None,  # noqa: ANN001 - CircuitBreaker-compatible
        metrics=None,  # noqa: ANN001 - duck-typed metrics sink
    ) -> None:
        if fail_mode not in {"closed", "open"}:
            raise ValueError("fail_mode must be 'closed' or 'open'")
        self._redis = redis
        self._prefix = key_prefix
        self._fail_mode = fail_mode
        self._breaker = breaker
        self._metrics = metrics

    @staticmethod
    def unlimited() -> BudgetResult:
        return BudgetResult(True, None)

    async def _used(self, task_id: str) -> int:
        raw = await self._redis.get(f"{self._prefix}{task_id}")
        return int(raw or 0)

    def _record_unavailable(self) -> None:
        if self._breaker is not None:
            self._breaker.record_failure()
        if self._metrics is not None:
            self._metrics.budget_unavailable()

    async def check(self, task_id: str | None, budget: int | None) -> BudgetResult:
        if not task_id or budget is None:
            return self.unlimited()
        if self._breaker is not None and not self._breaker.allow():
            if self._metrics is not None:
                breaker_metric = getattr(self._metrics, "budget_breaker_open", None)
                if breaker_metric is not None:
                    breaker_metric()
            if self._fail_mode == "open":
                return self.unlimited()
            self._record_unavailable()
            return _unavailable()
        try:
            used = await self._used(task_id)
        except Exception:  # noqa: BLE001 - budget read failure must fail closed
            self._record_unavailable()
            if self._fail_mode == "open":
                return self.unlimited()
            return _unavailable()
        if self._breaker is not None:
            self._breaker.record_success()
        if used >= budget:
            return BudgetResult(False, "token_budget_exceeded")
        return self.unlimited()

    async def add(self, task_id: str | None, tokens: int) -> None:
        if not task_id or tokens <= 0:
            return
        try:
            key = f"{self._prefix}{task_id}"
            await self._redis.incrby(key, int(tokens))
            await self._redis.expire(key, 86_400)
        except Exception:  # noqa: BLE001 - accounting is best effort after success
            return


class DailyQuotaGuard:
    def __init__(
        self,
        usage_repo,
        redis=None,  # noqa: ANN001
        *,
        daily_limit: int,
        tz: str = "Asia/Shanghai",
        cache_ttl_s: int = QUOTA_CACHE_TTL_S,
        clock=None,  # noqa: ANN001
        fail_mode: str = "closed",
        degrade_to_usage_repo: bool = False,
        breaker=None,  # noqa: ANN001
        metrics=None,  # noqa: ANN001
    ) -> None:
        if fail_mode not in {"closed", "open"}:
            raise ValueError("fail_mode must be 'closed' or 'open'")
        self._repo = usage_repo
        self._redis = redis
        self._limit = daily_limit
        self._tz = ZoneInfo(tz)
        self._ttl = cache_ttl_s
        self._clock = clock or (lambda: datetime.now(UTC))
        self._fail_mode = fail_mode
        self._degrade = degrade_to_usage_repo
        self._breaker = breaker
        self._metrics = metrics

    def _record_unavailable(self) -> None:
        if self._breaker is not None:
            self._breaker.record_failure()
        if self._metrics is not None:
            self._metrics.budget_unavailable()

    async def _used_from_repo(self, tenant_id: str, day) -> int:  # noqa: ANN001
        try:
            record = await self._repo.daily_totals(tenant_id, day)
        except Exception as exc:  # noqa: BLE001 - no data means deny
            self._record_unavailable()
            raise BudgetUnavailable() from exc
        return int(record.tokens)

    async def _used(self, tenant_id: str, day, key: str) -> int:  # noqa: ANN001
        repo_fallback = False
        if self._redis is not None:
            if self._breaker is not None and not self._breaker.allow():
                if not self._degrade and self._fail_mode == "open":
                    return 0
                if not self._degrade:
                    self._record_unavailable()
                    raise BudgetUnavailable()
                repo_fallback = True
            else:
                try:
                    cached = await self._redis.get(key)
                except Exception:  # noqa: BLE001 - Redis outage hits policy below
                    self._record_unavailable()
                    if not self._degrade:
                        if self._fail_mode == "open":
                            return 0
                        raise BudgetUnavailable() from None
                    repo_fallback = True
                else:
                    if self._breaker is not None:
                        self._breaker.record_success()
                    if cached is not None:
                        return int(cached)
        used = await self._used_from_repo(tenant_id, day)
        if self._redis is not None and not repo_fallback:
            with contextlib.suppress(Exception):  # cache is optional
                await self._redis.set(key, str(used), ex=self._ttl)
        return used

    async def check(self, tenant_id: str) -> None:
        now = self._clock().astimezone(self._tz)
        day = now.date()
        key = f"{QUOTA_KEY_PREFIX}{tenant_id}:{day:%Y%m%d}"
        used = await self._used(tenant_id, day, key)
        if used < self._limit:
            return
        retry_after = _seconds_until_midnight(now, self._tz)
        exc = QuotaExceeded("tenant daily token quota exceeded", code="quota_exceeded")
        exc.retry_after_s = retry_after
        raise exc


def _seconds_until_midnight(now: datetime, tz: ZoneInfo) -> int:
    tomorrow = now.date() + timedelta(days=1)
    next_midnight = datetime.combine(tomorrow, time.min, tzinfo=tz)
    return max(1, int((next_midnight - now).total_seconds()))