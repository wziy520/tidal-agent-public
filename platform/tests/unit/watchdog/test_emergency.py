"""W-05: emergency red-line detection, cooldown, hold and mining heuristic."""

from __future__ import annotations

from datetime import timedelta

from services.watchdog.emergency import EmergencyDecision, EmergencyDetector, detect_mining
from services.watchdog.signals import SIGNAL_SPECS, SignalBundle
from tests.conftest import FIXED_NOW
from tidal.config import TidalSettings


def raw(**overrides: float) -> SignalBundle:
    values = {spec.name: 0.0 for spec in SIGNAL_SPECS}
    values.update({"ttft_p99_s": 0.5, "queue_depth": 10.0, "kv_free_ratio": 0.6})
    values.update(overrides)
    return SignalBundle(values=values, stale_signals=(), missing_signals=(), ts=FIXED_NOW)


def detector(**kwargs) -> EmergencyDetector:
    kwargs.setdefault("nonce_factory", lambda: "nonce-1")
    return EmergencyDetector(TidalSettings(), **kwargs)


def test_ttft_redline__two_samples__triggers() -> None:
    det = detector()
    first = det.evaluate(raw(ttft_p99_s=11.0), FIXED_NOW, headroom=0.1, window_open=True)
    second = det.evaluate(
        raw(ttft_p99_s=11.0), FIXED_NOW + timedelta(seconds=30), headroom=0.05, window_open=True
    )
    assert first.triggered is False
    assert second.triggered is True
    assert second.reason == "ttft_redline"
    assert second.nonce == "nonce-1"
    assert second.need_slots > 0


def test_single_sample__no_trigger() -> None:
    assert detector().evaluate(
        raw(ttft_p99_s=11.0), FIXED_NOW, headroom=0.1, window_open=True
    ).triggered is False


def test_streak_resets_when_signal_recovers() -> None:
    det = detector()
    det.evaluate(raw(ttft_p99_s=11.0), FIXED_NOW, headroom=0.1, window_open=True)
    det.evaluate(raw(ttft_p99_s=0.5), FIXED_NOW, headroom=0.5, window_open=True)
    late = det.evaluate(raw(ttft_p99_s=11.0), FIXED_NOW, headroom=0.1, window_open=True)
    assert late.triggered is False


def test_queue_plus_kv_condition__triggers() -> None:
    det = detector()
    det.evaluate(raw(queue_depth=300.0, kv_free_ratio=0.05), FIXED_NOW, headroom=0.1, window_open=False)
    decision = det.evaluate(
        raw(queue_depth=300.0, kv_free_ratio=0.05),
        FIXED_NOW + timedelta(seconds=30),
        headroom=0.1,
        window_open=False,
    )
    assert decision.triggered is True
    assert decision.reason == "queue_redline"


def test_cooldown__suppresses_repeat_trigger() -> None:
    det = detector(cooldown_s=300)
    det.evaluate(raw(ttft_p99_s=11.0), FIXED_NOW, headroom=0.1, window_open=True)
    first = det.evaluate(
        raw(ttft_p99_s=11.0), FIXED_NOW + timedelta(seconds=30), headroom=0.1, window_open=True
    )
    assert first.triggered is True
    det.evaluate(
        raw(ttft_p99_s=11.0), FIXED_NOW + timedelta(seconds=60), headroom=0.1, window_open=True
    )
    repeat = det.evaluate(
        raw(ttft_p99_s=11.0), FIXED_NOW + timedelta(seconds=90), headroom=0.1, window_open=True
    )
    assert repeat.triggered is False
    assert repeat.cooldown is True


def test_need_slots__bounded_by_preempt_batch_max() -> None:
    det = detector()
    det.evaluate(raw(ttft_p99_s=11.0), FIXED_NOW, headroom=0.0, window_open=True)
    decision = det.evaluate(
        raw(ttft_p99_s=11.0), FIXED_NOW + timedelta(seconds=30), headroom=0.0, window_open=True
    )
    assert 1 <= decision.need_slots <= TidalSettings().preempt_batch_max


def test_suppress_alert__coupled_to_window() -> None:
    det = detector()
    det.evaluate(raw(ttft_p99_s=11.0), FIXED_NOW, headroom=0.1, window_open=False)
    decision = det.evaluate(
        raw(ttft_p99_s=11.0), FIXED_NOW + timedelta(seconds=30), headroom=0.1, window_open=False
    )
    assert decision.suppress_alert is False


def test_stale_signal__does_not_trigger() -> None:
    bundle = SignalBundle(
        values={**raw().values, "ttft_p99_s": 3.0},
        stale_signals=("ttft_p99_s",),
        missing_signals=(),
        ts=FIXED_NOW,
    )
    det = detector()
    det.evaluate(bundle, FIXED_NOW, headroom=0.1, window_open=True)
    decision = det.evaluate(bundle, FIXED_NOW, headroom=0.1, window_open=True)
    assert decision.triggered is False


def test_mining__saturated_cpu_zero_llm__flagged() -> None:
    det = detector()
    decision = det.evaluate(
        raw(),
        FIXED_NOW,
        headroom=0.5,
        window_open=False,
        mining_values={"agent_cpu_usage_ratio": 0.97, "llm_requests_per_s": 0.0},
    )
    assert decision.mining is True


def test_detect_mining__pure() -> None:
    assert detect_mining(0.95, 0.0) is True
    assert detect_mining(0.95, 0.1) is False


def test_hold__active_then_expires_and_clear() -> None:
    det = detector(hold_s=600)
    assert det.hold_active(FIXED_NOW) is False
    det.evaluate(raw(ttft_p99_s=11.0), FIXED_NOW, headroom=0.1, window_open=True)
    det.evaluate(
        raw(ttft_p99_s=11.0), FIXED_NOW + timedelta(seconds=30), headroom=0.1, window_open=True
    )
    assert det.hold_active(FIXED_NOW + timedelta(seconds=60)) is True
    assert det.hold_active(FIXED_NOW + timedelta(seconds=700)) is False
    det.clear_hold()
    assert det.hold_active(FIXED_NOW + timedelta(seconds=60)) is False


def test_decision_is_frozen() -> None:
    import pytest

    decision = EmergencyDecision(triggered=False, reason="", need_slots=0, nonce="n")
    with pytest.raises(AttributeError):
        decision.triggered = True  # type: ignore[misc]