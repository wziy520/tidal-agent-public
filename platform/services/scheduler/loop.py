"""Scheduler main loop: one deterministic cycle, then drift-compensated timing.

Each phase is isolated: a failure in gate reading never prevents drain/expiry
safety actions.  Every write phase re-confirms leadership; losing the lock
aborts the remainder of the cycle immediately.  Phase bodies live in
``loop_phases.py``; shared report types live in ``loop_types.py``.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from services.scheduler.dispatch import Dispatcher
from services.scheduler.fence import FenceGuard
from services.scheduler.loop_phases import LoopPhases
from services.scheduler.loop_types import (
    CycleReport,
    CycleState,
)
from services.scheduler.policy import PolicyRuntime
from services.scheduler.policy_store import LiveStore, PolicyStore
from services.scheduler.ports import (
    ClusterCapacitySource,
    GateStateStore,
    LeaderElector,
    SchedulerRepos,
)
from services.scheduler.status import QueueStatusService
from services.scheduler.watermark import (
    WatermarkDecision,
    WatermarkTrigger,
    capacity_usage_ratio,
    effective_window_open,
)
from services.scheduler.window_state import (
    CalendarReloader,
    WindowController,
    WindowDecision,
    WindowPhase,
    WindowPublisher,
)
from tidal.calendar import TidalCalendar
from tidal.config import TidalSettings
from tidal.headroom import Hysteresis
from tidal.models import require_aware
from tidal.ports import JobLauncher

logger = logging.getLogger(__name__)


def _default_hysteresis(settings: TidalSettings) -> Hysteresis:
    return Hysteresis(
        theta_start=settings.theta_start,
        theta_stop=settings.theta_stop,
        stop_streak=settings.stop_streak,
        start_streak=settings.start_streak,
    )


def _tp8_hysteresis(settings: TidalSettings) -> Hysteresis | None:
    """Independent TP8 pool gate; disabled unless ``tp8_gate_enabled``."""

    if not settings.tp8_gate_enabled:
        return None
    return Hysteresis(
        theta_start=settings.tp8_theta_start,
        theta_stop=settings.tp8_theta_stop,
        stop_streak=settings.stop_streak,
        start_streak=settings.start_streak,
    )


def _default_dispatcher(
    repos: SchedulerRepos,
    launcher: JobLauncher,
    settings: TidalSettings,
    metrics: object | None,
    fence: FenceGuard | None = None,
) -> Dispatcher:
    return Dispatcher(
        repos.tasks,
        repos.queue,
        repos.tenants,
        launcher,
        repos.event_sink,
        max_attempts=settings.max_attempts,
        metrics=metrics,
        fence=fence,
    )


class SchedulerLoop(LoopPhases):

    def __init__(
        self,
        settings: TidalSettings,
        calendar_reloader: CalendarReloader,
        repos: SchedulerRepos,
        launcher: JobLauncher,
        kueue: object | None,
        gate_store: GateStateStore,
        capacity: ClusterCapacitySource,
        leader: LeaderElector | None,
        clock: object | None,
        metrics: object | None,
        *,
        status_service: QueueStatusService | None = None,
        preemption: object | None = None,
        event_consumer: object | None = None,
        stream: object | None = None,
        window_controller: WindowController | None = None,
        hysteresis: Hysteresis | None = None,
        window_publisher: WindowPublisher | None = None,
        dispatcher: Dispatcher | None = None,
        fence_guard: FenceGuard | None = None,
        watermark: WatermarkTrigger | None = None,
        quota_exclusions: Callable[[list[Any], datetime], Awaitable[frozenset[str]]]
        | None = None,
        policy_store: PolicyStore | None = None,
        live_store: LiveStore | None = None,
        policy_runtime: PolicyRuntime | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._settings = settings
        self._calendar_source = calendar_reloader
        self._repos = repos
        self._launcher = launcher
        self._kueue = kueue
        self._gate_store = gate_store
        self._capacity = capacity
        self._leader = leader
        self._clock = clock
        self._metrics = metrics
        self._status = status_service
        self._preemption = preemption
        self._events = event_consumer
        self._stream = stream
        self._controller = window_controller
        self._controller_injected = window_controller is not None
        self._hysteresis = hysteresis or _default_hysteresis(settings)
        self._tp8_hysteresis = _tp8_hysteresis(settings)
        self._publisher = window_publisher or WindowPublisher(gate_store, metrics)
        self._watermark = watermark or WatermarkTrigger.from_settings(settings)
        self._quota_exclusions = quota_exclusions
        self._policy_runtime = policy_runtime or PolicyRuntime(policy_store)
        self._live_store = live_store
        self._fence = fence_guard or FenceGuard(leader)
        self._dispatcher = dispatcher or _default_dispatcher(
            repos, launcher, settings, metrics, self._fence
        )
        self._monotonic = monotonic
        self._sleep = sleep
        self._calendar: TidalCalendar | None = None
        self._window_opened_at: datetime | None = None
        self._drained: set[str] = set()
        self._band_drained: set[str] = set()

    async def run_once(self, now: datetime) -> CycleReport:
        require_aware(now)
        state = CycleState()
        if not await self._leader_ok():
            state.leadership_lost = True
            return self._report(state, WindowPhase.CLOSED, True, 0.0, 0)
        calendar = await self._safe(state, "calendar", self._calendar_source.get)
        if calendar is None:
            return self._report(state, WindowPhase.CLOSED, True, 0.0, 0)
        await self._safe(state, "policy", self._policy_runtime.refresh)
        loaded_policy = self._policy_runtime.policy
        policy = loaded_policy if self._policy_runtime.enforced else None
        self._sync_controller(calendar)
        gate = await self._safe(state, "gate", self._gate_store.read)
        stale = self._is_stale(gate, now)
        headroom = 0.0 if stale else gate.snapshot.headroom
        # P1-3/P3-2: trust the watchdog's composed decision (hysteresis + TP8
        # gate + emergency hold) instead of re-deriving a second, drifting
        # hysteresis here.  A locally stale gate still fails closed.
        gate_admittable = bool(
            not stale
            and gate is not None
            and gate.snapshot.admittable
            and not gate.emergency
        )
        running, admitted = await self._counts(state, now)
        capacity = await self._safe(state, "capacity", self._capacity.snapshot)
        watermark = self._evaluate_watermark(capacity, running, admitted)
        window_open = effective_window_open(calendar.is_open(now), watermark.active)
        default_ok = self._hysteresis.update(headroom, window_open)
        tp8_ok = (
            self._tp8_hysteresis.update(headroom, window_open)
            if self._tp8_hysteresis is not None
            else True
        )
        admittable = default_ok and tp8_ok and gate_admittable
        previous = self._controller.phase  # type: ignore[union-attr]
        decision = self._controller.evaluate(  # type: ignore[union-attr]
            now, eligible=window_open, admittable=admittable, running=running
        )
        self._track_window_open(previous, decision, now)
        await self._safe(
            state,
            "window_publish",
            lambda: self._publish_window(decision, now, headroom, watermark),
        )
        if not await self._ensure_leader(state):
            return self._report(state, decision.phase, stale, headroom, 0)
        # P0-2: a leader must recover CLAIMED queue rows whose lease expired
        # (crashed replica, SIGKILL mid-batch, failed dispatch) before trying
        # to admit anything from the queue.
        await self._safe(state, "reclaim", lambda: self._reclaim_claims(state))
        plan = (
            self._plan(
                calendar, now, headroom, running, admitted, capacity, policy=policy
            )
            if capacity is not None
            else None
        )
        await self._safe(state, "kueue", lambda: self._reconcile_kueue(state, decision, now))
        if not await self._ensure_leader(state):
            return self._report(state, decision.phase, stale, headroom, plan.batch_size if plan else 0)
        if plan is not None and capacity is not None:
            await self._safe(
                state,
                "admission",
                lambda: self._admission(
                    state, now, decision, plan, admittable, stale, capacity, policy=policy
                ),
            )
            if state.leadership_lost:
                # A deposed leader must not proceed to any further write phase.
                return self._report(
                    state,
                    decision.phase,
                    stale,
                    headroom,
                    plan.batch_size if plan else 0,
                )
        await self._safe(
            state,
            "policy_actions",
            lambda: self._policy_actions(state, now, policy, decision, admittable, stale),
        )
        await self._safe(state, "expiry", lambda: self._expire(state, now))
        await self._safe(state, "drain", lambda: self._drain(state, calendar, now))
        await self._safe(state, "preemption", lambda: self._compensate(state, now))
        await self._safe(state, "events", lambda: self._poll_events(state, now))
        await self._safe(state, "snapshot", lambda: self._publish_snapshot(state, now, decision, plan, headroom, running, stale))
        await self._safe(
            state,
            "live",
            lambda: self._publish_live(now, decision, plan, headroom, loaded_policy),
        )
        return self._report(
            state, decision.phase, stale, headroom, plan.batch_size if plan else 0
        )

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        try:
            while not stop_event.is_set():
                started = self._monotonic()
                await self._leader_step()
                if self._leader is None or self._leader.is_leader:
                    try:
                        now = await self._now()
                        await self.run_once(now)
                        await self._safe_metric("observe_cycle", self._monotonic() - started)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("scheduler cycle failed")
                        await self._safe_metric("cycle_error")
                delay = self.next_delay(self._monotonic() - started)
                await self._wait(stop_event, delay)
        finally:
            if self._leader is not None:
                await self._leader.release()

    # -- leader -------------------------------------------------------------
    async def _leader_step(self) -> None:
        if self._leader is None:
            return
        if self._leader.is_leader:
            ok = await self._leader.renew()
        else:
            ok = await self._leader.try_acquire()
        await self._safe_metric("set_leader", ok)

    async def _leader_ok(self) -> bool:
        if self._leader is None:
            return True
        return await self._leader.confirm()

    async def _ensure_leader(self, state: CycleState) -> bool:
        if await self._leader_ok():
            return True
        state.leadership_lost = True
        return False

    # -- phases -------------------------------------------------------------
    async def _publish_window(
        self,
        decision: WindowDecision,
        now: datetime,
        headroom: float,
        watermark: WatermarkDecision,
    ) -> None:
        await self._publisher.publish(decision, now, headroom=headroom)
        await self._safe_metric("set_phase", decision.phase)
        await self._safe_metric("set_headroom", headroom)
        await self._safe_metric("set_window_open", decision.window_open)
        await self._safe_metric(
            "set_watermark", watermark.active, watermark.usage
        )

    def _evaluate_watermark(
        self,
        capacity: object | None,
        running: int,
        admitted: int,
    ) -> WatermarkDecision:
        if capacity is None:
            # No capacity snapshot means no usage evidence: never open by load.
            return self._watermark.evaluate(1.0)
        usage = capacity_usage_ratio(
            capacity,  # type: ignore[arg-type]
            running=running,
            admitted_not_started=admitted,
            density_cap_per_node=self._settings.density_cap_per_node,
            ref_cpu_per_agent=self._settings.ref_cpu_per_agent,
        )
        return self._watermark.evaluate(usage)

    async def _reconcile_kueue(
        self, state: CycleState, decision: WindowDecision, now: datetime
    ) -> None:
        if self._kueue is None:
            return
        desired = self._kueue.desired(decision, now=now)  # type: ignore[attr-defined]
        if desired == self._kueue.applied:  # type: ignore[attr-defined]
            return
        fence = self._leader.fence if self._leader is not None else 0
        applied = await self._kueue.reconcile(desired, fence=fence)  # type: ignore[attr-defined]
        state.kueue_applied = bool(applied)

    def _sync_controller(self, calendar: TidalCalendar) -> None:
        if self._controller is None:
            self._controller = WindowController(calendar, self._settings)
        elif not self._controller_injected and self._calendar is not calendar:
            previous = self._controller
            self._controller = WindowController(
                calendar,
                self._settings,
                phase=previous.phase,
                last_change=previous.last_change,
            )
        self._calendar = calendar

    def _track_window_open(
        self, previous: WindowPhase, decision: WindowDecision, now: datetime
    ) -> None:
        if decision.phase is WindowPhase.OPEN and previous is not WindowPhase.OPEN:
            self._window_opened_at = now
            # P2-1: drain bookkeeping is window-scoped; a task drained in the
            # previous window must be drainable again if it runs again.
            self._drained.clear()
            self._band_drained.clear()
        elif decision.phase is WindowPhase.CLOSED:
            self._window_opened_at = None
            self._drained.clear()
            self._band_drained.clear()

    async def _now(self) -> datetime:
        if self._clock is None:
            return datetime.now(UTC)
        value = self._clock.now()  # type: ignore[attr-defined]
        if inspect.isawaitable(value):
            value = await value
        return value

    def next_delay(self, elapsed: float) -> float:
        return max(0.0, float(self._settings.schedule_interval_s) - elapsed)

    async def _wait(self, stop_event: asyncio.Event, delay: float) -> None:
        if self._sleep is not None:
            await self._sleep(delay)
            return
        if delay <= 0:
            return
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
        except TimeoutError:
            return

    def _report(
        self,
        state: CycleState,
        phase: WindowPhase,
        stale: bool,
        headroom: float,
        batch_size: int,
    ) -> CycleReport:
        return CycleReport(
            leader=not state.leadership_lost,
            leadership_lost=state.leadership_lost,
            phase=phase,
            stale=stale,
            headroom=headroom,
            batch_size=batch_size,
            dispatched=tuple(state.dispatched),
            expired=tuple(state.expired),
            drained=tuple(state.drained),
            preempted=state.preempted,
            events=state.events,
            kueue_applied=state.kueue_applied,
            errors=tuple(state.errors),
        )



def next_window_start(calendar: TidalCalendar, now: datetime) -> datetime | None:
    """Next admission window start used when requeueing preempted tasks."""

    if calendar.is_open(now):
        end = calendar.window_end(now)
        if end is None:
            return None
        return calendar.next_transition(end)
    return calendar.next_transition(now)