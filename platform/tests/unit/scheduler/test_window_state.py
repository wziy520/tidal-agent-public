"""S-02: window phase controller, desired Kueue state and calendar reload."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from services.scheduler.window_state import (
    CalendarReloader,
    ClusterQueueDesired,
    WindowController,
    WindowPhase,
    WindowPublisher,
    WindowState,
    build_window_state,
    desired_cluster_queue,
)
from tests.conftest import FIXED_NOW
from tidal.calendar import Override, TidalCalendar
from tidal.config import TidalSettings

TZ = ZoneInfo("Asia/Shanghai")


def cal(override: Override = Override.AUTO) -> TidalCalendar:
    return TidalCalendar.default_2026(override=override)


def controller(**kwargs: Any) -> WindowController:
    settings = TidalSettings()
    return WindowController(
        cal(),
        settings,
        phase=kwargs.pop("phase", WindowPhase.CLOSED),
        last_change=kwargs.pop("last_change", FIXED_NOW),
        **kwargs,
    )


def test_open_requires_start_streak__closed_eligible_admittable__opens_after_three() -> None:
    ctrl = controller()
    now = FIXED_NOW
    decisions = [ctrl.evaluate(now, eligible=True, admittable=True, running=0) for _ in range(3)]
    assert [d.phase for d in decisions] == [
        WindowPhase.CLOSED,
        WindowPhase.CLOSED,
        WindowPhase.OPEN,
    ]
    assert decisions[-1].changed is True


def test_open_dwell__one_stop_sample__stays_open() -> None:
    ctrl = controller(phase=WindowPhase.OPEN)
    decision = ctrl.evaluate(FIXED_NOW, eligible=True, admittable=False, running=5)
    assert decision.phase is WindowPhase.OPEN
    assert decision.changed is False


def test_open_dwell__two_stop_samples__pauses_without_dwell() -> None:
    ctrl = controller(phase=WindowPhase.OPEN, last_change=FIXED_NOW - timedelta(minutes=20))
    ctrl.evaluate(FIXED_NOW, eligible=True, admittable=False, running=5)
    decision = ctrl.evaluate(
        FIXED_NOW + timedelta(seconds=5), eligible=True, admittable=False, running=5
    )
    assert decision.phase is WindowPhase.PAUSED_BY_SLO


def test_min_dwell__open_to_paused_inside_dwell__rejected() -> None:
    ctrl = controller(phase=WindowPhase.OPEN, last_change=FIXED_NOW)
    ctrl.evaluate(FIXED_NOW, eligible=True, admittable=False, running=5)
    decision = ctrl.evaluate(
        FIXED_NOW + timedelta(seconds=5), eligible=True, admittable=False, running=5
    )
    assert decision.phase is WindowPhase.OPEN
    assert "dwell" in decision.reason


def test_paused__admittable_restored__requires_start_streak() -> None:
    ctrl = controller(phase=WindowPhase.PAUSED_BY_SLO, last_change=FIXED_NOW - timedelta(hours=1))
    phases = [
        ctrl.evaluate(FIXED_NOW + timedelta(seconds=5 * i), eligible=True, admittable=True, running=3).phase
        for i in range(3)
    ]
    assert phases == [WindowPhase.PAUSED_BY_SLO, WindowPhase.PAUSED_BY_SLO, WindowPhase.OPEN]


def test_window_close__not_eligible__draining_then_closed() -> None:
    ctrl = controller(phase=WindowPhase.OPEN)
    decision = ctrl.evaluate(FIXED_NOW, eligible=False, admittable=False, running=4)
    assert decision.phase is WindowPhase.DRAINING
    closed = ctrl.evaluate(FIXED_NOW + timedelta(seconds=5), eligible=False, admittable=False, running=0)
    assert closed.phase is WindowPhase.CLOSED


def test_draining__running_tasks_before_close__stays_draining() -> None:
    ctrl = controller(phase=WindowPhase.OPEN)
    ctrl.evaluate(FIXED_NOW, eligible=False, admittable=False, running=4)
    decision = ctrl.evaluate(FIXED_NOW + timedelta(seconds=5), eligible=False, admittable=False, running=4)
    assert decision.phase is WindowPhase.DRAINING


def test_draining__early_exit_does_not_reopen_before_close() -> None:
    # 07:40 still inside the window: drain starts, running hits zero early.
    early = datetime(2026, 11, 21, 7, 40, tzinfo=TZ)
    ctrl = controller(phase=WindowPhase.OPEN, last_change=early - timedelta(hours=1))
    assert ctrl.evaluate(early, eligible=True, admittable=True, running=0).phase is WindowPhase.OPEN
    ctrl.force_pause(early)
    ctrl.clear_emergency_hold()
    draining = ctrl.evaluate(early, eligible=True, admittable=True, running=1)
    assert draining.phase is WindowPhase.PAUSED_BY_SLO


def test_force_pause__emergency_hold__blocks_reopen_until_cleared() -> None:
    ctrl = controller(phase=WindowPhase.OPEN, last_change=FIXED_NOW - timedelta(hours=1))
    ctrl.force_pause(FIXED_NOW, reason="emergency")
    assert ctrl.phase is WindowPhase.PAUSED_BY_SLO
    for _ in range(5):
        decision = ctrl.evaluate(FIXED_NOW + timedelta(seconds=5), eligible=True, admittable=True, running=1)
        assert decision.phase is WindowPhase.PAUSED_BY_SLO
    ctrl.clear_emergency_hold()
    for _ in range(3):
        decision = ctrl.evaluate(FIXED_NOW + timedelta(seconds=10), eligible=True, admittable=True, running=1)
    assert decision.phase is WindowPhase.OPEN


def test_force_closed_override__open_phase__drains() -> None:
    ctrl = WindowController(
        cal(Override.FORCE_CLOSED), TidalSettings(), phase=WindowPhase.OPEN
    )
    decision = ctrl.evaluate(FIXED_NOW, eligible=False, admittable=True, running=9)
    assert decision.phase is WindowPhase.DRAINING
    assert decision.eligible is False


def test_decision_publishes_transition_and_drain_at() -> None:
    ctrl = controller(phase=WindowPhase.OPEN)
    decision = ctrl.evaluate(FIXED_NOW, eligible=True, admittable=True, running=1)
    assert decision.next_transition_at is not None
    assert decision.next_transition_at > FIXED_NOW
    assert decision.drain_at is not None
    assert decision.drain_at < decision.next_transition_at


@pytest.mark.parametrize(
    ("phase", "stop_policy", "nominal", "lend"),
    [
        (WindowPhase.CLOSED, "HoldAndDrain", 0, 0),
        (WindowPhase.OPEN, None, 20_000, 60_000),
        (WindowPhase.PAUSED_BY_SLO, "Hold", 20_000, 60_000),
        (WindowPhase.DRAINING, "HoldAndDrain", 20_000, 60_000),
    ],
)
def test_desired_cluster_queue__phase_mapping(phase, stop_policy, nominal, lend) -> None:
    ctrl = controller(phase=phase)
    decision = ctrl.evaluate(FIXED_NOW, eligible=phase is not WindowPhase.CLOSED, admittable=True, running=1)
    desired = desired_cluster_queue(decision, night_cpu=20_000, lend_limit=60_000, now=FIXED_NOW)
    assert desired.agent_nominal_cpu == nominal
    assert desired.agent_stop_policy == stop_policy
    assert desired.inference_lending_limit == lend


def test_desired_cluster_queue__five_minutes_before_open__preheats() -> None:
    # D-014 default window starts at 18:00 (aligned with TidalSettings).
    now = datetime(2026, 11, 20, 17, 57, tzinfo=TZ)
    ctrl = controller(phase=WindowPhase.CLOSED)
    decision = ctrl.evaluate(now, eligible=False, admittable=False, running=0)
    desired = desired_cluster_queue(decision, night_cpu=20_000, lend_limit=60_000, now=now)
    assert decision.next_transition_at is not None
    assert desired.agent_nominal_cpu == 20_000
    assert desired.agent_stop_policy == "Hold"


def test_build_window_state__snapshot_fields() -> None:
    ctrl = controller(phase=WindowPhase.OPEN)
    decision = ctrl.evaluate(FIXED_NOW, eligible=True, admittable=True, running=1)
    state = build_window_state(decision, FIXED_NOW, headroom=0.42)
    assert isinstance(state, WindowState)
    assert state.phase is WindowPhase.OPEN
    assert state.open is True
    assert state.headroom == 0.42
    assert state.ts == FIXED_NOW


class FakeSource:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls = 0

    async def load(self) -> tuple[int, TidalCalendar]:
        self.calls += 1
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


async def test_calendar_reloader__version_change__swaps_and_keeps_failure() -> None:
    first = cal()
    second = cal(Override.FORCE_OPEN)
    source = FakeSource([(1, first), (2, second), RuntimeError("boom")])
    reloader = CalendarReloader(source, initial_calendar=first, initial_version=1)
    assert await reloader.get() is first
    assert await reloader.get() is second
    assert reloader.version == 2
    # Failure keeps the last good calendar and records the failure.
    assert await reloader.get() is second
    assert reloader.failures == 1


class FailingStore:
    async def write_window_state(self, state: WindowState) -> None:
        raise RuntimeError("redis down")


class RecordingStore:
    def __init__(self) -> None:
        self.states: list[WindowState] = []

    async def write_window_state(self, state: WindowState) -> None:
        self.states.append(state)


async def test_window_publisher__write_failure__does_not_raise_and_counts() -> None:
    class Metrics:
        def __init__(self) -> None:
            self.failures = 0

        def window_publish_failure(self) -> None:
            self.failures += 1

    metrics = Metrics()
    publisher = WindowPublisher(FailingStore(), metrics=metrics)
    ctrl = controller(phase=WindowPhase.OPEN)
    decision = ctrl.evaluate(FIXED_NOW, eligible=True, admittable=True, running=1)
    assert await publisher.publish(decision, FIXED_NOW, headroom=0.5) is None
    assert metrics.failures == 1


async def test_window_publisher__success__writes_state() -> None:
    store = RecordingStore()
    publisher = WindowPublisher(store)
    ctrl = controller(phase=WindowPhase.OPEN)
    decision = ctrl.evaluate(FIXED_NOW, eligible=True, admittable=True, running=1)
    state = await publisher.publish(decision, FIXED_NOW, headroom=0.5)
    assert state is not None and store.states == [state]


def test_cluster_queue_desired_is_frozen() -> None:
    desired = ClusterQueueDesired(agent_nominal_cpu=1, agent_stop_policy="Hold", inference_lending_limit=2)
    with pytest.raises(FrozenInstanceError):
        desired.agent_nominal_cpu = 3  # type: ignore[misc]