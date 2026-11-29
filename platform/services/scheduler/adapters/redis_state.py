"""Redis-backed gate/window/snapshot state cache.

JSON payloads are TTL-scoped; corrupt or missing entries read as ``None`` so
callers treat them as cache misses (never as "window closed" or "queue empty").
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Protocol

from services.scheduler.ports import GateState
from services.scheduler.window_state import WindowPhase, WindowState
from tidal.models import HeadroomSnapshot


class _RedisLike(Protocol):
    async def set(self, key: str, value: str, *, ex: int | None = None): ...

    async def get(self, key: str): ...


def _decode(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        return raw.decode("utf-8")
    return str(raw)


def _window_to_dict(state: WindowState) -> dict[str, Any]:
    return {
        "phase": state.phase.value,
        "open": state.open,
        "next_transition_at": (
            state.next_transition_at.isoformat() if state.next_transition_at else None
        ),
        "drain_at": state.drain_at.isoformat() if state.drain_at else None,
        "ts": state.ts.isoformat(),
        "headroom": state.headroom,
    }


def _window_from_dict(payload: dict[str, Any]) -> WindowState:
    def _dt(value: Any) -> datetime | None:
        return None if value is None else datetime.fromisoformat(str(value))

    return WindowState(
        phase=WindowPhase(str(payload["phase"])),
        open=bool(payload["open"]),
        next_transition_at=_dt(payload.get("next_transition_at")),
        drain_at=_dt(payload.get("drain_at")),
        ts=datetime.fromisoformat(str(payload["ts"])),
        headroom=float(payload.get("headroom", 0.0)),
    )


class RedisGateStateStore:
    """Gate/window state cache shared with watchdog and console."""

    def __init__(
        self,
        redis: _RedisLike,
        *,
        gate_key: str = "tidal:gate:state",
        window_key: str = "tidal:window:state",
        ttl_s: int = 30,
    ) -> None:
        self._redis = redis
        self._gate_key = gate_key
        self._window_key = window_key
        self._ttl = ttl_s

    async def read(self) -> GateState | None:
        payload = await self._get_dict(self._gate_key)
        if payload is None:
            return None
        try:
            snapshot = HeadroomSnapshot(**payload["snapshot"])
            return GateState(
                snapshot=snapshot,
                phase=WindowPhase(str(payload["phase"])),
                stale_signals=tuple(payload.get("stale_signals", ())),
                emergency=bool(payload.get("emergency", False)),
            )
        except (KeyError, TypeError, ValueError):
            return None

    async def write(
        self,
        snapshot: HeadroomSnapshot,
        phase: WindowPhase,
        *,
        stale_signals: tuple[str, ...] = (),
        emergency: bool = False,
    ) -> None:
        payload = {
            "snapshot": snapshot.model_dump(mode="json"),
            "phase": phase.value,
            "stale_signals": list(stale_signals),
            "emergency": bool(emergency),
        }
        await self._redis.set(self._gate_key, json.dumps(payload), ex=self._ttl)

    async def read_window_state(self) -> WindowState | None:
        payload = await self._get_dict(self._window_key)
        if payload is None:
            return None
        try:
            return _window_from_dict(payload)
        except (KeyError, TypeError, ValueError):
            return None

    async def write_window_state(self, state: WindowState) -> None:
        await self._redis.set(
            self._window_key, json.dumps(_window_to_dict(state)), ex=self._ttl
        )

    async def _get_dict(self, key: str) -> dict[str, Any] | None:
        raw = _decode(await self._redis.get(key))
        if raw is None:
            return None
        try:
            payload = json.loads(raw)
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None


class RedisSnapshotStore:
    def __init__(self, redis: _RedisLike) -> None:
        self._redis = redis

    async def set_json(
        self, key: str, payload: dict[str, Any], ttl_s: int | None = None
    ) -> None:
        await self._redis.set(key, json.dumps(payload), ex=ttl_s)

    async def get_json(self, key: str) -> dict[str, Any] | None:
        raw = _decode(await self._redis.get(key))
        if raw is None:
            return None
        try:
            payload = json.loads(raw)
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None