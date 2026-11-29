"""Two-level MCP rate limiting (tenant+server and server global) plus discovery."""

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
        self, redis: RedisLike, key: str, *, capacity: float, refill_per_s: float
    ) -> None:
        if capacity <= 0 or refill_per_s <= 0:
            raise ValidationError("bucket capacity and refill must be > 0")
        if not key:
            raise ValidationError("bucket key must not be empty")
        self._redis = redis
        self._key = key
        self._capacity = float(capacity)
        self._refill = float(refill_per_s)
        self._ttl_ms = int((math.ceil(capacity / refill_per_s) + 60) * 1000)
        self._script = redis.register_script(_TOKEN_BUCKET_LUA)

    async def _now_ms(self) -> int:
        seconds, micros = await self._redis.time()
        return int(seconds) * 1000 + int(micros) // 1000

    async def acquire(self, cost: float = 1.0, *, now_ms: int | None = None) -> BucketResult:
        if cost <= 0:
            raise ValidationError("cost must be > 0")
        now = await self._now_ms() if now_ms is None else int(now_ms)
        raw = await self._script(  # type: ignore[operator]
            keys=[self._key],
            args=[self._capacity, self._refill, float(cost), self._ttl_ms, now],
        )
        allowed, remaining, retry_after = (int(part) for part in raw)
        return BucketResult(bool(allowed), remaining, retry_after)


class McpRateLimiter:
    def __init__(
        self,
        redis: RedisLike,
        *,
        rps: float,
        burst: int,
        server_rps: float,
        server_burst: int,
        discovery_rps: float,
        discovery_burst: int,
        fail_open: bool = True,
        metrics=None,  # noqa: ANN001
    ) -> None:
        self._redis = redis
        self._rps = rps
        self._burst = burst
        self._server_rps = server_rps
        self._server_burst = server_burst
        self._discovery_rps = discovery_rps
        self._discovery_burst = discovery_burst
        self._fail_open = fail_open
        self._metrics = metrics
        self._buckets: dict[str, RedisTokenBucket] = {}

    def _bucket(self, key: str, capacity: float, refill: float) -> RedisTokenBucket:
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = RedisTokenBucket(
                self._redis, key, capacity=capacity, refill_per_s=refill
            )
            self._buckets[key] = bucket
        return bucket

    async def check_call(
        self, tenant_id: str, server: str, *, now_ms: int | None = None
    ) -> BucketResult:
        tenant_bucket = self._bucket(
            f"mcp:rl:{tenant_id}:{server}", self._burst, self._rps
        )
        result = await self._run(tenant_bucket, tenant_id, server, now_ms)
        if not result.allowed:
            return result
        global_bucket = self._bucket(
            f"mcp:rl:server:{server}", self._server_burst, self._server_rps
        )
        return await self._run(global_bucket, tenant_id, server, now_ms)

    async def check_discovery(
        self, tenant_id: str, server: str, *, now_ms: int | None = None
    ) -> BucketResult:
        bucket = self._bucket(
            f"mcp:disc:{tenant_id}:{server}", self._discovery_burst, self._discovery_rps
        )
        return await self._run(bucket, tenant_id, server, now_ms)

    async def _run(
        self,
        bucket: RedisTokenBucket,
        tenant_id: str,
        server: str,
        now_ms: int | None,
    ) -> BucketResult:
        try:
            result = await bucket.acquire(now_ms=now_ms)
        except ValidationError:
            raise
        except Exception:  # noqa: BLE001 - Redis failure follows the policy below
            if self._metrics is not None:
                self._metrics.ratelimit_degraded()
            if not self._fail_open:
                raise RateLimitUnavailable("rate limiter backend unavailable") from None
            return BucketResult(True, 0, 0)
        if not result.allowed and self._metrics is not None:
            self._metrics.ratelimit_denied(tenant_id, server)
        return result