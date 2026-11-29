"""Owner-fair distribution execution (Spec 12 §3, E7a).

Distributions are grouped into per-owner buckets and drained by smooth
weighted round-robin.  Each owner has its own rolling-window rate limit, so a
bulk owner cannot starve others, and one owner's failure never blocks the
rest of the batch.  The queue is pure; the runner only sequences async calls.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

DEFAULT_PER_OWNER_RATE = 60
DEFAULT_WINDOW_S = 60.0
DEFAULT_MAX_BATCH = 200


@dataclass(frozen=True)
class FairnessConfig:
    per_owner_rate: int = DEFAULT_PER_OWNER_RATE
    window_s: float = DEFAULT_WINDOW_S
    max_batch: int = DEFAULT_MAX_BATCH
    per_owner_limits: Mapping[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.per_owner_rate < 1:
            raise ValueError("per_owner_rate must be >= 1")
        if self.window_s <= 0:
            raise ValueError("window_s must be > 0")
        if self.max_batch < 1:
            raise ValueError("max_batch must be >= 1")
        for owner, limit in self.per_owner_limits.items():
            if not owner:
                raise ValueError("per_owner_limits keys must not be blank")
            if limit < 1:
                raise ValueError("per_owner_limits values must be >= 1")

    def limit_for(self, owner_uid: str) -> int:
        return int(self.per_owner_limits.get(owner_uid, self.per_owner_rate))


class OwnerFairQueue:
    """Smooth weighted round-robin over owner buckets with rate windows."""

    def __init__(
        self,
        config: FairnessConfig | None = None,
        *,
        weights: Mapping[str, float] | None = None,
    ) -> None:
        self._config = config or FairnessConfig()
        self._weights = dict(weights or {})
        for owner, weight in self._weights.items():
            if weight <= 0.0:
                raise ValueError(f"owner weight must be > 0 for {owner!r}")
        self._buckets: dict[str, deque[str]] = {}
        self._current: dict[str, float] = {}
        self._history: dict[str, deque[datetime]] = {}

    def add(self, owner_uid: str, key: str) -> None:
        if not owner_uid or not key:
            raise ValueError("owner_uid and key must not be blank")
        self._buckets.setdefault(owner_uid, deque()).append(key)
        self._current.setdefault(owner_uid, 0.0)
        self._history.setdefault(owner_uid, deque())

    def _weight(self, owner_uid: str) -> float:
        return float(self._weights.get(owner_uid, 1.0))

    def _prune(self, owner_uid: str, now: datetime) -> None:
        cutoff = now - timedelta(seconds=self._config.window_s)
        history = self._history[owner_uid]
        while history and history[0] <= cutoff:
            history.popleft()

    def _eligible(self, now: datetime) -> list[str]:
        eligible: list[str] = []
        for owner_uid, bucket in self._buckets.items():
            if not bucket:
                continue
            self._prune(owner_uid, now)
            if len(self._history[owner_uid]) >= self._config.limit_for(owner_uid):
                continue
            eligible.append(owner_uid)
        return eligible

    def next_ready(self, now: datetime) -> tuple[str, str] | None:
        eligible = self._eligible(now)
        if not eligible:
            return None
        total_weight = sum(self._weight(owner) for owner in eligible)
        for owner in eligible:
            self._current[owner] += self._weight(owner)
        chosen = max(eligible, key=lambda owner: self._current[owner])
        self._current[chosen] -= total_weight
        key = self._buckets[chosen].popleft()
        self._history[chosen].append(now)
        return chosen, key

    def pending_items(self) -> list[tuple[str, str]]:
        items: list[tuple[str, str]] = []
        for owner_uid, bucket in self._buckets.items():
            items.extend((owner_uid, key) for key in bucket)
        return items

    def pending_count(self) -> int:
        return sum(len(bucket) for bucket in self._buckets.values())


@dataclass(frozen=True)
class FairRunReport:
    executed: tuple[str, ...] = ()
    deferred: tuple[str, ...] = ()
    errors: tuple[tuple[str, str], ...] = ()

    @property
    def failed(self) -> tuple[str, ...]:
        return tuple(record_id for record_id, _error in self.errors)


class DistributionExecutorPort(Protocol):
    async def execute(self, record_id: str) -> Any: ...


class FairDistributionRunner:
    """Execute owner-bucketed records; failures and rate limits stay isolated."""

    def __init__(
        self,
        executor: DistributionExecutorPort,
        *,
        config: FairnessConfig | None = None,
        weights: Mapping[str, float] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._executor = executor
        self._config = config or FairnessConfig()
        self._weights = weights
        self._clock = clock or (lambda: datetime.now(UTC))

    async def run(
        self,
        items: Iterable[tuple[str, str]],
        *,
        now: datetime | None = None,
    ) -> FairRunReport:
        queue = OwnerFairQueue(self._config, weights=self._weights)
        for owner_uid, record_id in items:
            queue.add(owner_uid, record_id)
        when = now or self._clock()
        executed: list[str] = []
        errors: list[tuple[str, str]] = []
        processed = 0
        while processed < self._config.max_batch:
            item = queue.next_ready(when)
            if item is None:
                break
            _owner, record_id = item
            processed += 1
            try:
                await self._executor.execute(record_id)
            except Exception as exc:  # noqa: BLE001 - isolate one owner's failure
                errors.append((record_id, type(exc).__name__))
                continue
            executed.append(record_id)
        deferred = tuple(key for _owner, key in queue.pending_items())
        return FairRunReport(
            executed=tuple(executed), deferred=deferred, errors=tuple(errors)
        )

    async def run_tasks(
        self,
        items: Sequence[tuple[str, str]],
        *,
        now: datetime | None = None,
    ) -> FairRunReport:
        return await self.run(items, now=now)