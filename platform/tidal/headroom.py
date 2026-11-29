"""SLO headroom: per-signal normalisation, min composition and hysteresis.

``headroom = min(margins)`` -- never a weighted average.  Any missing,
non-finite or unconfigured signal contributes margin 0 so the gate fails
closed.  The snapshot timestamp is a fixed epoch; the watchdog stamps the real
``now`` via ``model_copy(update=...)`` because ``compute_headroom`` is a pure
domain function and must not read the clock.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Literal

from tidal.errors import ValidationError
from tidal.models import HeadroomSnapshot

Direction = Literal["lower_better", "higher_better"]

SNAPSHOT_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# Contract §5 / TidalSettings defaults (D-019).  Direct ``Hysteresis()``
# construction must not drift from the production configuration.
DEFAULT_THETA_START = 0.25
DEFAULT_THETA_STOP = 0.15
DEFAULT_STOP_STREAK = 2
DEFAULT_START_STREAK = 3
DEFAULT_DIRECTION: Direction = "lower_better"


def _clamp01(value: float) -> float:
    if value <= 0.0:
        return 0.0
    if value >= 1.0:
        return 1.0
    return value


def normalize_margin(
    value: float, redline: float, direction: Direction = DEFAULT_DIRECTION
) -> float:
    """Normalise a raw signal into a 0..1 margin (clamped, fail-closed).

    ``lower_better``: ``clamp01(1 - value/redline)`` (redline = SLO limit).
    ``higher_better``: ``clamp01(value/redline)`` (redline = healthy target).
    Non-positive redlines and non-finite inputs return 0.
    """

    try:
        numeric = float(value)
        limit = float(redline)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(numeric) or not math.isfinite(limit) or limit <= 0.0:
        return 0.0
    if direction == "higher_better":
        return _clamp01(numeric / limit)
    return _clamp01(1.0 - numeric / limit)


def compute_headroom(
    signals: Mapping[str, float],
    redlines: Mapping[str, float],
    *,
    directions: Mapping[str, str] | None = None,
    required: Iterable[str] | None = None,
) -> HeadroomSnapshot:
    """Compose the short-board headroom over all signals (fail-closed).

    ``required`` lists signals that must be present; a missing required signal
    contributes margin 0 so a blind watchdog can never open the gate.
    """

    direction_map = directions or {}
    margins = {
        name: normalize_margin(
            value,
            redlines.get(name, 0.0),
            direction_map.get(name, DEFAULT_DIRECTION),  # type: ignore[arg-type]
        )
        for name, value in signals.items()
    }
    for name in required or ():
        margins.setdefault(name, 0.0)
    headroom = min(margins.values()) if margins else 0.0
    return HeadroomSnapshot(
        ts=SNAPSHOT_EPOCH,
        margins=margins,
        headroom=headroom,
    )


class Hysteresis:
    """Asymmetric open/close gate with counter-based dwell.

    Opening requires ``start_streak`` consecutive samples at or above
    ``theta_start``; closing requires ``stop_streak`` consecutive samples below
    ``theta_stop``.  A closed window resets all counters so the next window
    must earn admission afresh.
    """

    def __init__(
        self,
        theta_start: float = DEFAULT_THETA_START,
        theta_stop: float = DEFAULT_THETA_STOP,
        stop_streak: int = DEFAULT_STOP_STREAK,
        start_streak: int = DEFAULT_START_STREAK,
    ) -> None:
        if not 0.0 <= theta_stop < theta_start <= 1.0:
            raise ValidationError("require 0 <= theta_stop < theta_start <= 1")
        if stop_streak < 1 or start_streak < 1:
            raise ValidationError("stop_streak and start_streak must be >= 1")
        self._theta_start = theta_start
        self._theta_stop = theta_stop
        self._stop_streak = stop_streak
        self._start_streak = start_streak
        self._window_open = False
        self._admittable = False
        self._start_count = 0
        self._stop_count = 0
        self._pause_reason = ""

    @property
    def theta_start(self) -> float:
        return self._theta_start

    @property
    def theta_stop(self) -> float:
        return self._theta_stop

    @property
    def stop_streak(self) -> int:
        return self._stop_streak

    @property
    def start_streak(self) -> int:
        return self._start_streak

    @property
    def pause_reason(self) -> str:
        return self._pause_reason

    @property
    def state(self) -> str:
        if not self._window_open:
            return "closed"
        return "admittable" if self._admittable else "paused"

    def update(self, headroom: float, window_open: bool) -> bool:
        """Advance one sampling period and return whether admission is allowed."""

        # P3-2: NaN fails both threshold comparisons and would silently keep an
        # open gate.  Treat any non-finite sample as zero headroom (fail closed).
        if not isinstance(headroom, (int, float)) or not math.isfinite(headroom):
            headroom = 0.0
        if not window_open:
            self._window_open = False
            self._admittable = False
            self._start_count = 0
            self._stop_count = 0
            self._pause_reason = ""
            return False
        if not self._window_open:
            # First sample after the window (re)opens: counters start fresh.
            self._window_open = True
            self._admittable = False
            self._start_count = 0
            self._stop_count = 0
        if self._admittable:
            return self._update_admittable(headroom)
        return self._update_gated(headroom)

    def _update_admittable(self, headroom: float) -> bool:
        if headroom < self._theta_stop:
            self._stop_count += 1
            if self._stop_count >= self._stop_streak:
                self._admittable = False
                self._pause_reason = "headroom_below_stop"
                self._start_count = 0
                self._stop_count = 0
        else:
            self._stop_count = 0
        return self._admittable

    def _update_gated(self, headroom: float) -> bool:
        if headroom >= self._theta_start:
            self._start_count += 1
            if self._start_count >= self._start_streak:
                self._admittable = True
                self._pause_reason = ""
                self._start_count = 0
                self._stop_count = 0
        else:
            self._start_count = 0
        return self._admittable

    def force_pause(self, reason: str) -> None:
        """Emergency brake: bypass dwell and require a fresh start streak."""

        self._admittable = False
        self._start_count = 0
        self._stop_count = 0
        self._pause_reason = reason