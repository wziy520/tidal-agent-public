"""Redis Stream wrapper and event parsing for runner/watchdog events.

Events are stored as a single JSON ``data`` field in a Redis Stream so nested
payloads survive the round trip.  Parsing is fail-fast: malformed events are
returned as ``None`` and the consumer acks and drops them.
"""

from __future__ import annotations

import json
import logging
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

logger = logging.getLogger(__name__)

DEFAULT_STREAM_KEY = "tidal:sched:events"
DEFAULT_GROUP = "tidal-scheduler"
DEFAULT_CONSUMER = "scheduler-1"
DEFAULT_BLOCK_MS = 100
INVALID_KIND = "__invalid__"


@dataclass(frozen=True)
class StreamEvent:
    event_id: str
    kind: str
    payload: dict[str, Any]
    ts: datetime | None = None


def _decode(value: Any) -> Any:
    return value.decode("utf-8") if isinstance(value, bytes) else value


def _merge_payload(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    data = raw.get("data")
    if data is None:
        return {str(k): v for k, v in raw.items()}
    data = _decode(data)
    if isinstance(data, str):
        try:
            parsed = json.loads(data)
        except ValueError:
            return None
        if not isinstance(parsed, dict):
            return None
        return parsed
    if isinstance(data, dict):
        return dict(data)
    return None


def _parse_ts(value: Any) -> tuple[bool, datetime | None]:
    if value is None:
        return True, None
    try:
        return True, datetime.fromisoformat(str(_decode(value)))
    except ValueError:
        return False, None


def parse_stream_event(raw: Mapping[str, Any]) -> StreamEvent | None:
    """Parse a raw stream entry; ``None`` means the entry is malformed."""

    payload = _merge_payload(raw)
    if payload is None:
        return None
    event_id = (
        payload.get("event_id")
        or payload.get("nonce")
        or _decode(raw.get("event_id"))
        or _decode(raw.get("nonce"))
    )
    kind = (
        payload.get("type")
        or payload.get("kind")
        or _decode(raw.get("type"))
        or _decode(raw.get("kind"))
    )
    if not event_id or not kind:
        return None
    ok, ts = _parse_ts(payload.get("ts", raw.get("ts")))
    if not ok:
        return None
    return StreamEvent(
        event_id=str(event_id), kind=str(kind), payload=payload, ts=ts
    )


class EventStream(Protocol):
    async def read(self, count: int) -> list[StreamEvent]: ...

    async def ack(self, event_id: str) -> None: ...


class MemoryEventStream:
    def __init__(self, events: list[StreamEvent] | None = None) -> None:
        self._events = list(events or [])
        self.acked: list[str] = []

    async def read(self, count: int) -> list[StreamEvent]:
        batch = self._events[: max(0, count)]
        del self._events[: len(batch)]
        return batch

    async def ack(self, event_id: str) -> None:
        self.acked.append(event_id)


class RedisStreamClient:
    """Consumer-group wrapper over a Redis Stream (at-least-once delivery)."""

    def __init__(
        self,
        redis: object,
        *,
        stream_key: str = DEFAULT_STREAM_KEY,
        group: str = DEFAULT_GROUP,
        consumer: str = DEFAULT_CONSUMER,
        block_ms: int = DEFAULT_BLOCK_MS,
    ) -> None:
        self._redis = redis
        self._key = stream_key
        self._group = group
        self._consumer = consumer
        self._block_ms = block_ms

    async def ensure_group(self) -> None:
        try:
            await self._redis.xgroup_create(  # type: ignore[attr-defined]
                self._key, self._group, id="0", mkstream=True
            )
        except Exception as exc:  # noqa: BLE001 - BUSYGROUP is expected
            if "BUSYGROUP" not in str(exc):
                raise

    async def publish(self, event: Mapping[str, Any]) -> str:
        payload = dict(event)
        if "event_id" not in payload and "nonce" in payload:
            payload["event_id"] = payload["nonce"]
        event_id = await self._redis.xadd(  # type: ignore[attr-defined]
            self._key, {"data": json.dumps(payload)}
        )
        return str(_decode(event_id))

    async def read(self, count: int) -> list[StreamEvent]:
        response = await self._redis.xreadgroup(  # type: ignore[attr-defined]
            groupname=self._group,
            consumername=self._consumer,
            streams={self._key: ">"},
            count=count,
            block=self._block_ms,
        )
        events: list[StreamEvent] = []
        if isinstance(response, dict):
            streams = list(response.items())
        else:
            streams = [(item[0], item[1]) for item in (response or [])]
        for _, entries in streams:
            for entry_id, fields in entries:
                raw = {str(k): v for k, v in fields.items()}
                raw.setdefault("event_id", _decode(entry_id))
                parsed = parse_stream_event(raw)
                if parsed is None:
                    parsed = StreamEvent(
                        event_id=str(_decode(entry_id)), kind=INVALID_KIND, payload={}
                    )
                events.append(parsed)
        return events

    async def ack(self, event_id: str) -> None:
        await self._redis.xack(  # type: ignore[attr-defined]
            self._key, self._group, event_id
        )


class EventDeduper(Protocol):
    def seen(self, key: str) -> bool: ...

    def mark(self, key: str) -> None: ...


class MemoryEventDeduper:
    """Bounded insertion-ordered set; oldest keys are evicted first."""

    def __init__(self, max_entries: int = 10_000) -> None:
        self._max_entries = max(1, max_entries)
        self._seen: OrderedDict[str, None] = OrderedDict()

    def seen(self, key: str) -> bool:
        return key in self._seen

    def mark(self, key: str) -> None:
        self._seen[key] = None
        self._seen.move_to_end(key)
        while len(self._seen) > self._max_entries:
            self._seen.popitem(last=False)