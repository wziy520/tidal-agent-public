"""E2E D-014: a sustained low-usage watermark opens a calendar-closed window."""

from __future__ import annotations

from datetime import datetime

from services.scheduler.window_state import WindowPhase
from services.wiring.memory_stack import TZ, build_memory_stack, make_memory_settings
from tests.e2e.conftest import client_for, login, submit_queued
from tidal.statemachine import TaskState

NOON = datetime(2026, 11, 20, 12, 0, tzinfo=TZ)  # Friday midday: calendar closed


async def test_low_watermark_admits_when_calendar_is_closed() -> None:
    settings = make_memory_settings(
        watermark_streak=1,
        watermark_low=0.30,
        start_streak=1,
        min_state_s=0,
    )
    stack = build_memory_stack(now=NOON, settings=settings)
    assert stack.calendar.is_open(NOON) is False

    async with client_for(stack.apiserver) as api:
        token, _tenant = await login(api)
        task_id = await submit_queued(api, token)

    # P1-3: the scheduler admits only when the watchdog's composed snapshot is
    # admittable, and the watchdog learns the watermark-opened window from the
    # scheduler's published state.  One warm-up cycle converges the pair.
    snapshot = None
    report = None
    for _ in range(2):
        snapshot = await stack.run_watchdog()
        report = await stack.run_scheduler()
    assert snapshot is not None and report is not None
    assert snapshot.headroom >= settings.theta_start

    assert report.phase is WindowPhase.OPEN
    assert report.dispatched == (task_id,)
    task = await stack.task_repo.get(task_id)
    assert task is not None and task.state is TaskState.ADMITTED
    assert stack.launcher.launch_count(task_id) == 1


async def test_watermark_can_be_disabled(stack) -> None:
    """The no-trigger path stays closed outside the calendar window."""

    settings = make_memory_settings(watermark_trigger=False)
    closed_stack = build_memory_stack(now=NOON, settings=settings)
    assert closed_stack.calendar.is_open(NOON) is False
    snapshot = await closed_stack.run_watchdog()
    assert snapshot.headroom >= settings.theta_start
    report = await closed_stack.run_scheduler()
    assert report.phase is WindowPhase.CLOSED
    assert report.dispatched == ()