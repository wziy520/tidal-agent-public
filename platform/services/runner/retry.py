"""Exponential backoff for retryable failures (spec 02 section 2.7)."""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Protocol

from tidal.errors import ValidationError


class RngLike(Protocol):
    def uniform(self, a: float, b: float) -> float: ...


@dataclass(frozen=True)
class RetryPolicy:
    base_s: int = 30
    cap_s: int = 600
    max_attempts: int = 3
    jitter_ratio: float = 0.2

    def __post_init__(self) -> None:
        if self.base_s <= 0:
            raise ValidationError("retry_base_s must be > 0")
        if self.cap_s < self.base_s:
            raise ValidationError("retry_cap_s must be >= retry_base_s")
        if self.max_attempts <= 0:
            raise ValidationError("max_attempts must be > 0")
        if not 0.0 <= self.jitter_ratio < 1.0:
            raise ValidationError("jitter_ratio must be in [0, 1)")

    def delay_for(self, failed_attempt: int, rng: RngLike) -> int:
        """Delay after the ``failed_attempt``-th run (1-based).

        Attempt 1 -> ~30s, attempt 2 -> ~60s, attempt 3 -> ~120s (capped).
        """

        if failed_attempt < 1:
            raise ValidationError("failed_attempt must be >= 1")
        exponent = min(failed_attempt - 1, 16)
        raw = min(self.base_s * (2**exponent), self.cap_s)
        jitter = raw * self.jitter_ratio
        return max(0, int(raw + rng.uniform(-jitter, jitter)))

    def can_retry(self, attempts: int) -> bool:
        return attempts < self.max_attempts


class FixedRng:
    """Deterministic RNG used by tests (returns the interval midpoint)."""

    def __init__(self, value: float = 0.5) -> None:
        self._value = value

    def uniform(self, a: float, b: float) -> float:
        return a + (b - a) * self._value


def default_rng() -> random.Random:
    return random.Random()