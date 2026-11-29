"""Redis-backed distributed lock, fencing token and token bucket.

All compare-and-swap logic lives in Lua so renew/release cannot race a lock
steal.  Scripts are registered per client and work unchanged with fakeredis
(which requires the optional ``lupa`` package for Lua support).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from datetime import datetime
from typing import Any, Protocol

from tidal.errors import Conflict, ValidationError

_LOCK_RENEW_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('pexpire', KEYS[1], ARGV[2])
end
return 0
"""

_LOCK_RELEASE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""

# KEYS[1] = bucket hash; ARGV[1] = key tag (unused), capacity, refill/s,
# requested tokens, now (epoch seconds).
_TOKEN_BUCKET_LUA = """
local capacity = tonumber(ARGV[2])
local refill = tonumber(ARGV[3])
local requested = tonumber(ARGV[4])
local now = tonumber(ARGV[5])
local tokens = tonumber(redis.call('HGET', KEYS[1], 'tokens'))
local ts = tonumber(redis.call('HGET', KEYS[1], 'ts'))
if tokens == nil then
  tokens = capacity
  ts = now
end
local elapsed = now - ts
if elapsed < 0 then
  elapsed = 0
end
tokens = math.min(capacity, tokens + elapsed * refill)
local allowed = 0
if tokens >= requested then
  tokens = tokens - requested
  allowed = 1
end
redis.call('HSET', KEYS[1], 'tokens', tokens, 'ts', now)
local ttl = math.ceil(capacity / refill) + 60
redis.call('EXPIRE', KEYS[1], ttl)
return allowed
"""


class RedisLike(Protocol):
    def register_script(self, script: str) -> object: ...

    async def set(self, key: str, value: str, *, nx: bool = False, px: int | None = None): ...

    async def get(self, key: str): ...

    async def incr(self, key: str): ...

    async def time(self): ...


class RedisLock:
    """A single-holder lock with owner-checked renew and release."""

    def __init__(
        self,
        redis: RedisLike,
        key: str,
        ttl_s: float = 15.0,
        token: str | None = None,
    ) -> None:
        ttl_ms = int(round(ttl_s * 1000))
        if ttl_ms <= 0:
            raise ValidationError("lock ttl_s must be > 0")
        if not key:
            raise ValidationError("lock key must not be empty")
        self._redis = redis
        self._key = key
        self._ttl_ms = ttl_ms
        self._token = token or uuid.uuid4().hex
        self._renew = redis.register_script(_LOCK_RENEW_LUA)
        self._release = redis.register_script(_LOCK_RELEASE_LUA)

    @property
    def key(self) -> str:
        return self._key

    @property
    def token(self) -> str:
        return self._token

    async def acquire(self) -> bool:
        result = await self._redis.set(self._key, self._token, nx=True, px=self._ttl_ms)
        return bool(result)

    async def renew(self) -> bool:
        result = await self._renew(keys=[self._key], args=[self._token, self._ttl_ms])  # type: ignore[operator]
        return bool(int(result))

    async def release(self) -> bool:
        result = await self._release(keys=[self._key], args=[self._token])  # type: ignore[operator]
        return bool(int(result))

    async def is_held(self) -> bool:
        return await self._redis.get(self._key) == self._token


class RedisFence:
    """Monotonic fencing token used to order external writes."""

    def __init__(self, redis: RedisLike, key: str) -> None:
        if not key:
            raise ValidationError("fence key must not be empty")
        self._redis = redis
        self._key = key

    async def next(self) -> int:
        return int(await self._redis.incr(self._key))


class RevocationList:
    """Versioned revocation markers for leases and JIT tokens.

    ``revoke_prefix`` markers let every gateway replica converge within one
    lookup after an offboarding event, even when the authoritative lease rows
    live in PG.  Lookup failures propagate to the caller, which must deny
    (fail-closed) rather than treat "unknown" as "not revoked".
    """

    def __init__(
        self,
        redis: RedisLike,
        key_prefix: str = "tidal:revoked:",
        ttl_s: int = 86_400,
    ) -> None:
        if not key_prefix:
            raise ValidationError("revocation key_prefix must not be empty")
        if isinstance(ttl_s, bool) or not isinstance(ttl_s, int) or ttl_s <= 0:
            raise ValidationError("revocation ttl_s must be a positive integer")
        self._redis = redis
        self._prefix = key_prefix
        self._ttl_ms = ttl_s * 1000

    def _prefix_key(self, prefix: str) -> str:
        if not prefix:
            raise ValidationError("revocation prefix must not be empty")
        return f"{self._prefix}prefix:{prefix}"

    def _id_key(self, item_id: str) -> str:
        if not item_id:
            raise ValidationError("revocation id must not be empty")
        return f"{self._prefix}id:{item_id}"

    async def revoke_prefix_marker(self, prefix: str) -> None:
        await self._redis.set(self._prefix_key(prefix), "1", px=self._ttl_ms)

    async def is_prefix_revoked(self, prefix: str) -> bool:
        return await self._redis.get(self._prefix_key(prefix)) is not None

    async def revoke_id(self, item_id: str) -> None:
        await self._redis.set(self._id_key(item_id), "1", px=self._ttl_ms)

    async def is_id_revoked(self, item_id: str) -> bool:
        return await self._redis.get(self._id_key(item_id)) is not None

    async def version(self) -> int:
        raw = await self._redis.get(f"{self._prefix}version")
        return int(raw or 0)


