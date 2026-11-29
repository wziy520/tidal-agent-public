"""Runner -> scheduler event fan-out (P2-9).

Task *state* transitions stay authoritative in PostgreSQL ``task_events``;
the runner also publishes *usage* deltas onto the scheduler's Redis stream so
the scheduler's ``usage`` branch (``tasks.tokens_used/cpu_seconds``) is fed by
the only writer that observes live heartbeats.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime

DEFAULT_STREAM_KEY = "tidal:sched:events"


class RedisUsagePublisher:
    """Publish heartbeat usage deltas as ``usage`` stream events."""

    def __init__(self, redis: object, *, stream_key: str = DEFAULT_STREAM_KEY) -> None:
        self._redis = redis
        self._stream_key = stream_key

    async def publish_usage(
        self,
        task_id: str,
        tokens: int,
        cpu_seconds: float,
        ts: datetime,
    ) -> None:
        if tokens <= 0 and cpu_seconds <= 0:
            return
        event = {
            "type": "usage",
            "event_id": uuid.uuid4().hex,
            "task_id": task_id,
            "tokens": int(tokens),
            "cpu_seconds": float(cpu_seconds),
            "ts": ts.isoformat(),
        }
        await self._redis.xadd(  # type: ignore[attr-defined]
            self._stream_key, {"data": json.dumps(event)}
        )


__all__ = ["DEFAULT_STREAM_KEY", "RedisUsagePublisher"]