"""Emergency red-line detection, cooldown and mining heuristic (W-05).

Hard red lines bypass normal hysteresis dwell: two consecutive samples at
2x the TTFT redline, or queue depth > 4x redline combined with KV free < 0.1.
Triggers are rate-limited by a cooldown; the emergency hold lasts until the
hold window elapses or an operator clears it.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime

from services.watchdog.signals import REDLINES, SignalBundle, detect_mining
from tidal.config import TidalSettings

__all__ = [
    "EmergencyDecision",
    "EmergencyDetector",
    "detect_mining",
]

DEFAULT_COOLDOWN_S = 300
DEFAULT_HOLD_S = 600
DEFAULT_SLOT_SCALE = 100
TTFT_MULTIPLIER = 2.0
QUEUE_MULTIPLIER = 4.0
KV_FREE_CRITICAL = 0.1


@dataclass(frozen=True)
class EmergencyDecision:
    triggered: bool
    reason: str
    need_slots: int
    nonce: str
    suppress_alert: bool = False
    cooldown: bool = False
    mining: bool = False
    headroom: float = 0.0


class EmergencyDetector:
    def __init__(
        self,
        settings: TidalSettings,
        *,
        emergency_streak: int | None = None,
        cooldown_s: int = DEFAULT_COOLDOWN_S,
        hold_s: int = DEFAULT_HOLD_S,
        slot_scale: int = DEFAULT_SLOT_SCALE,
        nonce_factory: Callable[[], str] | None = None,
    ) -> None:
        self._settings = settings
        self._streak = max(1, emergency_streak or settings.emergency_streak)
        self._cooldown_s = cooldown_s
        self._hold_s = hold_s
        self._slot_scale = max(1, slot_scale)
        self._nonce_factory = nonce_factory or (lambda: uuid.uuid4().hex)
        self._ttft_streak = 0
        self._queue_streak = 0
        self._last_trigger: datetime | None = None
        self._hold_cleared = True

    def evaluate(
        self,
        bundle: SignalBundle,
        now: datetime,
        headroom: float,
        window_open: bool,
        *,
        mining_values: Mapping[str, float] | None = None,
    ) -> EmergencyDecision:
        ttft_hot = self._ttft_hot(bundle)
        queue_hot = self._queue_hot(bundle)
        self._ttft_streak = self._ttft_streak + 1 if ttft_hot else 0
        self._queue_streak = self._queue_streak + 1 if queue_hot else 0
        candidate = self._candidate()
        cooldown = self._in_cooldown(now)
        mining = detect_mining(
            mining_values.get("agent_cpu_usage_ratio", 0.0)
            if mining_values
            else 0.0,
            mining_values.get("llm_requests_per_s", 0.0) if mining_values else 0.0,
        )
        triggered = bool(candidate) and not cooldown
        if triggered:
            self._last_trigger = now
            self._hold_cleared = False
        reason = candidate or ("mining_suspect" if mining else "")
        return EmergencyDecision(
            triggered=triggered,
            reason=reason,
            need_slots=self._need_slots(headroom),
            nonce=self._nonce_factory(),
            suppress_alert=window_open,
            cooldown=cooldown and bool(candidate),
            mining=mining,
            headroom=headroom,
        )

    def hold_active(self, now: datetime) -> bool:
        if self._hold_cleared or self._last_trigger is None:
            return False
        return (now - self._last_trigger).total_seconds() < self._hold_s

    def clear_hold(self) -> None:
        self._hold_cleared = True

    def _candidate(self) -> str:
        if self._ttft_streak >= self._streak:
            return "ttft_redline"
        if self._queue_streak >= self._streak:
            return "queue_redline"
        return ""

    def _in_cooldown(self, now: datetime) -> bool:
        if self._last_trigger is None:
            return False
        return (now - self._last_trigger).total_seconds() < self._cooldown_s

    @staticmethod
    def _ttft_hot(bundle: SignalBundle) -> bool:
        if "ttft_p99_s" in bundle.stale_signals:
            return False
        value = bundle.values.get("ttft_p99_s", 0.0)
        threshold = TTFT_MULTIPLIER * REDLINES["ttft_p99_s"]
        return math.isfinite(value) and value >= threshold

    @staticmethod
    def _queue_hot(bundle: SignalBundle) -> bool:
        if {"queue_depth", "kv_free_ratio"} & set(bundle.stale_signals):
            return False
        depth = bundle.values.get("queue_depth", 0.0)
        kv_free = bundle.values.get("kv_free_ratio", 1.0)
        if not math.isfinite(depth) or not math.isfinite(kv_free):
            return False
        return depth > QUEUE_MULTIPLIER * REDLINES["queue_depth"] and (
            kv_free < KV_FREE_CRITICAL
        )

    def _need_slots(self, headroom: float) -> int:
        deficit = max(0.0, self._settings.theta_start - headroom)
        estimate = int(math.ceil(deficit * self._slot_scale))
        return max(1, min(self._settings.preempt_batch_max, estimate))