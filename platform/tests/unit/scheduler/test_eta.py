"""US-004 queue position ETA estimate and snapshot serialisation."""

from __future__ import annotations

from datetime import timedelta

from services.scheduler.eta import ETAInterval, QueueSnapshot, estimate_eta
from services.scheduler.window_state import WindowPhase
from tests.conftest import FIXED_NOW


def test_eta__inside_capacity__now_with_high_confidence() -> None:
    eta = estimate_eta(
        10,
        capacity_slots=100,
        mean_service_s=1800,
        now=FIXED_NOW,
        window_end=None,
        drain_lead=timedelta(minutes=15),
    )
    assert eta.p50 == FIXED_NOW
    assert eta.p90 == FIXED_NOW
    assert eta.confidence == "high"


def test_eta__behind_capacity__position_approximation() -> None:
    eta = estimate_eta(
        1100,
        capacity_slots=1000,
        mean_service_s=1800,
        now=FIXED_NOW,
        window_end=None,
        drain_lead=timedelta(minutes=15),
    )
    assert eta.p50 == FIXED_NOW + timedelta(seconds=180)
    assert eta.p90 == FIXED_NOW + timedelta(seconds=324)
    assert eta.confidence == "medium"


def test_eta__cross_window_with_next_start__low_confidence() -> None:
    now = FIXED_NOW
    window_end = now + timedelta(minutes=30)
    next_start = now + timedelta(hours=23)
    eta = estimate_eta(
        1500,
        capacity_slots=1000,
        mean_service_s=1800,
        now=now,
        window_end=window_end,
        drain_lead=timedelta(minutes=15),
        next_window_start=next_start,
    )
    assert eta.p50 == next_start
    assert eta.p90 > eta.p50
    assert eta.confidence == "low"
    assert eta.basis == "cross_window"


def test_eta__cross_window_without_next_start__unknown() -> None:
    eta = estimate_eta(
        1500,
        capacity_slots=1000,
        mean_service_s=1800,
        now=FIXED_NOW,
        window_end=FIXED_NOW + timedelta(minutes=30),
        drain_lead=timedelta(minutes=15),
    )
    assert eta.p50 is None
    assert eta.confidence == "unknown"
    assert eta.basis == "cross_window_unknown"


def test_eta__no_capacity__unknown() -> None:
    eta = estimate_eta(
        5,
        capacity_slots=0,
        mean_service_s=1800,
        now=FIXED_NOW,
        window_end=None,
        drain_lead=timedelta(minutes=15),
    )
    assert eta.p50 is None
    assert eta.basis == "no_capacity"


def test_eta__not_queued__unknown() -> None:
    eta = estimate_eta(
        0,
        capacity_slots=10,
        mean_service_s=1800,
        now=FIXED_NOW,
        window_end=None,
        drain_lead=timedelta(minutes=15),
    )
    assert eta.p50 is None
    assert eta.basis == "not_queued"


def test_eta__p90_never_before_p50() -> None:
    eta = estimate_eta(
        1010,
        capacity_slots=1000,
        mean_service_s=60,
        now=FIXED_NOW,
        window_end=None,
        drain_lead=timedelta(minutes=15),
    )
    assert isinstance(eta, ETAInterval)
    assert eta.p90 >= eta.p50


def test_queue_snapshot__roundtrip() -> None:
    snapshot = QueueSnapshot(
        ts=FIXED_NOW,
        phase=WindowPhase.OPEN,
        window_open=True,
        headroom=0.55,
        global_depth=42,
        depths={"tenant-1": 40, "tenant-2": 2},
        running=10,
        capacity_slots=1000,
        mean_service_s=1800.0,
    )
    restored = QueueSnapshot.from_dict(snapshot.to_dict())
    assert restored == snapshot