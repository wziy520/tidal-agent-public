"""Load-triggered window opening (D-014, Q-012).

The calendar is the primary window source.  When the calendar is closed a
sustained low cluster-usage watermark can still open the window so idle
training/inference capacity is reclaimed.  Opening needs ``watermark_streak``
consecutive samples below ``watermark_low``; once open, closing needs
``watermark_close_streak`` consecutive samples at or above the watermark.
The final admission decision still ANDs the headroom gate in the scheduler
loop, so the watermark alone can never admit work against a redline.
"""

from __future__ import annotations

from dataclasses import dataclass

from services.scheduler.admission import compute_capacity_slots
from services.scheduler.ports import CapacitySnapshot
from tidal.config import TidalSettings
from tidal.errors import ValidationError

DEFAULT_WATERMARK_LOW = 0.30
DEFAULT_WATERMARK_STREAK = 4
DEFAULT_WATERMARK_CLOSE_STREAK = 2
EPS = 1e-9


def _clamp01(value: float) -> float:
    if value <= 0.0:
        return 0.0
    if value >= 1.0:
        return 1.0
    return value


@dataclass(frozen=True)
class WatermarkDecision:
    """One watermark sample; ``active`` means the load-trigger is open."""

    active: bool
    usage: float
    changed: bool
    reason: str


class WatermarkTrigger:
    """Dual-hysteresis low-usage detector.

    ``reason`` is a stable identifier for logs/metrics:
    ``disabled``, ``usage_high``, ``priming``, ``triggered``, ``active``,
    ``recovering``, ``released``.
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        low: float = DEFAULT_WATERMARK_LOW,
        streak: int = DEFAULT_WATERMARK_STREAK,
        close_streak: int = DEFAULT_WATERMARK_CLOSE_STREAK,
    ) -> None:
        if not 0.0 < low < 1.0:
            raise ValidationError("watermark_low must be within (0, 1)")
        if streak < 1 or close_streak < 1:
            raise ValidationError("watermark streaks must be >= 1")
        self._enabled = bool(enabled)
        self._low = float(low)
        self._streak = int(streak)
        self._close_streak = int(close_streak)
        self._active = False
        self._low_count = 0
        self._high_count = 0
        self._usage = 1.0

    @classmethod
    def from_settings(cls, settings: TidalSettings) -> WatermarkTrigger:
        return cls(
            enabled=settings.watermark_trigger,
            low=settings.watermark_low,
            streak=settings.watermark_streak,
            close_streak=settings.watermark_close_streak,
        )

    @property
    def active(self) -> bool:
        return self._active

    @property
    def usage(self) -> float:
        return self._usage

    def evaluate(self, usage: float) -> WatermarkDecision:
        """Advance one cycle and return the immutable decision."""

        self._usage = _clamp01(float(usage))
        if not self._enabled:
            changed = self._active
            self._active = False
            self._low_count = self._high_count = 0
            return WatermarkDecision(False, self._usage, changed, "disabled")
        return self._evaluate_enabled()

    def _evaluate_enabled(self) -> WatermarkDecision:
        if not self._active:
            return self._evaluate_closed()
        return self._evaluate_open()

    def _evaluate_closed(self) -> WatermarkDecision:
        if self._usage < self._low:
            self._low_count += 1
            if self._low_count >= self._streak:
                self._active = True
                self._low_count = self._high_count = 0
                return WatermarkDecision(True, self._usage, True, "triggered")
            return WatermarkDecision(False, self._usage, False, "priming")
        self._low_count = 0
        return WatermarkDecision(False, self._usage, False, "usage_high")

    def _evaluate_open(self) -> WatermarkDecision:
        if self._usage >= self._low:
            self._high_count += 1
            if self._high_count >= self._close_streak:
                self._active = False
                self._low_count = self._high_count = 0
                return WatermarkDecision(False, self._usage, True, "released")
            return WatermarkDecision(True, self._usage, False, "recovering")
        self._high_count = 0
        return WatermarkDecision(True, self._usage, False, "active")


def capacity_usage_ratio(
    capacity: CapacitySnapshot,
    *,
    running: int,
    admitted_not_started: int,
    density_cap_per_node: int,
    ref_cpu_per_agent: float,
) -> float:
    """Cluster usage normalised by the same slot bound admission uses."""

    slots = compute_capacity_slots(
        capacity.node_count,
        density_cap_per_node,
        capacity.agent_cpu_budget,
        ref_cpu_per_agent,
    )
    if slots <= 0:
        return 1.0
    active = max(0, running) + max(0, admitted_not_started)
    return _clamp01(active / float(slots))


def effective_window_open(calendar_open: bool, watermark_active: bool) -> bool:
    """Calendar OR load watermark; headroom is applied separately."""

    return bool(calendar_open) or bool(watermark_active)


__all__ = [
    "WatermarkDecision",
    "WatermarkTrigger",
    "capacity_usage_ratio",
    "effective_window_open",
]