"""D-014: load watermark trigger and calendar-OR-watermark composition."""

from __future__ import annotations

import pytest

from services.scheduler.admission import compute_capacity_slots
from services.scheduler.ports import CapacitySnapshot
from services.scheduler.watermark import (
    WatermarkDecision,
    WatermarkTrigger,
    capacity_usage_ratio,
    effective_window_open,
)
from tidal.config import TidalSettings
from tidal.errors import ValidationError


def trigger(**kwargs) -> WatermarkTrigger:
    values = {"low": 0.30, "streak": 4, "close_streak": 2}
    values.update(kwargs)
    return WatermarkTrigger(**values)


def test_from_settings__carries_contract_defaults() -> None:
    settings = TidalSettings()
    wm = WatermarkTrigger.from_settings(settings)
    assert settings.watermark_trigger is True
    assert settings.watermark_low == 0.30
    assert settings.watermark_streak == 4
    assert settings.watermark_close_streak == 2
    assert wm.active is False


def test_open__requires_four_consecutive_low_samples() -> None:
    wm = trigger()
    decisions = [wm.evaluate(0.10) for _ in range(4)]
    assert [d.active for d in decisions] == [False, False, False, True]
    assert decisions[-1].reason == "triggered"
    assert decisions[-1].changed is True


def test_open__usage_spike_resets_priming_streak() -> None:
    wm = trigger()
    assert wm.evaluate(0.10).reason == "priming"
    assert wm.evaluate(0.10).reason == "priming"
    assert wm.evaluate(0.50).reason == "usage_high"
    decisions = [wm.evaluate(0.10) for _ in range(3)]
    assert decisions[-1].active is False
    assert wm.evaluate(0.10).active is True


def test_close__needs_two_consecutive_high_samples() -> None:
    wm = trigger(streak=1)
    assert wm.evaluate(0.10).active is True
    recovering = wm.evaluate(0.40)
    assert recovering.active is True
    assert recovering.reason == "recovering"
    assert wm.evaluate(0.10).reason == "active"  # recovery aborted
    assert wm.evaluate(0.40).active is True
    released = wm.evaluate(0.40)
    assert released.active is False
    assert released.reason == "released"
    assert released.changed is True


def test_disable__forces_inactive() -> None:
    wm = trigger(streak=1)
    wm.evaluate(0.10)
    disabled = trigger(enabled=False, streak=1)
    decision = disabled.evaluate(0.10)
    assert decision.active is False
    assert decision.reason == "disabled"


def test_usage__clamped_and_invalid_thresholds_rejected() -> None:
    wm = trigger()
    assert wm.evaluate(-1.0).usage == 0.0
    assert wm.evaluate(2.0).usage == 1.0
    with pytest.raises(ValidationError):
        WatermarkTrigger(low=0.0)
    with pytest.raises(ValidationError):
        WatermarkTrigger(streak=0)


def test_capacity_usage_ratio__matches_admission_slots() -> None:
    capacity = CapacitySnapshot(
        node_count=10,
        allocatable_cpu=2560.0,
        allocatable_mem_gb=20480.0,
        agent_cpu_budget=960.0,
    )
    slots = compute_capacity_slots(10, 96, 960.0, 2.0)
    assert slots == 480
    usage = capacity_usage_ratio(
        capacity,
        running=24,
        admitted_not_started=24,
        density_cap_per_node=96,
        ref_cpu_per_agent=2.0,
    )
    assert usage == 0.1


def test_capacity_usage_ratio__zero_slots_is_full_usage() -> None:
    capacity = CapacitySnapshot(
        node_count=0,
        allocatable_cpu=0.0,
        allocatable_mem_gb=0.0,
        agent_cpu_budget=0.0,
    )
    assert (
        capacity_usage_ratio(
            capacity,
            running=0,
            admitted_not_started=0,
            density_cap_per_node=96,
            ref_cpu_per_agent=2.0,
        )
        == 1.0
    )


@pytest.mark.parametrize(
    ("calendar_open", "watermark_active", "expected"),
    [
        (False, False, False),
        (False, True, True),
        (True, False, True),
        (True, True, True),
    ],
)
def test_effective_window_open__calendar_or_watermark(
    calendar_open: bool, watermark_active: bool, expected: bool
) -> None:
    assert effective_window_open(calendar_open, watermark_active) is expected


def test_decision_is_frozen() -> None:
    decision = WatermarkDecision(True, 0.1, False, "active")
    with pytest.raises(AttributeError):
        decision.active = False  # type: ignore[misc]