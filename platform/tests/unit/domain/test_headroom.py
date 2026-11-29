from __future__ import annotations

import math

import pytest

from tidal.errors import ValidationError
from tidal.headroom import Hysteresis, compute_headroom, normalize_margin
from tidal.models import HeadroomSnapshot


@pytest.mark.parametrize(
    ("value", "redline", "direction", "expected"),
    [
        (0.0, 1.5, "lower_better", 1.0),
        (0.75, 1.5, "lower_better", 0.5),
        (1.5, 1.5, "lower_better", 0.0),
        (3.0, 1.5, "lower_better", 0.0),
        (-1.0, 1.5, "lower_better", 1.0),
        (0.0, 0.5, "higher_better", 0.0),
        (0.25, 0.5, "higher_better", 0.5),
        (0.5, 0.5, "higher_better", 1.0),
        (0.9, 0.5, "higher_better", 1.0),
        (-0.1, 0.5, "higher_better", 0.0),
    ],
)
def test_normalize_margin__clamped(value, redline, direction, expected):
    assert normalize_margin(value, redline, direction) == pytest.approx(expected)


@pytest.mark.parametrize("redline", [0.0, -1.0])
def test_normalize_margin__non_positive_redline__zero(redline):
    assert normalize_margin(0.1, redline, "lower_better") == 0.0


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_normalize_margin__non_finite_value__zero(value):
    assert normalize_margin(value, 1.0, "lower_better") == 0.0


def test_normalize_margin__non_finite_redline__zero():
    assert normalize_margin(0.1, math.nan, "lower_better") == 0.0


def test_compute_headroom__min_semantics():
    snapshot = compute_headroom(
        {"ttft": 0.15, "tpot": 0.04, "queue_depth": 12.8},
        {"ttft": 1.5, "tpot": 0.08, "queue_depth": 64.0},
    )
    assert isinstance(snapshot, HeadroomSnapshot)
    assert snapshot.margins["ttft"] == pytest.approx(0.9)
    assert snapshot.margins["tpot"] == pytest.approx(0.5)
    assert snapshot.headroom == pytest.approx(min(snapshot.margins.values()))
    assert snapshot.headroom == pytest.approx(0.5)


def test_compute_headroom__redline_breach__zero():
    snapshot = compute_headroom({"ttft": 4.0}, {"ttft": 1.5})
    assert snapshot.headroom == 0.0


def test_compute_headroom__empty_signals__zero_fail_closed():
    snapshot = compute_headroom({}, {})
    assert snapshot.headroom == 0.0
    assert snapshot.margins == {}


def test_compute_headroom__unknown_signal_without_redline__zero():
    snapshot = compute_headroom({"mystery": 1.0}, {})
    assert snapshot.margins["mystery"] == 0.0
    assert snapshot.headroom == 0.0


def test_compute_headroom__unknown_signal_defaults_lower_better():
    snapshot = compute_headroom({"mystery": 0.5}, {"mystery": 1.0})
    assert snapshot.margins["mystery"] == pytest.approx(0.5)


def test_compute_headroom__explicit_higher_better_direction():
    snapshot = compute_headroom(
        {"kv_free": 0.25},
        {"kv_free": 0.5},
        directions={"kv_free": "higher_better"},
    )
    assert snapshot.margins["kv_free"] == pytest.approx(0.5)


def test_compute_headroom__nan_signal__fail_closed():
    snapshot = compute_headroom({"ttft": math.nan, "healthy": 0.0}, {"ttft": 1.5, "healthy": 1.0})
    assert snapshot.margins["ttft"] == 0.0
    assert snapshot.headroom == 0.0


def test_compute_headroom__snapshot_fail_closed_defaults():
    snapshot = compute_headroom({"ttft": 0.0}, {"ttft": 1.5})
    assert snapshot.window_open is False
    assert snapshot.admittable is False
    assert snapshot.pool_thresholds == {}
    assert snapshot.ts.tzinfo is not None


def test_hysteresis__defaults_match_contract_and_settings():
    from tidal.config import TidalSettings

    settings = TidalSettings()
    h = Hysteresis()
    assert h.theta_start == settings.theta_start == 0.25
    assert h.theta_stop == settings.theta_stop == 0.15
    assert h.stop_streak == settings.stop_streak == 2
    assert h.start_streak == settings.start_streak == 3
    assert h.state == "closed"


