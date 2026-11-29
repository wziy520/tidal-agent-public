"""Deterministic failure/preemption injection (T-LOAD-02/03).

Outcomes are hashed from ``(seed, task_id, attempt)`` instead of drawn from a
shared RNG stream, so results are independent of scheduling order and replays
with the same seed are byte-identical.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass

EXIT_FATAL = 1
EXIT_RETRYABLE = 2
EXIT_SUCCESS = 0


def _unit(*parts: object) -> float:
    digest = hashlib.sha256(":".join(str(part) for part in parts).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / float(2**64)


@dataclass(frozen=True)
class FaultPlan:
    retryable_fail_rate: float = 0.05
    fatal_fail_rate: float = 0.02
    seed: int = 0

    def __post_init__(self) -> None:
        for name in ("retryable_fail_rate", "fatal_fail_rate"):
            value = getattr(self, name)
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"{name} must be in [0, 1]")
        if self.retryable_fail_rate + self.fatal_fail_rate > 1.0:
            raise ValueError("failure rates must sum to <= 1")
        if self.seed < 0:
            raise ValueError("seed must be >= 0")


class FaultInjector:
    def __init__(self, plan: FaultPlan) -> None:
        self._plan = plan

    @property
    def plan(self) -> FaultPlan:
        return self._plan

    def outcome_for(self, task_id: str, attempt: int) -> int:
        """Return 0 (success), 1 (fatal) or 2 (retryable) deterministically."""

        if attempt < 1:
            raise ValueError("attempt must be >= 1")
        roll = _unit(self._plan.seed, task_id, attempt)
        if roll < self._plan.fatal_fail_rate:
            return EXIT_FATAL
        if roll < self._plan.fatal_fail_rate + self._plan.retryable_fail_rate:
            return EXIT_RETRYABLE
        return EXIT_SUCCESS

    def select_preemptions(
        self, job_ids: Iterable[str], fraction: float, *, salt: float = 0.0
    ) -> tuple[str, ...]:
        if not 0.0 <= fraction <= 1.0:
            raise ValueError("fraction must be in [0, 1]")
        selected = [
            job_id
            for job_id in sorted(job_ids)
            if _unit(self._plan.seed, salt, "preempt", job_id) < fraction
        ]
        return tuple(selected)