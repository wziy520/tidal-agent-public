"""T08-11: exponential backoff with deterministic jitter."""

from __future__ import annotations

import random

import pytest

from services.runner.retry import FixedRng, RetryPolicy
from tidal.errors import ValidationError


def test_backoff_sequence_30_60_120() -> None:
    policy = RetryPolicy()
    assert [policy.delay_for(n, FixedRng()) for n in (1, 2, 3)] == [30, 60, 120]


def test_backoff_is_capped() -> None:
    policy = RetryPolicy()
    assert policy.delay_for(10, FixedRng()) == 600


def test_jitter_stays_within_ratio() -> None:
    policy = RetryPolicy()
    rng = random.Random(7)
    for attempt in (1, 2, 3):
        raw = min(policy.base_s * 2 ** (attempt - 1), policy.cap_s)
        value = policy.delay_for(attempt, rng)
        assert raw * 0.8 <= value <= raw * 1.2


def test_attempt_budget() -> None:
    policy = RetryPolicy(max_attempts=3)
    assert policy.can_retry(1)
    assert policy.can_retry(2)
    assert not policy.can_retry(3)
    assert not policy.can_retry(4)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"base_s": 0}, "base_s"),
        ({"cap_s": 1}, "cap_s"),
        ({"max_attempts": 0}, "max_attempts"),
        ({"jitter_ratio": 1.5}, "jitter_ratio"),
    ],
)
def test_invalid_policy_rejected(kwargs: dict, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        RetryPolicy(**kwargs)


def test_invalid_attempt_rejected() -> None:
    with pytest.raises(ValidationError):
        RetryPolicy().delay_for(0, FixedRng())