"""Window phase state machine and Kueue desired state (Spec 01 §2.2/§3.3).

The domain core does not yet ship ``tidal/window.py``; this module is the
service-local implementation registered as a documented gap.  It keeps the
same semantics: four phases, dwell-limited OPEN<->PAUSED transitions and a
single-writer mapping to Kueue ``ClusterQueue`` fields.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Protocol

from tidal.calendar import TidalCalendar
from tidal.config import TidalSettings

logger = logging.getLogger(__name__)

PREHEAT_LEAD_S = 300
DEFAULT_MIN_STATE_S = 600


class WindowPhase(str, Enum):  # noqa: UP042 - mirrors the contract's str enums
    CLOSED = "closed"
    OPEN = "open"
    PAUSED_BY_SLO = "paused_by_slo"
    DRAINING = "draining"


@dataclass(frozen=True)
class WindowDecision:
    phase: WindowPhase
    eligible: bool
    window_open: bool
    changed: bool
    reason: str
    next_transition_at: datetime | None
    drain_at: datetime | None


@dataclass(frozen=True)
class WindowState:
    phase: WindowPhase
    open: bool
    next_transition_at: datetime | None
    drain_at: datetime | None
    ts: datetime
    headroom: float = 0.0


@dataclass(frozen=True)
class ClusterQueueDesired:
    agent_nominal_cpu: int
    agent_stop_policy: str | None
    inference_lending_limit: int


def build_window_state(
    decision: WindowDecision, now: datetime, headroom: float = 0.0
) -> WindowState:
    return WindowState(
        phase=decision.phase,
        open=decision.window_open,
        next_transition_at=decision.next_transition_at,
        drain_at=decision.drain_at,
        ts=now,
        headroom=headroom,
    )


def desired_cluster_queue(
    decision: WindowDecision,
    *,
    night_cpu: int,
    lend_limit: int,
    now: datetime | None = None,
    preheat_s: int = PREHEAT_LEAD_S,
) -> ClusterQueueDesired:
    """Map a window decision onto the agent/inference ClusterQueue fields."""

    if decision.phase is WindowPhase.OPEN:
        return ClusterQueueDesired(night_cpu, None, lend_limit)
    if decision.phase is WindowPhase.PAUSED_BY_SLO:
        return ClusterQueueDesired(night_cpu, "Hold", lend_limit)
    if decision.phase is WindowPhase.DRAINING:
        return ClusterQueueDesired(night_cpu, "HoldAndDrain", lend_limit)
    if (
        now is not None
        and decision.next_transition_at is not None
        and 0 <= (decision.next_transition_at - now).total_seconds() <= preheat_s
    ):
        return ClusterQueueDesired(night_cpu, "Hold", lend_limit)
    return ClusterQueueDesired(0, "HoldAndDrain", 0)


class WindowController:
    """Advance the four-phase window state machine one sample at a time."""

    def __init__(
        self,
        calendar: TidalCalendar,
        cfg: TidalSettings,
        phase: WindowPhase = WindowPhase.CLOSED,
        last_change: datetime | None = None,
    ) -> None:
        self._calendar = calendar
        self._cfg = cfg
        self._phase = phase
        self._last_change = last_change
        self._start_streak = cfg.start_streak
        self._stop_streak = cfg.stop_streak
        self._min_state_s = cfg.min_state_s
        self._start_count = 0
        self._stop_count = 0
        self._emergency_hold = False
        self._recovery_from_emergency = False
        self._close_at: datetime | None = None
        self._suppress_reopen_until: datetime | None = None

    @property
    def phase(self) -> WindowPhase:
        return self._phase

    @property
    def last_change(self) -> datetime | None:
        return self._last_change

    @property
    def emergency_hold(self) -> bool:
        return self._emergency_hold

    def force_pause(self, now: datetime, reason: str = "emergency") -> None:
        """Emergency brake: enter PAUSED_BY_SLO immediately, bypassing dwell."""

        if self._phase is not WindowPhase.PAUSED_BY_SLO:
            self._phase = WindowPhase.PAUSED_BY_SLO
            self._last_change = now
        self._emergency_hold = True
        self._recovery_from_emergency = False
        self._start_count = 0
        self._stop_count = 0
        logger.info("window forced paused", extra={"reason": reason})

    def clear_emergency_hold(self) -> None:
        self._emergency_hold = False
        self._recovery_from_emergency = True
        self._start_count = 0

    def evaluate(
        self, now: datetime, *, eligible: bool, admittable: bool, running: int
    ) -> WindowDecision:
        previous = self._phase
        reason = "hold"
        if self._phase is WindowPhase.DRAINING:
            if self._close_at is None:
                self._close_at = self._calendar.window_end(now) or now
                self._suppress_reopen_until = self._close_at
            reason = self._evaluate_draining(now, eligible, running)
        elif self._phase is WindowPhase.CLOSED:
            reason = self._evaluate_closed(now, eligible, admittable)
        elif self._phase is WindowPhase.OPEN:
            reason = self._evaluate_open(now, eligible, admittable)
        else:
            reason = self._evaluate_paused(now, eligible, admittable)
        changed = self._phase is not previous
        return WindowDecision(
            phase=self._phase,
            eligible=eligible,
            window_open=eligible,
            changed=changed,
            reason=reason,
            next_transition_at=self._next_transition(now),
            drain_at=self._drain_at(now),
        )

    # -- phase branches -----------------------------------------------------
    def _evaluate_draining(self, now: datetime, eligible: bool, running: int) -> str:
        close_at = self._close_at or now
        if running == 0 or now >= close_at:
            self._set_phase(WindowPhase.CLOSED, now)
            return "drained"
        return "draining"

    def _evaluate_closed(self, now: datetime, eligible: bool, admittable: bool) -> str:
        if self._suppress_reopen_until is not None:
            if now < self._suppress_reopen_until:
                self._start_count = 0
                return "drained_until_close"
            self._suppress_reopen_until = None
        if not eligible:
            self._start_count = 0
            return "closed"
        if not admittable:
            self._start_count = 0
            self._set_phase(WindowPhase.PAUSED_BY_SLO, now)
            return "slo_paused"
        self._start_count += 1
        if self._start_count >= self._start_streak:
            self._set_phase(WindowPhase.OPEN, now)
            return "opened"
        return "waiting_start_streak"

    def _evaluate_open(self, now: datetime, eligible: bool, admittable: bool) -> str:
        if not eligible:
            self._set_phase(WindowPhase.DRAINING, now)
            return "window_closing"
        if self._emergency_hold:
            self._set_phase(WindowPhase.PAUSED_BY_SLO, now)
            return "emergency_hold"
        if admittable:
            self._stop_count = 0
            return "open"
        self._stop_count += 1
        if self._stop_count < self._stop_streak:
            return "stop_streak_wait"
        if self._within_dwell(now):
            return "dwell"
        self._set_phase(WindowPhase.PAUSED_BY_SLO, now)
        return "headroom_below_stop"

    def _evaluate_paused(self, now: datetime, eligible: bool, admittable: bool) -> str:
        if not eligible:
            self._set_phase(WindowPhase.DRAINING, now)
            return "window_closing"
        if self._emergency_hold:
            self._start_count = 0
            return "emergency_hold"
        if not admittable:
            self._start_count = 0
            return "paused"
        self._start_count += 1
        if self._start_count < self._start_streak:
            return "waiting_start_streak"
        if self._within_dwell(now) and not self._recovery_from_emergency:
            return "dwell"
        self._set_phase(WindowPhase.OPEN, now)
        self._recovery_from_emergency = False
        return "resumed"

    # -- helpers ------------------------------------------------------------
    def _set_phase(self, phase: WindowPhase, now: datetime) -> None:
        if phase is WindowPhase.DRAINING:
            self._close_at = self._calendar.window_end(now) or now
            self._suppress_reopen_until = self._close_at
        self._phase = phase
        self._last_change = now
        self._start_count = 0
        self._stop_count = 0

    def _within_dwell(self, now: datetime) -> bool:
        if self._last_change is None or self._min_state_s <= 0:
            return False
        return (now - self._last_change).total_seconds() < self._min_state_s

    def _next_transition(self, now: datetime) -> datetime | None:
        try:
            return self._calendar.next_transition(now)
        except Exception:  # pragma: no cover - calendar always finds a boundary
            logger.warning("calendar next_transition failed", exc_info=True)
            return None

    def _drain_at(self, now: datetime) -> datetime | None:
        if self._phase is WindowPhase.DRAINING:
            return self._close_at
        if not self._calendar.is_open(now):
            return None
        return self._calendar.drain_start(now)


class CalendarSource(Protocol):
    async def load(self) -> tuple[int, TidalCalendar]: ...


class StaticCalendarSource:
    """Constant calendar source used by tests and single-window dev setups."""

    def __init__(self, calendar: TidalCalendar, version: int = 1) -> None:
        self._calendar = calendar
        self._version = version

    async def load(self) -> tuple[int, TidalCalendar]:
        return self._version, self._calendar


class CalendarReloader:
    """Hot-swap calendars by monotonic version, keeping the last good one."""

    def __init__(
        self,
        source: CalendarSource,
        initial_calendar: TidalCalendar,
        initial_version: int = 0,
    ) -> None:
        self._source = source
        self._calendar = initial_calendar
        self._version = initial_version
        self._failures = 0

    @property
    def calendar(self) -> TidalCalendar:
        return self._calendar

    @property
    def version(self) -> int:
        return self._version

    @property
    def failures(self) -> int:
        return self._failures

    async def get(self) -> TidalCalendar:
        try:
            version, calendar = await self._source.load()
        except Exception:
            self._failures += 1
            logger.warning("calendar reload failed; keeping last good version", exc_info=True)
            return self._calendar
        if version != self._version:
            self._calendar = calendar
            self._version = version
        return self._calendar


class WindowStateWriter(Protocol):
    async def write_window_state(self, state: WindowState) -> None: ...


class WindowPublisher:
    """Publish window state; cache write failures never block the cycle."""

    def __init__(self, store: WindowStateWriter, metrics: object | None = None) -> None:
        self._store = store
        self._metrics = metrics

    async def publish(
        self, decision: WindowDecision, now: datetime, headroom: float = 0.0
    ) -> WindowState | None:
        state = build_window_state(decision, now, headroom=headroom)
        try:
            await self._store.write_window_state(state)
        except Exception:
            logger.warning("window state publish failed", exc_info=True)
            recorder = getattr(self._metrics, "window_publish_failure", None)
            if recorder is not None:
                recorder()
            return None
        return state


def default_drain_lead(settings: TidalSettings) -> timedelta:
    return settings.drain_lead