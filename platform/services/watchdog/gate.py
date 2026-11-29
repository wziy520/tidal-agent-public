"""Gate composition: headroom min, hysteresis and pool thresholds (W-04)."""

from __future__ import annotations

from datetime import datetime

from services.scheduler.window_state import WindowState
from services.watchdog.signals import (
    DIRECTIONS,
    REDLINES,
    REQUIRED_SIGNALS,
    TRAINING_DIRECTIONS,
    TRAINING_REDLINES,
    TRAINING_REQUIRED_SIGNALS,
    SignalBundle,
)
from tidal.config import TidalSettings
from tidal.headroom import Hysteresis, compute_headroom
from tidal.models import HeadroomSnapshot

DEFAULT_POOL = "default"
TRAINING_POOL = "training"


class GateController:
    def __init__(
        self,
        settings: TidalSettings,
        *,
        hysteresis: Hysteresis | None = None,
        tp8_hysteresis: Hysteresis | None = None,
        tp8_required: bool = False,
    ) -> None:
        self._settings = settings
        self._hysteresis = hysteresis or Hysteresis(
            theta_start=settings.theta_start,
            theta_stop=settings.theta_stop,
            stop_streak=settings.stop_streak,
            start_streak=settings.start_streak,
        )
        self._tp8_hysteresis = tp8_hysteresis or Hysteresis(
            theta_start=settings.tp8_theta_start,
            theta_stop=settings.tp8_theta_stop,
            stop_streak=settings.stop_streak,
            start_streak=settings.start_streak,
        )
        self._tp8_required = tp8_required
        self._emergency_hold = False
        self._tp8_headroom = 1.0
        self._pool_headroom: dict[str, float] = {
            DEFAULT_POOL: 0.0,
            TRAINING_POOL: 1.0,
        }

    @property
    def hysteresis(self) -> Hysteresis:
        return self._hysteresis

    @property
    def tp8_hysteresis(self) -> Hysteresis:
        return self._tp8_hysteresis

    @property
    def emergency_hold(self) -> bool:
        return self._emergency_hold

    @property
    def pool_headroom(self) -> dict[str, float]:
        """Last independently composed headroom per pool."""

        return dict(self._pool_headroom)

    @property
    def tp8_headroom(self) -> float:
        """Last headroom fed to the TP8 gate (independent when configured)."""

        return self._tp8_headroom

    def evaluate(
        self,
        bundle: SignalBundle,
        window: WindowState | None,
        now: datetime,
        *,
        training_bundle: SignalBundle | None = None,
        tp8_headroom: float | None = None,
    ) -> HeadroomSnapshot:
        window_open = window.open if window is not None else False
        inference = compute_headroom(
            bundle.values,
            REDLINES,
            directions=DIRECTIONS,
            required=REQUIRED_SIGNALS,
        )
        margins = dict(inference.margins)
        training_headroom = 1.0
        if training_bundle is not None:
            training = compute_headroom(
                training_bundle.values,
                TRAINING_REDLINES,
                directions=TRAINING_DIRECTIONS,
                required=TRAINING_REQUIRED_SIGNALS,
            )
            training_headroom = training.headroom
            margins.update(
                {
                    f"{TRAINING_POOL}:{name}": margin
                    for name, margin in training.margins.items()
                }
            )
        headroom = min(inference.headroom, training_headroom)
        self._pool_headroom = {
            DEFAULT_POOL: inference.headroom,
            TRAINING_POOL: training_headroom,
        }
        default_ok = self._hysteresis.update(headroom, window_open)
        # P3-1: the TP8 gate consumes its own pool headroom when the watchdog
        # supplies one; only the absence of a TP8 pool signal falls back to the
        # aggregate headroom (backward compatible single-pool deployment).
        tp8_input = headroom if tp8_headroom is None else min(1.0, max(0.0, tp8_headroom))
        self._tp8_headroom = tp8_input
        tp8_ok = self._tp8_hysteresis.update(tp8_input, window_open)
        admittable = default_ok and (tp8_ok if self._tp8_required else True)
        if self._emergency_hold:
            admittable = False
        return inference.model_copy(
            update={
                "ts": now,
                "margins": margins,
                "headroom": headroom,
                "window_open": window_open,
                "admittable": admittable,
                "pool_thresholds": {
                    DEFAULT_POOL: self._settings.theta_start,
                    "tp8": self._settings.tp8_theta_start,
                    TRAINING_POOL: self._settings.theta_start,
                },
            }
        )

    def force_pause(self, reason: str) -> None:
        self._hysteresis.force_pause(reason)
        self._tp8_hysteresis.force_pause(reason)
        self._emergency_hold = True

    def clear_emergency_hold(self) -> None:
        self._emergency_hold = False