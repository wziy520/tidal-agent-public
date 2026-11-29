"""Gate state and emergency event publishing (W-04/W-05).

Gate snapshots are written to the shared store; emergency/mining events go to
a JSON sink (Redis Stream in production) with a nonce claimed in Redis so the
same trigger is executed at most once even when watchdog retries.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from services.scheduler.ports import GateStateStore
from services.scheduler.window_state import WindowPhase
from services.watchdog.emergency import EmergencyDecision
from tidal.models import HeadroomSnapshot

logger = logging.getLogger(__name__)

DEFAULT_NONCE_TTL_S = 600
EMERGENCY_TYPE = "emergency_preemption"
MINING_TYPE = "mining_suspect"


@runtime_checkable
class JsonEventSink(Protocol):
    async def publish_json(self, event: dict[str, Any]) -> None: ...


@runtime_checkable
class NonceStore(Protocol):
    async def claim(self, nonce: str, ttl_s: int) -> bool: ...

    async def release(self, nonce: str) -> None: ...


class MemoryNonceStore:
    def __init__(self) -> None:
        self._claimed: set[str] = set()
        self._lock = asyncio.Lock()

    async def claim(self, nonce: str, ttl_s: int) -> bool:
        del ttl_s
        async with self._lock:
            if nonce in self._claimed:
                return False
            self._claimed.add(nonce)
            return True

    async def release(self, nonce: str) -> None:
        async with self._lock:
            self._claimed.discard(nonce)


class RedisJsonEventSink:
    """Publish JSON events to a Redis Stream consumed by the scheduler."""

    def __init__(
        self, redis: object, stream_key: str = "tidal:sched:events"
    ) -> None:
        self._redis = redis
        self._stream_key = stream_key

    async def publish_json(self, event: dict[str, Any]) -> None:
        await self._redis.xadd(  # type: ignore[attr-defined]
            self._stream_key, {"data": json.dumps(event)}
        )


class RedisNonceStore:
    def __init__(self, redis: object, prefix: str = "tidal:emergency:") -> None:
        self._redis = redis
        self._prefix = prefix

    async def claim(self, nonce: str, ttl_s: int) -> bool:
        result = await self._redis.set(  # type: ignore[attr-defined]
            f"{self._prefix}{nonce}", "1", nx=True, ex=ttl_s
        )
        return bool(result)

    async def release(self, nonce: str) -> None:
        await self._redis.delete(f"{self._prefix}{nonce}")  # type: ignore[attr-defined]


class GatePublisher:
    def __init__(self, store: GateStateStore, metrics: object | None = None) -> None:
        self._store = store
        self._metrics = metrics

    async def publish(
        self,
        snapshot: HeadroomSnapshot,
        phase: WindowPhase,
        *,
        stale_signals: tuple[str, ...] = (),
    ) -> bool:
        try:
            await self._store.write(snapshot, phase, stale_signals=stale_signals)
        except Exception:
            logger.warning("gate state write failed", exc_info=True)
            self._notify("gate_write_failure")
            return False
        return True

    def _notify(self, name: str) -> None:
        recorder = getattr(self._metrics, name, None)
        if recorder is not None:
            recorder()


class EmergencyPublisher:
    def __init__(
        self,
        sink: JsonEventSink,
        nonce_store: NonceStore,
        *,
        ttl_s: int = DEFAULT_NONCE_TTL_S,
        metrics: object | None = None,
    ) -> None:
        self._sink = sink
        self._nonces = nonce_store
        self._ttl_s = ttl_s
        self._metrics = metrics

    async def publish(
        self, decision: EmergencyDecision, now: datetime, *, window_open: bool
    ) -> bool:
        if not decision.triggered and not decision.mining:
            return False
        if not await self._nonces.claim(decision.nonce, self._ttl_s):
            return False
        payload = self._payload(decision, now, window_open)
        try:
            await self._sink.publish_json(payload)
        except Exception:
            logger.warning("emergency event publish failed", exc_info=True)
            self._notify("emergency_publish_failure")
            # P3-5: a failed publish must not consume the nonce, otherwise the
            # emergency event is lost forever while the local pause persists.
            try:
                await self._nonces.release(decision.nonce)
            except Exception:  # noqa: BLE001 - release is best effort
                logger.warning("emergency nonce release failed", exc_info=True)
            return False
        return True

    @staticmethod
    def _payload(
        decision: EmergencyDecision, now: datetime, window_open: bool
    ) -> dict[str, Any]:
        kind = EMERGENCY_TYPE if decision.triggered else MINING_TYPE
        return {
            "type": kind,
            "reason": decision.reason,
            "need_slots": decision.need_slots,
            "ts": now.isoformat(),
            "nonce": decision.nonce,
            "suppress_alert": bool(window_open),
        }

    def _notify(self, name: str) -> None:
        recorder = getattr(self._metrics, name, None)
        if recorder is not None:
            recorder()