class TokenBucket:
    """Distributed token bucket with atomic refill (per tenant/endpoint)."""

    def __init__(
        self,
        redis: RedisLike,
        key: str,
        *,
        capacity: float,
        refill_per_s: float,
    ) -> None:
        if capacity <= 0:
            raise ValidationError("capacity must be > 0")
        if refill_per_s <= 0:
            raise ValidationError("refill_per_s must be > 0")
        if not key:
            raise ValidationError("bucket key must not be empty")
        self._redis = redis
        self._key = key
        self._capacity = float(capacity)
        self._refill_per_s = float(refill_per_s)
        self._script = redis.register_script(_TOKEN_BUCKET_LUA)

    async def _now(self) -> float:
        seconds, micros = await self._redis.time()
        return float(seconds) + float(micros) / 1_000_000.0

    async def try_acquire(self, amount: float = 1.0, *, now: float | None = None) -> bool:
        if amount <= 0:
            raise ValidationError("amount must be > 0")
        timestamp = await self._now() if now is None else float(now)
        result = await self._script(  # type: ignore[operator]
            keys=[self._key],
            args=[
                self._key,
                self._capacity,
                self._refill_per_s,
                float(amount),
                timestamp,
            ],
        )
        return bool(int(result))

# --- API-layer stores (templates, idempotency, outbox, cache, tenant status) --

_CONSUME_LUA = """
local value = redis.call('get', KEYS[1])
if value then redis.call('del', KEYS[1]) end
return value
"""

_RELEASE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, (bytes, bytearray)) else str(value)


class RedisCache:
    """CachePort backed by Redis (shared by all API replicas)."""

    def __init__(self, redis: RedisLike, *, prefix: str = "tidal:cache") -> None:
        self._redis = redis
        self._prefix = prefix
        self._consume = redis.register_script(_CONSUME_LUA)

    def _key(self, key: str) -> str:
        return f"{self._prefix}:{key}"

    async def get_json(self, key: str) -> dict[str, Any] | None:
        raw = await self._redis.get(self._key(key))
        if raw is None:
            return None
        try:
            value = json.loads(_text(raw))
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    async def consume_json(self, key: str) -> dict[str, Any] | None:
        raw = await self._consume(keys=[self._key(key)], args=[])  # type: ignore[operator]
        if raw is None:
            return None
        try:
            value = json.loads(_text(raw))
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    async def set_json(
        self, key: str, value: dict[str, Any], ttl_s: int | None = None
    ) -> None:
        payload = json.dumps(value, sort_keys=True, default=str)
        if ttl_s is None:
            await self._redis.set(self._key(key), payload)
        else:
            await self._redis.set(self._key(key), payload, ex=max(1, int(ttl_s)))

    async def delete(self, key: str) -> None:
        await self._redis.delete(self._key(key))

    async def incr_window(self, key: str, ttl_s: int) -> int:
        slot = self._key(f"window:{key}")
        pipe = self._redis.pipeline()
        pipe.incr(slot)
        pipe.expire(slot, max(1, int(ttl_s)))
        count, _ = await pipe.execute()
        return int(count)

    async def ping(self) -> bool:
        return bool(await self._redis.ping())


class RedisIdempotencyRepo:
    """Atomic idempotency fingerprints plus a distributed submit lock."""

    def __init__(
        self, redis: RedisLike, *, prefix: str = "tidal:idem", ttl_s: int = 86_400
    ) -> None:
        self._redis = redis
        self._prefix = prefix
        self._ttl_s = ttl_s

    def _key(self, tenant_id: str, key: str) -> str:
        return f"{self._prefix}:{tenant_id}:{key}"

    async def get(self, tenant_id: str, key: str):
        from services.apiserver.repository.protocols import IdempotencyRecord

        raw = await self._redis.get(self._key(tenant_id, key))
        if raw is None:
            return None
        try:
            data = json.loads(_text(raw))
            return IdempotencyRecord(
                tenant_id=tenant_id,
                key=key,
                fingerprint=str(data["fingerprint"]),
                task_id=str(data["task_id"]),
                created_at=datetime.fromisoformat(str(data["created_at"])),
            )
        except (ValueError, KeyError):
            return None

    async def put(self, record) -> None:  # noqa: ANN001
        payload = json.dumps(
            {
                "fingerprint": record.fingerprint,
                "task_id": record.task_id,
                "created_at": record.created_at.isoformat(),
            },
            sort_keys=True,
        )
        created = await self._redis.set(
            self._key(record.tenant_id, record.key),
            payload,
            nx=True,
            ex=self._ttl_s,
        )
        if not created:
            raise Conflict("idempotency key already bound")

    def lock(self, tenant_id: str, key: str):
        return _RedisLockContext(self._redis, f"{self._prefix}:lock:{tenant_id}:{key}")


