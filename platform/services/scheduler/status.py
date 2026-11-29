"""Queue position/depth and tidal status snapshots for apiserver (US-004/017).

The authoritative queue lives in PG; the 5s scheduler snapshot is a cache with
a short TTL.  Readers treat a missing/corrupt cache as a miss and fall back to
PG, marking the response ``source=cache|pg``.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Protocol

from services.scheduler.eta import QueueSnapshot
from services.scheduler.ports import DispatchQueueStore, GateStateStore
from services.scheduler.window_state import WindowPhase
from tidal.adapters._const import GLOBAL_DEPTH_KEY
from tidal.config import TidalSettings
from tidal.errors import ValidationError

logger = logging.getLogger(__name__)

SNAPSHOT_KEY = "tidal:queue:snapshot"
DEFAULT_SNAPSHOT_TTL_S = 30
DEFAULT_MEAN_SERVICE_S = 1800.0


class StatusStore(Protocol):
    async def set_json(
        self, key: str, payload: dict[str, Any], ttl_s: int | None = None
    ) -> None: ...

    async def get_json(self, key: str) -> dict[str, Any] | None: ...


class QueueStatusService:
    def __init__(
        self,
        queue: DispatchQueueStore,
        store: StatusStore,
        *,
        gate_store: GateStateStore | None = None,
        settings: TidalSettings | None = None,
        snapshot_ttl_s: int = DEFAULT_SNAPSHOT_TTL_S,
        metrics: object | None = None,
    ) -> None:
        if snapshot_ttl_s <= 0:
            raise ValidationError("snapshot_ttl_s must be > 0")
        self._queue = queue
        self._store = store
        self._gate_store = gate_store
        self._settings = settings or TidalSettings()
        self._ttl = snapshot_ttl_s
        self._metrics = metrics

    async def position(self, task_id: str) -> dict[str, Any]:
        position = await self._queue.position(task_id)
        return {"task_id": task_id, "position": position, "source": "pg"}

    async def depth(self) -> dict[str, int]:
        return await self._queue.depth()

    async def publish_snapshot(self, snapshot: QueueSnapshot) -> bool:
        try:
            await self._store.set_json(
                SNAPSHOT_KEY, snapshot.to_dict(), ttl_s=self._ttl
            )
        except Exception:
            logger.warning("queue snapshot publish failed", exc_info=True)
            self._notify("snapshot_publish_failure")
            return False
        return True

    async def read_snapshot(self) -> QueueSnapshot | None:
        try:
            payload = await self._store.get_json(SNAPSHOT_KEY)
        except Exception:
            logger.warning("queue snapshot read failed", exc_info=True)
            return None
        if payload is None:
            return None
        try:
            return QueueSnapshot.from_dict(payload)
        except (KeyError, TypeError, ValueError):
            return None

    async def build_snapshot(
        self,
        now: datetime,
        *,
        phase: WindowPhase,
        window_open: bool,
        headroom: float,
        running: int,
        capacity_slots: int,
        mean_service_s: float = DEFAULT_MEAN_SERVICE_S,
    ) -> QueueSnapshot:
        depths = await self._queue.depth()
        global_depth = depths.get(GLOBAL_DEPTH_KEY, sum(
            value for key, value in depths.items() if key != GLOBAL_DEPTH_KEY
        ))
        return QueueSnapshot(
            ts=now,
            phase=phase,
            window_open=window_open,
            headroom=headroom,
            global_depth=int(global_depth),
            depths={k: int(v) for k, v in depths.items()},
            running=running,
            capacity_slots=capacity_slots,
            mean_service_s=mean_service_s,
        )

    async def tidal_status(self, now: datetime) -> dict[str, Any]:
        cached = await self.read_snapshot()
        window = (
            await self._gate_store.read_window_state()
            if self._gate_store is not None
            else None
        )
        gate = (
            await self._gate_store.read() if self._gate_store is not None else None
        )
        if cached is not None:
            return self._cached_status(cached, window, gate)
        return await self._live_status(now, window, gate)

    def _cached_status(self, cached, window, gate) -> dict[str, Any]:
        phase = window.phase if window is not None else cached.phase
        return {
            "ts": cached.ts.isoformat(),
            "source": "cache",
            "headroom": cached.headroom,
            "admittable": gate.snapshot.admittable if gate is not None else False,
            "depths": dict(cached.depths),
            "global_depth": cached.global_depth,
            "running": cached.running,
            "capacity_slots": cached.capacity_slots,
            "window": self._window_payload(window, phase),
        }

    async def _live_status(self, now, window, gate) -> dict[str, Any]:
        depths = await self._queue.depth()
        global_depth = depths.get(GLOBAL_DEPTH_KEY, sum(
            value for key, value in depths.items() if key != GLOBAL_DEPTH_KEY
        ))
        phase = window.phase if window is not None else WindowPhase.CLOSED
        headroom = gate.snapshot.headroom if gate is not None else 0.0
        return {
            "ts": now.isoformat(),
            "source": "pg",
            "headroom": headroom,
            "admittable": gate.snapshot.admittable if gate is not None else False,
            "depths": {k: int(v) for k, v in depths.items()},
            "global_depth": int(global_depth),
            "running": None,
            "capacity_slots": None,
            "window": self._window_payload(window, phase),
        }

    @staticmethod
    def _window_payload(window, phase: WindowPhase) -> dict[str, Any]:
        return {
            "phase": phase.value,
            "open": window.open if window is not None else False,
            "next_transition_at": (
                window.next_transition_at.isoformat()
                if window is not None and window.next_transition_at is not None
                else None
            ),
            "drain_at": (
                window.drain_at.isoformat()
                if window is not None and window.drain_at is not None
                else None
            ),
        }

    def _notify(self, name: str, *args: object) -> None:
        recorder = getattr(self._metrics, name, None)
        if recorder is not None:
            recorder(*args)