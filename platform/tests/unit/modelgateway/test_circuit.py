"""MGW-T08: per-endpoint circuit breaker state machine (RED first)."""

from __future__ import annotations

import pytest

from services.modelgateway.circuit import BreakerRegistry, BreakerState, CircuitBreaker


class FakeTime:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _breaker(clock: FakeTime, **overrides) -> CircuitBreaker:
    data = {
        "failure_threshold": 5,
        "failure_rate": 0.5,
        "min_samples": 10,
        "window_size": 20,
        "open_s": 30.0,
        "max_open_s": 300.0,
        "clock": clock,
    }
    data.update(overrides)
    return CircuitBreaker("ep", **data)


def test_opens_after_consecutive_failures():
    clock = FakeTime()
    breaker = _breaker(clock)
    for _ in range(4):
        breaker.record_failure(status=500)
    assert breaker.allow() is True
    assert breaker.state is BreakerState.CLOSED
    breaker.record_failure(status=500)
    assert breaker.state is BreakerState.OPEN
    assert breaker.allow() is False


def test_success_resets_consecutive_count():
    clock = FakeTime()
    breaker = _breaker(clock)
    for _ in range(4):
        breaker.record_failure(status=500)
    breaker.record_success()
    for _ in range(4):
        breaker.record_failure(status=500)
    assert breaker.state is BreakerState.CLOSED


def test_failure_rate_opens_interleaved_window():
    clock = FakeTime()
    breaker = _breaker(clock)
    for _ in range(5):
        breaker.record_failure(status=500)
        breaker.record_success()
    # 10 samples, 50% failures, min samples reached
    assert breaker.state is BreakerState.OPEN


def test_rate_below_min_samples_does_not_open():
    clock = FakeTime()
    breaker = _breaker(clock, failure_threshold=100)
    for _ in range(4):
        breaker.record_failure(status=500)
        breaker.record_success()
    assert breaker.state is BreakerState.CLOSED


def test_client_errors_do_not_count_but_429_does():
    clock = FakeTime()
    breaker = _breaker(clock)
    for _ in range(10):
        breaker.record_failure(status=400)
    assert breaker.state is BreakerState.CLOSED
    for _ in range(5):
        breaker.record_failure(status=429)
    assert breaker.state is BreakerState.OPEN


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504])
def test_retryable_statuses_are_counted(status):
    clock = FakeTime()
    breaker = _breaker(clock)
    for _ in range(5):
        breaker.record_failure(status=status)
    assert breaker.state is BreakerState.OPEN


def test_half_open_allows_single_probe_then_closes_on_success():
    clock = FakeTime()
    breaker = _breaker(clock)
    for _ in range(5):
        breaker.record_failure(status=500)
    assert breaker.allow() is False
    clock.now += 30.0
    assert breaker.state is BreakerState.HALF_OPEN
    assert breaker.allow() is True
    assert breaker.allow() is False  # only one probe in flight
    breaker.record_success()
    assert breaker.state is BreakerState.CLOSED
    assert breaker.allow() is True


def test_half_open_failure_reopens_and_doubles_cooldown():
    clock = FakeTime()
    breaker = _breaker(clock)
    for _ in range(5):
        breaker.record_failure(status=500)
    assert breaker.cooldown_s == 30.0
    clock.now += 30.0
    assert breaker.allow() is True
    breaker.record_failure(status=500)
    assert breaker.state is BreakerState.OPEN
    assert breaker.cooldown_s == 60.0
    clock.now += 59.0
    assert breaker.allow() is False
    clock.now += 1.0
    assert breaker.allow() is True


def test_cooldown_is_capped():
    clock = FakeTime()
    breaker = _breaker(clock, max_open_s=100.0)
    for _ in range(5):
        breaker.record_failure(status=500)
    for expected in (60.0, 100.0, 100.0):
        clock.now += breaker.cooldown_s
        assert breaker.allow() is True
        breaker.record_failure(status=500)
        assert breaker.cooldown_s == expected


def test_registry_tracks_per_endpoint_state():
    clock = FakeTime()
    registry = BreakerRegistry(clock=clock)
    for _ in range(5):
        registry.record_failure("ep-a", status=500)
    assert registry.allow("ep-a") is False
    assert registry.allow("ep-b") is True
    registry.record_success("ep-a")
    assert registry.state("ep-a") is BreakerState.CLOSED