"""Heartbeat persistence and drain-flag lookup (spec 02 section 2.4)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Protocol

from services.runner.models import HeartbeatIn, HeartbeatOut, RunMetadata
from tidal.errors import ForbiddenError

logger = logging.getLogger(__name__)

HEARTBEAT_KEY = "hb:{task_id}"
DRAIN_KEY = "draining:{task_id}"
MAX_CLIENT_SKEW_S = 3600


class RedisLike(Protocol):
    async def setex(self, key: str, ttl: int, value: str) -> None: ...

    async def get(self, key: str) -> str | bytes | None: ...


class MetadataRepo(Protocol):
    async def get(self, task_id: str) -> RunMetadata | None: ...

    async def record_heartbeat(
        self,
        task_id: str,
        ts: datetime,
        step: int,
        tokens: int,
        cpu_seconds: float,
        now: datetime,
        *,
        checkpoint_step: int | None = None,
        checkpoint_uri: str | None = None,
    ) -> RunMetadata | None: ...


class HeartbeatService:
    """Writes the Redis liveness key and throttled run-metadata updates."""

    def __init__(
        self,
        redis: RedisLike,
        repo: MetadataRepo,
        *,
        clock: Callable[[], datetime] | None = None,
        ttl_s: int = 90,
        write_interval_s: int = 30,
        checkpoint_uri_for: Callable[[str, int], str | None] | None = None,
        usage_publisher: Callable[[str, int, float, datetime], Awaitable[None]]
        | None = None,
    ) -> None:
        self._redis = redis
        self._repo = repo
        self._clock = clock or (lambda: datetime.now(UTC))
        self._ttl_s = ttl_s
        self._write_interval_s = write_interval_s
        self._checkpoint_uri_for = checkpoint_uri_for
        self._usage_publisher = usage_publisher

    async def record(self, heartbeat: HeartbeatIn, *, tenant_id: str) -> HeartbeatOut:
        meta = await self._repo.get(heartbeat.task_id)
        if meta is not None and meta.tenant_id != tenant_id:
            raise ForbiddenError("heartbeat tenant mismatch")
        await self._redis.setex(
            HEARTBEAT_KEY.format(task_id=heartbeat.task_id),
            self._ttl_s,
            heartbeat.model_dump_json(),
        )
        now = self._clock()
        # P2-4: the client timestamp is advisory only.  Throttling and the
        # persisted timestamp use the server clock, and an absurd client clock
        # (future or far past) is clamped instead of stalling all writes.
        client_ts = self._clamp_ts(heartbeat.ts, now)
        if meta is not None and self._should_write(meta, now):
            checkpoint_step = heartbeat.checkpoint_step
            checkpoint_uri = heartbeat.checkpoint_uri or self._checkpoint_uri(
                heartbeat.task_id, checkpoint_step
            )
            previous_tokens = meta.tokens_used
            previous_cpu = meta.cpu_seconds
            meta = await self._repo.record_heartbeat(
                heartbeat.task_id,
                client_ts,
                heartbeat.step,
                heartbeat.tokens_used,
                heartbeat.cpu_seconds,
                now,
                checkpoint_step=checkpoint_step,
                checkpoint_uri=checkpoint_uri,
            )
            await self._publish_usage(
                heartbeat.task_id,
                max(0, heartbeat.tokens_used - previous_tokens),
                max(0.0, heartbeat.cpu_seconds - previous_cpu),
                client_ts,
            )
        draining = await self._redis.get(
            DRAIN_KEY.format(task_id=heartbeat.task_id)
        )
        return HeartbeatOut(
            drain=draining is not None,
            grace_remaining_s=self._grace_remaining(meta, now),
        )

    def _should_write(self, meta: RunMetadata, now: datetime) -> bool:
        if meta.last_heartbeat_at is None:
            return True
        elapsed = (now - meta.last_heartbeat_at).total_seconds()
        # A stored future timestamp (legacy forged heartbeat) must not freeze
        # metadata writes forever; treat it as due immediately.
        return elapsed >= self._write_interval_s or elapsed < 0

    @staticmethod
    def _clamp_ts(ts: datetime, now: datetime) -> datetime:
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        if ts > now:
            return now
        if (now - ts).total_seconds() > MAX_CLIENT_SKEW_S:
            return now
        return ts

    def _checkpoint_uri(self, task_id: str, step: int) -> str | None:
        if step <= 0 or self._checkpoint_uri_for is None:
            return None
        return self._checkpoint_uri_for(task_id, step)

    async def _publish_usage(
        self, task_id: str, tokens: int, cpu_seconds: float, ts: datetime
    ) -> None:
        if self._usage_publisher is None or (tokens <= 0 and cpu_seconds <= 0):
            return
        try:
            await self._usage_publisher(task_id, tokens, cpu_seconds, ts)
        except Exception:  # noqa: BLE001 - usage fan-out must not fail heartbeat
            logger.warning("usage event publish failed", exc_info=True)

    def _grace_remaining(self, meta: RunMetadata | None, now: datetime) -> int:
        if meta is None or meta.drain_deadline_at is None:
            return self._ttl_s
        return max(0, int((meta.drain_deadline_at - now).total_seconds()))