class _RedisLockContext:
    def __init__(
        self,
        redis: RedisLike,
        key: str,
        *,
        ttl_ms: int = 30_000,
        wait_s: float = 10.0,
    ) -> None:
        self._redis = redis
        self._key = key
        self._ttl_ms = ttl_ms
        self._wait_s = wait_s
        self._token = uuid.uuid4().hex
        self._release = redis.register_script(_RELEASE_LUA)

    async def __aenter__(self) -> None:
        deadline = asyncio.get_running_loop().time() + self._wait_s
        while True:
            acquired = await self._redis.set(
                self._key, self._token, nx=True, px=self._ttl_ms
            )
            if acquired:
                return None
            if asyncio.get_running_loop().time() >= deadline:
                raise Conflict("could not acquire the idempotency lock")
            await asyncio.sleep(0.02)

    async def __aexit__(self, exc_type, exc, tb) -> None:  # noqa: ANN001
        with contextlib.suppress(Exception):
            await self._release(keys=[self._key], args=[self._token])  # type: ignore[operator]


class RedisOutboxRepo:
    def __init__(
        self,
        redis: RedisLike,
        *,
        prefix: str = "tidal:outbox",
        max_entries: int = 10_000,
    ) -> None:
        self._redis = redis
        self._prefix = prefix
        self._max_entries = max_entries

    async def append(self, event) -> None:  # noqa: ANN001
        payload = json.dumps(
            {
                "topic": event.topic,
                "tenant_id": event.tenant_id,
                "payload": dict(event.payload),
                "created_at": event.created_at.isoformat(),
                "request_id": event.request_id,
            },
            sort_keys=True,
            default=str,
        )
        await self._redis.rpush(self._prefix, payload)
        await self._redis.ltrim(self._prefix, -self._max_entries, -1)

    async def entries(self):
        from services.apiserver.repository.protocols import OutboxEvent

        rows = await self._redis.lrange(self._prefix, 0, -1)
        events = []
        for raw in rows:
            try:
                data = json.loads(_text(raw))
            except ValueError:
                continue
            events.append(
                OutboxEvent(
                    topic=str(data["topic"]),
                    tenant_id=data.get("tenant_id"),
                    payload=dict(data.get("payload") or {}),
                    created_at=datetime.fromisoformat(str(data["created_at"])),
                    request_id=str(data.get("request_id") or ""),
                )
            )
        return events


class RedisTenantMetaRepo:
    def __init__(self, redis: RedisLike, *, prefix: str = "tidal:tenant-status") -> None:
        self._redis = redis
        self._prefix = prefix

    async def get_status(self, tenant_id: str) -> str:
        raw = await self._redis.get(f"{self._prefix}:{tenant_id}")
        return "provisioning" if raw is None else _text(raw)

    async def set_status(self, tenant_id: str, status: str) -> None:
        await self._redis.set(f"{self._prefix}:{tenant_id}", status)


class RedisTemplateRepo:
    """Shared template store (hash of JSON records)."""

    def __init__(self, redis: RedisLike, *, prefix: str = "tidal:templates") -> None:
        self._redis = redis
        self._prefix = prefix

    async def get(self, template_id: str):
        from services.apiserver.schemas.templates import TemplateRecord

        raw = await self._redis.hget(self._prefix, template_id)
        if raw is None:
            return None
        try:
            return TemplateRecord.model_validate(json.loads(_text(raw)))
        except (ValueError, TypeError):
            return None

    async def list_all(self):
        from services.apiserver.schemas.templates import TemplateRecord

        rows = await self._redis.hgetall(self._prefix)
        records = []
        for raw in rows.values():
            try:
                records.append(TemplateRecord.model_validate(json.loads(_text(raw))))
            except (ValueError, TypeError):
                continue
        records.sort(key=lambda record: (record.name, record.id))
        return records

    async def save(self, record) -> None:  # noqa: ANN001
        await self._redis.hset(
            self._prefix,
            record.id,
            json.dumps(record.model_dump(mode="json"), sort_keys=True),
        )


class PgRedisReadiness:
    """Readiness probe for a PG + Redis production assembly."""

    def __init__(self, session_factory, redis: RedisLike) -> None:  # noqa: ANN001
        self._session_factory = session_factory
        self._redis = redis

    async def check(self) -> dict[str, bool]:
        from sqlalchemy import text

        postgres = False
        try:
            async with self._session_factory() as session:
                await session.execute(text("SELECT 1"))
            postgres = True
        except Exception:  # noqa: BLE001 - readiness must not raise
            postgres = False
        try:
            redis_ok = bool(await self._redis.ping())
        except Exception:  # noqa: BLE001
            redis_ok = False
        return {"postgres": postgres, "redis": redis_ok}


__all__ = [
    "PgRedisReadiness",
    "RedisCache",
    "RedisFence",
    "RedisIdempotencyRepo",
    "RedisLock",
    "RedisOutboxRepo",
    "RedisTemplateRepo",
    "RedisTenantMetaRepo",
    "RevocationList",
    "TokenBucket",
]