def test_hysteresis__start_requires_three_consecutive_samples():
    h = Hysteresis()
    assert h.update(0.40, True) is False
    assert h.update(0.40, True) is False
    assert h.state == "paused"
    assert h.update(0.40, True) is True
    assert h.state == "admittable"


def test_hysteresis__jitter_below_theta_start__stays_closed():
    h = Hysteresis()
    sequence = [0.24, 0.26, 0.24, 0.26, 0.24]
    assert all(h.update(value, True) is False for value in sequence)


def test_hysteresis__single_dip_below_stop__still_admittable():
    h = Hysteresis()
    assert h.update(0.5, True) is False
    assert h.update(0.5, True) is False
    assert h.update(0.5, True) is True
    assert h.update(0.10, True) is True
    assert h.update(0.5, True) is True


def test_hysteresis__two_consecutive_dips__stops():
    h = Hysteresis()
    for _ in range(3):
        h.update(0.5, True)
    assert h.update(0.5, True) is True
    assert h.update(0.10, True) is True
    assert h.update(0.10, True) is False
    assert h.state == "paused"


def test_hysteresis__stop_streak_one__single_dip_stops():
    h = Hysteresis(stop_streak=1)
    for _ in range(3):
        h.update(0.5, True)
    assert h.update(0.5, True) is True
    assert h.update(0.14, True) is False


def test_hysteresis__window_closed__false_and_reset():
    h = Hysteresis()
    for _ in range(3):
        h.update(0.5, True)
    assert h.update(0.5, True) is True
    assert h.update(0.5, False) is False
    assert h.state == "closed"
    assert h.update(0.5, True) is False
    assert h.update(0.5, True) is False
    assert h.update(0.5, True) is True


def test_hysteresis__exactly_theta_start__counts():
    h = Hysteresis()
    for _ in range(3):
        h.update(0.25, True)
    assert h.update(0.25, True) is True


def test_hysteresis__exactly_theta_stop__does_not_stop():
    h = Hysteresis()
    for _ in range(3):
        h.update(0.5, True)
    assert h.update(0.5, True) is True
    assert h.update(0.15, True) is True
    assert h.update(0.15, True) is True


def test_hysteresis__mid_band_while_paused__does_not_reopen():
    h = Hysteresis()
    for _ in range(3):
        h.update(0.5, True)
    h.update(0.5, True)
    h.update(0.10, True)
    assert h.update(0.10, True) is False
    for _ in range(10):
        assert h.update(0.20, True) is False


def test_hysteresis__force_pause__immediate_and_recovery_needs_streak():
    h = Hysteresis()
    for _ in range(3):
        h.update(0.5, True)
    assert h.update(0.5, True) is True
    h.force_pause("slo_emergency")
    assert h.state == "paused"
    assert h.update(0.9, True) is False
    assert h.update(0.9, True) is False
    assert h.update(0.9, True) is True


@pytest.mark.parametrize(
    "kwargs",
    [
        {"theta_start": 0.2, "theta_stop": 0.3},
        {"theta_start": 1.5},
        {"theta_stop": -0.1},
        {"stop_streak": 0},
        {"start_streak": 0},
    ],
)
def test_hysteresis__invalid_config__validation_error(kwargs):
    with pytest.raises(ValidationError):
        Hysteresis(**kwargs)


@pytest.mark.parametrize("value", [None, "not-a-number"])
def test_normalize_margin__non_numeric__zero(value):
    assert normalize_margin(value, 1.0, "lower_better") == 0.0


def test_hysteresis__pause_reason_exposed():
    h = Hysteresis()
    h.update(0.5, True)
    h.force_pause("emergency")
    assert h.pause_reason == "emergency"

def test_compute_headroom__missing_required_signal__fail_closed():
    snapshot = compute_headroom(
        {"ttft": 0.0},
        {"ttft": 1.5, "kv_free_ratio": 0.5},
        required={"ttft", "kv_free_ratio"},
    )
    assert snapshot.margins["kv_free_ratio"] == 0.0
    assert snapshot.headroom == 0.0


def test_compute_headroom__required_subset_present__healthy():
    snapshot = compute_headroom(
        {"ttft": 0.0},
        {"ttft": 1.5},
        required={"ttft"},
    )
    assert snapshot.headroom == pytest.approx(1.0)
