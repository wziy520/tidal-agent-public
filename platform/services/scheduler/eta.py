"""Queue ETA interval and queue snapshot (US-004).

The domain core has no ``tidal/eta.py`` yet; this service-local module
implements the Spec 01 §2.8 approximation and the Redis snapshot payload.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from services.scheduler.window_state import WindowPhase

Confidence = Literal["high", "medium", "low", "unknown"]


@dataclass(frozen=True)
class ETAInterval:
    p50: datetime | None
    p90: datetime | None
    confidence: Confidence
    basis: str


def _unknown(basis: str) -> ETAInterval:
    return ETAInterval(None, None, "unknown", basis)


def estimate_eta(
    position: int,
    *,
    capacity_slots: int,
    mean_service_s: float,
    now: datetime,
    window_end: datetime | None,
    drain_lead: timedelta,
    next_window_start: datetime | None = None,
) -> ETAInterval:
    """Estimate p50/p90 start time from queue position (Spec §2.8)."""

    if position <= 0:
        return _unknown("not_queued")
    if capacity_slots <= 0 or mean_service_s <= 0:
        return _unknown("no_capacity")
    if position <= capacity_slots:
        wait_s = 0.0
    else:
        wait_s = (position - capacity_slots) / (capacity_slots / mean_service_s)
    p50 = now + timedelta(seconds=wait_s)
    p90 = now + timedelta(seconds=wait_s * 1.8)
    if window_end is not None and p50 >= window_end - drain_lead:
        if next_window_start is None:
            return _unknown("cross_window_unknown")
        return ETAInterval(
            p50=next_window_start,
            p90=next_window_start + timedelta(seconds=wait_s),
            confidence="low",
            basis="cross_window",
        )
    confidence: Confidence = "high" if position <= capacity_slots else "medium"
    return ETAInterval(
        p50=p50,
        p90=p90,
        confidence=confidence,
        basis=f"pos={position},c={capacity_slots}",
    )


@dataclass(frozen=True)
class QueueSnapshot:
    """Cached tidal status payload shared with apiserver/console."""

    ts: datetime
    phase: WindowPhase
    window_open: bool
    headroom: float
    global_depth: int
    depths: dict[str, int]
    running: int
    capacity_slots: int
    mean_service_s: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts.isoformat(),
            "phase": self.phase.value,
            "window_open": self.window_open,
            "headroom": self.headroom,
            "global_depth": self.global_depth,
            "depths": dict(self.depths),
            "running": self.running,
            "capacity_slots": self.capacity_slots,
            "mean_service_s": self.mean_service_s,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> QueueSnapshot:
        return cls(
            ts=datetime.fromisoformat(str(payload["ts"])),
            phase=WindowPhase(str(payload["phase"])),
            window_open=bool(payload["window_open"]),
            headroom=float(payload["headroom"]),
            global_depth=int(payload["global_depth"]),
            depths={str(k): int(v) for k, v in dict(payload["depths"]).items()},
            running=int(payload["running"]),
            capacity_slots=int(payload["capacity_slots"]),
            mean_service_s=float(payload["mean_service_s"]),
        )