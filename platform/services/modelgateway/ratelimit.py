"""Tenant token bucket on Redis (atomic Lua, Redis TIME for clock alignment).

The bucket carries a token tag so multiple gateway replicas share one logical
bucket.  Redis failures are fail-open by default: limiter availability must
not take down the read path (spec degradation matrix).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from tidal.adapters.redisx import RedisLike
from tidal.errors import TidalError, ValidationError

_TOKEN_BUCKET_LUA = """
local capacity = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
local ttl_ms = tonumber(ARGV[4])
local now_ms = tonumber(ARGV[5])
local v = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(v[1])
local ts = tonumber(v[2])
if tokens == nil or ts == nil then
  tokens = capacity
  ts = now_ms
end
local elapsed = now_ms - ts
if elapsed < 0 then elapsed = 0 end
tokens = math.min(capacity, tokens + elapsed * rate / 1000)
local allowed = 0
local retry_after = 0
if tokens >= cost then
  tokens = tokens - cost
  allowed = 1
else
  retry_after = math.ceil((cost - tokens) / rate * 1000)
end
redis.call('HSET', KEYS[1], 'tokens', tokens, 'ts', now_ms)
redis.call('PEXPIRE', KEYS[1], ttl_ms)
return {allowed, math.floor(tokens), retry_after}
"""


@dataclass(frozen=True)
class BucketResult:
    allowed: bool
    remaining: int = 0
    retry_after_ms: int = 0


class RateLimitUnavailable(TidalError):
    code = "rate_limit_unavailable"
    http_status = 503


class RedisTokenBucket:
    def __init__(
        self,
        redis: RedisLike,
        key: str,
        *,
        capacity: float,
        refill_per_s: float,
    ) -> None:
        if capacity <= 0:
            raise ValidationError("bucket capacity must be > 0")
        if refill_per_s <= 0:
            raise ValidationError("bucket refill_per_s must be > 0")
        if not key:
            raise ValidationError("bucket key must not be empty")
        self._redis = redis
        self._key = key
        self._capacity = float(capacity)
        self._refill_per_s = float(refill_per_s)
        ttl_s = math.ceil(self._capacity / self._refill_per_s) + 60
        self._ttl_ms = int(ttl_s * 1000)
        self._script = redis.register_script(_TOKEN_BUCKET_LUA)

    async def _now_ms(self) -> int:
        seconds, micros = await self._redis.time()
        return int(seconds) * 1000 + int(micros) // 1000

    async def acquire(
        self, cost: float = 1.0, *, now_ms: int | None = None
    ) -> BucketResult:
        if cost <= 0:
            raise ValidationError("cost must be > 0")
        now = await self._now_ms() if now_ms is None else int(now_ms)
        raw = await self._script(  # type: ignore[operator]
            keys=[self._key],
            args=[self._capacity, self._refill_per_s, float(cost), self._ttl_ms, now],
        )
        allowed, remaining, retry_after = (int(part) for part in raw)
        return BucketResult(bool(allowed), remaining, retry_after)


class TenantRateLimiter:
    def __init__(
        self,
        redis: RedisLike,
        *,
        rps: float,
        burst: int,
        fail_open: bool = True,
        key_prefix: str = "mgw:rl:",
        metrics=None,  # noqa: ANN001 - duck-typed metrics sink
    ) -> None:
        self._redis = redis
        self._rps = rps
        self._burst = burst
        self._fail_open = fail_open
        self._prefix = key_prefix
        self._metrics = metrics
        self._buckets: dict[str, RedisTokenBucket] = {}

    def _bucket(self, tenant_id: str) -> RedisTokenBucket:
        bucket = self._buckets.get(tenant_id)
        if bucket is None:
            bucket = RedisTokenBucket(
                self._redis,
                f"{self._prefix}{tenant_id}",
                capacity=self._burst,
                refill_per_s=self._rps,
            )
            self._buckets[tenant_id] = bucket
        return bucket

    async def check(
        self, tenant_id: str, *, cost: float = 1.0, now_ms: int | None = None
    ) -> BucketResult:
        try:
            result = await self._bucket(tenant_id).acquire(cost, now_ms=now_ms)
        except ValidationError:
            raise
        except Exception:  # noqa: BLE001 - any Redis failure hits the policy below
            if self._metrics is not None:
                self._metrics.ratelimit_degraded()
            if not self._fail_open:
                raise RateLimitUnavailable("rate limiter backend unavailable") from None
            return BucketResult(True, 0, 0)
        if not result.allowed and self._metrics is not None:
            self._metrics.ratelimit_denied(tenant_id)
        return result