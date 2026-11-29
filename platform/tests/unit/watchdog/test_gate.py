"""W-04: headroom gate composition, hysteresis and TP8 pool thresholds."""

from __future__ import annotations

from datetime import datetime

import pytest

from services.scheduler.window_state import WindowPhase, WindowState
from services.watchdog.gate import GateController
from services.watchdog.signals import SIGNAL_SPECS, SignalBundle
from tests.conftest import FIXED_NOW
from tidal.config import TidalSettings


def healthy(**overrides: float) -> SignalBundle:
    values = {
        "ttft_p99_s": 2.5,  # margin 0.5 at the 5s redline (D-019)
        "tpot_p99_s": 0.03,
        "error_ratio": 0.0,
        "queue_depth": 10.0,
        "kv_free_ratio": 0.7,
        "cpu_free_ratio": 0.6,
        "mem_free_ratio": 0.8,
        "psi_cpu": 0.02,
    }
    values.update(overrides)
    return SignalBundle(values=values, stale_signals=(), missing_signals=(), ts=FIXED_NOW)


def failing(**overrides: float) -> SignalBundle:
    values = {spec.name: spec.fail_value for spec in SIGNAL_SPECS}
    values.update(overrides)
    return SignalBundle(values=values, stale_signals=(), missing_signals=(), ts=FIXED_NOW)


def training(**overrides: float) -> SignalBundle:
    values = {
        "training_psi_cpu": 0.02,
        "training_dataloader_stall_s": 0.2,
        "training_throughput_degradation_ratio": 0.05,
    }
    values.update(overrides)
    return SignalBundle(values=values, stale_signals=(), missing_signals=(), ts=FIXED_NOW)


def window(open_: bool = True, phase: WindowPhase = WindowPhase.OPEN) -> WindowState:
    return WindowState(
        phase=phase,
        open=open_,
        next_transition_at=None,
        drain_at=None,
        ts=FIXED_NOW,
    )


def controller(**kwargs) -> GateController:
    return GateController(TidalSettings(), **kwargs)


def test_healthy__opens_after_start_streak() -> None:
    gate = controller()
    snapshots = [gate.evaluate(healthy(), window(), FIXED_NOW) for _ in range(3)]
    assert snapshots[-1].admittable is True
    assert snapshots[0].admittable is False
    assert snapshots[-1].headroom == 0.5
    assert snapshots[-1].window_open is True
    assert snapshots[-1].pool_thresholds == {
        "default": 0.25,
        "tp8": 0.35,
        "training": 0.25,
    }
    assert snapshots[-1].margins["ttft_p99_s"] == 0.5


def test_two_samples_below_stop__pauses() -> None:
    gate = controller()
    for _ in range(3):
        gate.evaluate(healthy(), window(), FIXED_NOW)
    assert gate.evaluate(failing(), window(), FIXED_NOW).admittable is True
    paused = gate.evaluate(failing(), window(), FIXED_NOW)
    assert paused.admittable is False
    assert paused.headroom < 0.2


def test_stale_signals__headroom_zero_and_closed() -> None:
    bundle = healthy(ttft_p99_s=5.0)  # raw redline -> margin 0
    snapshot = controller().evaluate(bundle, window(), FIXED_NOW)
    assert snapshot.headroom == 0.0
    assert snapshot.admittable is False


def test_empty_signals__zero_headroom() -> None:
    empty = SignalBundle(values={}, stale_signals=(), missing_signals=(), ts=FIXED_NOW)
    snapshot = controller().evaluate(empty, window(), FIXED_NOW)
    assert snapshot.headroom == 0.0


def test_window_missing__window_closed_and_not_admittable() -> None:
    gate = controller()
    snapshot = gate.evaluate(healthy(), None, FIXED_NOW)
    assert snapshot.window_open is False
    assert snapshot.admittable is False


def test_tp8_pool__required__higher_threshold_blocks() -> None:
    gate = controller(tp8_required=True)
    for _ in range(3):
        # margin 0.30: above default 0.25, below tp8 0.35.
        snapshot = gate.evaluate(healthy(ttft_p99_s=3.5), window(), FIXED_NOW)
    assert snapshot.headroom == pytest.approx(0.30)
    assert snapshot.admittable is False


def test_tp8_pool__not_required__default_only() -> None:
    gate = controller(tp8_required=False)
    for _ in range(3):
        snapshot = gate.evaluate(healthy(), window(), FIXED_NOW)
    assert snapshot.admittable is True


def test_force_pause__immediate_and_recovery_needs_streak() -> None:
    gate = controller()
    for _ in range(3):
        gate.evaluate(healthy(), window(), FIXED_NOW)
    gate.force_pause("emergency")
    assert gate.evaluate(healthy(), window(), FIXED_NOW).admittable is False
    gate.clear_emergency_hold()
    results = [gate.evaluate(healthy(), window(), FIXED_NOW).admittable for _ in range(3)]
    assert results[-1] is True


def test_training_pool__independent_min_composition() -> None:
    gate = controller()
    snapshot = gate.evaluate(
        healthy(), window(), FIXED_NOW, training_bundle=training()
    )
    # Inference margin 0.5, training psi margin 0.8 -> overall short board.
    assert snapshot.headroom == 0.5
    assert gate.pool_headroom == {"default": 0.5, "training": 0.8}
    assert snapshot.margins["training:training_psi_cpu"] == 0.8


def test_training_pool__degraded_throughput__constrains_overall() -> None:
    gate = controller()
    snapshot = gate.evaluate(
        healthy(),
        window(),
        FIXED_NOW,
        training_bundle=training(training_throughput_degradation_ratio=0.27),
    )
    assert snapshot.headroom == pytest.approx(0.1)
    assert gate.pool_headroom["training"] == pytest.approx(0.1)
    assert snapshot.admittable is False


def test_training_pool__missing_signal__fails_closed_per_pool() -> None:
    gate = controller()
    empty = SignalBundle(values={}, stale_signals=(), missing_signals=(), ts=FIXED_NOW)
    snapshot = gate.evaluate(healthy(), window(), FIXED_NOW, training_bundle=empty)
    assert snapshot.headroom == 0.0
    assert gate.pool_headroom["training"] == 0.0


def test_training_pool__not_observed__does_not_constrain_inference() -> None:
    gate = controller()
    snapshot = gate.evaluate(healthy(), window(), FIXED_NOW)
    assert snapshot.headroom == 0.5
    assert gate.pool_headroom["training"] == 1.0


def test_ts_is_injected_now() -> None:
    now = datetime(2026, 11, 20, 22, 0, tzinfo=FIXED_NOW.tzinfo)
    assert controller().evaluate(healthy(), window(), now).ts == now