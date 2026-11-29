"""Shared SCIM state: groups, replay protection and rate limiting.

The API server runs as multiple replicas.  SCIM ``Idempotency-Key`` replay
protection and per-client rate limiting must therefore live in a shared
backend, not in a process dictionary.  Redis is used when injected; the
in-memory implementations remain the explicit development fallback.

Groups are stored in Redis (``tidal:scim:group:{id}`` + an id index).  A
PostgreSQL table is intentionally *not* added here: schema/alembic ownership is
the platform P0 stream; the store protocol lets a ``PgScimGroupStore`` be
dropped in later without touching the router.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from tidal.errors import Conflict

IDEMPOTENCY_TTL_S = 86_400
RATE_WINDOW_S = 61


class ScimGroup(BaseModel):
    model_config = ConfigDict(frozen=True)

    group_id: str = Field(min_length=1, max_length=128)
    display_name: str = Field(min_length=1, max_length=200)
    members: tuple[str, ...] = ()
    external_id: str | None = Field(default=None, max_length=256)
    created_at: datetime
    updated_at: datetime

    def updated(
        self, *, display_name: str | None = None, members: tuple[str, ...] | None = None
    ) -> ScimGroup:
        return self.model_copy(
            update={
                "display_name": self.display_name if display_name is None else display_name,
                "members": self.members if members is None else tuple(members),
                "updated_at": datetime.now(UTC),
            }
        )


@runtime_checkable
class ScimGroupStore(Protocol):
    async def get(self, group_id: str) -> ScimGroup | None: ...

    async def by_display_name(self, display_name: str) -> ScimGroup | None: ...

    async def list_all(self) -> list[ScimGroup]: ...

    async def save(self, group: ScimGroup) -> ScimGroup: ...

    async def delete(self, group_id: str) -> bool: ...


class MemoryScimGroupStore:
    def __init__(self) -> None:
        self._groups: dict[str, ScimGroup] = {}

    async def get(self, group_id: str) -> ScimGroup | None:
        return self._groups.get(group_id)

    async def by_display_name(self, display_name: str) -> ScimGroup | None:
        for group in self._groups.values():
            if group.display_name == display_name:
                return group
        return None

    async def list_all(self) -> list[ScimGroup]:
        return sorted(self._groups.values(), key=lambda group: group.group_id)

    async def save(self, group: ScimGroup) -> ScimGroup:
        self._groups[group.group_id] = group
        return group

    async def delete(self, group_id: str) -> bool:
        return self._groups.pop(group_id, None) is not None


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, (bytes, bytearray)) else str(value)


class RedisScimGroupStore:
    """Cross-replica group store (JSON documents + id index)."""

    def __init__(self, redis: Any, *, prefix: str = "tidal:scim") -> None:
        self._redis = redis
        self._prefix = prefix

    def _key(self, group_id: str) -> str:
        return f"{self._prefix}:group:{group_id}"

    def _index(self) -> str:
        return f"{self._prefix}:groups"

    async def get(self, group_id: str) -> ScimGroup | None:
        raw = await self._redis.get(self._key(group_id))
        if raw is None:
            return None
        try:
            return ScimGroup.model_validate(json.loads(_text(raw)))
        except ValueError:
            return None

    async def by_display_name(self, display_name: str) -> ScimGroup | None:
        for group in await self.list_all():
            if group.display_name == display_name:
                return group
        return None

    async def list_all(self) -> list[ScimGroup]:
        ids = await self._redis.smembers(self._index())
        groups: list[ScimGroup] = []
        for group_id in sorted(_text(item) for item in ids):
            group = await self.get(group_id)
            if group is not None:
                groups.append(group)
        return groups

    async def save(self, group: ScimGroup) -> ScimGroup:
        payload = json.dumps(group.model_dump(mode="json"), sort_keys=True)
        pipe = self._redis.pipeline()
        pipe.set(self._key(group.group_id), payload)
        pipe.sadd(self._index(), group.group_id)
        await pipe.execute()
        return group

    async def delete(self, group_id: str) -> bool:
        existed = await self._redis.delete(self._key(group_id))
        await self._redis.srem(self._index(), group_id)
        return bool(existed)


@runtime_checkable
class ScimIdempotencyStore(Protocol):
    async def check(self, actor: str, key: str | None, payload: Any) -> None: ...


def _digest(payload: Any) -> str:
    import hashlib

    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


class MemoryScimIdempotency:
    MAX_ENTRIES = 10_000

    def __init__(self) -> None:
        from collections import OrderedDict

        self._seen: OrderedDict[tuple[str, str], str] = OrderedDict()

    async def check(self, actor: str, key: str | None, payload: Any) -> None:
        if not key:
            return
        digest = _digest(payload)
        scoped = (actor, key)
        previous = self._seen.get(scoped)
        if previous is not None and previous != digest:
            raise Conflict(
                "idempotency key reused with a different payload",
                code="idempotency_conflict",
            )
        self._seen[scoped] = digest
        self._seen.move_to_end(scoped)
        while len(self._seen) > self.MAX_ENTRIES:
            self._seen.popitem(last=False)


class RedisScimIdempotency:
    """Atomic ``SET NX`` replay guard shared by every replica."""

    def __init__(
        self,
        redis: Any,
        *,
        prefix: str = "tidal:scim:idem",
        ttl_s: int = IDEMPOTENCY_TTL_S,
    ) -> None:
        self._redis = redis
        self._prefix = prefix
        self._ttl = ttl_s

    async def check(self, actor: str, key: str | None, payload: Any) -> None:
        if not key:
            return
        digest = _digest(payload)
        slot = f"{self._prefix}:{actor}:{key}"
        created = await self._redis.set(slot, digest, nx=True, ex=self._ttl)
        if created:
            return
        existing = await self._redis.get(slot)
        if existing is None:
            # The first request expired between SET NX and GET; retry once.
            created = await self._redis.set(slot, digest, nx=True, ex=self._ttl)
            if created:
                return
            existing = await self._redis.get(slot)
        if existing is not None and _text(existing) != digest:
            raise Conflict(
                "idempotency key reused with a different payload",
                code="idempotency_conflict",
            )


@runtime_checkable
class ScimRateLimiter(Protocol):
    async def hit(self, key: str, now: datetime) -> bool: ...


class MemoryScimRateLimiter:
    def __init__(self, per_minute: int) -> None:
        self._per_minute = max(1, per_minute)
        self._windows: dict[str, tuple[int, int]] = {}

    async def hit(self, key: str, now: datetime) -> bool:
        window = int(now.timestamp()) // 60
        count, current = self._windows.get(key, (0, window))
        if current != window:
            count = 0
        count += 1
        self._windows[key] = (count, window)
        return count <= self._per_minute


class RedisScimRateLimiter:
    """Fixed-window counter in Redis (shared by all replicas)."""

    def __init__(
        self,
        redis: Any,
        *,
        per_minute: int,
        prefix: str = "tidal:scim:rl",
    ) -> None:
        self._redis = redis
        self._per_minute = max(1, per_minute)
        self._prefix = prefix

    async def hit(self, key: str, now: datetime) -> bool:
        window = int(now.timestamp()) // 60
        slot = f"{self._prefix}:{key}:{window}"
        pipe = self._redis.pipeline()
        pipe.incr(slot)
        pipe.expire(slot, RATE_WINDOW_S)
        count, _ = await pipe.execute()
        return int(count) <= self._per_minute


@dataclass
class ScimSharedState:
    groups: ScimGroupStore
    idempotency: ScimIdempotencyStore
    limiter: ScimRateLimiter

    @classmethod
    def memory(
        cls, *, per_minute: int, groups: ScimGroupStore | None = None
    ) -> ScimSharedState:
        return cls(
            groups=groups if groups is not None else MemoryScimGroupStore(),
            idempotency=MemoryScimIdempotency(),
            limiter=MemoryScimRateLimiter(per_minute),
        )

    @classmethod
    def redis(
        cls,
        redis: Any,
        *,
        per_minute: int,
        groups: ScimGroupStore | None = None,
    ) -> ScimSharedState:
        return cls(
            groups=groups if groups is not None else RedisScimGroupStore(redis),
            idempotency=RedisScimIdempotency(redis),
            limiter=RedisScimRateLimiter(redis, per_minute=per_minute),
        )


__all__ = [
    "IDEMPOTENCY_TTL_S",
    "MemoryScimGroupStore",
    "MemoryScimIdempotency",
    "MemoryScimRateLimiter",
    "RATE_WINDOW_S",
    "RedisScimGroupStore",
    "RedisScimIdempotency",
    "RedisScimRateLimiter",
    "ScimGroup",
    "ScimGroupStore",
    "ScimIdempotencyStore",
    "ScimRateLimiter",
    "ScimSharedState",
]