"""Production 10k load-test planning and safety guards.

The real Kubernetes driver can create 10k Jobs, but doing so by accident on a
laptop is catastrophic (the project previously overloaded a 16 GB host with a
load average of 634).  This module centralises:

* the local-vs-production guard (10k requires ``--production`` +
  ``--confirm-production`` and never runs without a cluster preflight),
* wave planning and submit-rate limiting,
* deterministic preflight/report metadata.

Everything here is pure so the production script and unit tests can share it
without touching a cluster.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

LOCAL_JOBS_THRESHOLD = 5000
DEFAULT_MIN_NODES = 50
DEFAULT_SUBMIT_RATE = 100.0
DEFAULT_WAVE_SIZE = 1000


@dataclass(frozen=True)
class Wave:
    index: int
    first: int
    count: int
    start_offset_s: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "first": self.first,
            "count": self.count,
            "start_offset_s": round(self.start_offset_s, 3),
        }


@dataclass(frozen=True)
class WavePlan:
    total: int
    wave_size: int
    submit_rate_per_s: float
    concurrency: int
    wave_pause_s: float
    waves: tuple[Wave, ...]
    estimated_submit_s: float

    @property
    def wave_count(self) -> int:
        return len(self.waves)

    def as_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "wave_size": self.wave_size,
            "submit_rate_per_s": self.submit_rate_per_s,
            "concurrency": self.concurrency,
            "wave_pause_s": self.wave_pause_s,
            "wave_count": len(self.waves),
            "estimated_submit_s": round(self.estimated_submit_s, 3),
            "waves": [wave.as_dict() for wave in self.waves],
        }


def plan_waves(
    total: int,
    wave_size: int = DEFAULT_WAVE_SIZE,
    *,
    submit_rate_per_s: float = 0.0,
    concurrency: int = 50,
    wave_pause_s: float = 0.0,
) -> WavePlan:
    """Split ``total`` Jobs into deterministic submission waves.

    ``submit_rate_per_s=0`` means "as fast as concurrency allows", so all
    waves start at offset 0.  With a rate, each wave starts after the previous
    wave's jobs have been paced plus the configured pause.
    """

    if total <= 0:
        raise ValueError("total must be positive")
    if wave_size <= 0:
        raise ValueError("wave_size must be positive")
    if submit_rate_per_s < 0:
        raise ValueError("submit_rate_per_s must be non-negative")
    if concurrency <= 0:
        raise ValueError("concurrency must be positive")
    if wave_pause_s < 0:
        raise ValueError("wave_pause_s must be non-negative")
    effective_size = min(wave_size, total)
    waves: list[Wave] = []
    offset = 0.0
    first = 0
    index = 0
    while first < total:
        count = min(effective_size, total - first)
        waves.append(Wave(index=index, first=first, count=count, start_offset_s=offset))
        first += count
        index += 1
        if submit_rate_per_s > 0:
            offset += count / submit_rate_per_s
        offset += wave_pause_s
    estimated = total / submit_rate_per_s if submit_rate_per_s > 0 else 0.0
    estimated += max(0, len(waves) - 1) * wave_pause_s
    return WavePlan(
        total=total,
        wave_size=effective_size,
        submit_rate_per_s=submit_rate_per_s,
        concurrency=concurrency,
        wave_pause_s=wave_pause_s,
        waves=tuple(waves),
        estimated_submit_s=estimated,
    )


@dataclass(frozen=True)
class ScaleGuard:
    jobs: int
    production: bool
    confirm_production: bool
    node_count: int | None
    min_nodes: int
    force: bool
    context: str
    allow_prod: bool


def scale_guard_errors(guard: ScaleGuard) -> tuple[str, ...]:
    """Return every reason the requested run must not start (empty = OK)."""

    errors: list[str] = []
    if guard.jobs <= 0:
        errors.append("job count must be positive")
    if guard.min_nodes <= 0:
        errors.append("min-nodes must be positive")
    if guard.jobs >= LOCAL_JOBS_THRESHOLD and not guard.production:
        errors.append(
            f"refusing {guard.jobs} Jobs outside --production: 10k-scale runs are "
            "only allowed on a dedicated multi-node cluster, never on a laptop"
        )
    if guard.production:
        if guard.jobs >= LOCAL_JOBS_THRESHOLD and not guard.confirm_production:
            errors.append(
                f"{guard.jobs} Jobs requires --confirm-production on a real cluster"
            )
        if (
            guard.node_count is not None
            and guard.node_count < guard.min_nodes
            and not guard.force
        ):
            errors.append(
                f"cluster has {guard.node_count} schedulable nodes; production "
                f"10k needs >= {guard.min_nodes} (use --force only for a scoped rehearse)"
            )
        if "prod" in guard.context.lower() and not guard.allow_prod:
            errors.append(
                f"context {guard.context!r} looks like production; pass --allow-prod"
            )
    return tuple(errors)


@dataclass(frozen=True)
class BucketState:
    tokens: float
    updated_at: float


def refill_tokens(
    state: BucketState,
    *,
    now: float,
    rate_per_s: float,
    burst: float,
) -> BucketState:
    """Pure token-bucket refill (used by the async limiter and tests)."""

    if rate_per_s <= 0:
        raise ValueError("rate_per_s must be positive")
    if burst <= 0:
        raise ValueError("burst must be positive")
    elapsed = max(0.0, now - state.updated_at)
    tokens = min(burst, state.tokens + elapsed * rate_per_s)
    return BucketState(tokens=tokens, updated_at=max(state.updated_at, now))


class AsyncRateLimiter:
    """Token-bucket limiter shared by the concurrent Job submitters."""

    def __init__(
        self,
        rate_per_s: float,
        *,
        burst: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if rate_per_s <= 0:
            raise ValueError("rate_per_s must be positive")
        self._rate = rate_per_s
        self._burst = max(1.0, burst if burst is not None else rate_per_s)
        self._clock = clock
        self._state = BucketState(tokens=self._burst, updated_at=clock())
        self._lock = asyncio.Lock()

    async def acquire(self, cost: float = 1.0) -> float:
        """Wait for ``cost`` tokens; return total seconds actually slept."""

        if cost <= 0:
            return 0.0
        slept = 0.0
        while True:
            async with self._lock:
                now = self._clock()
                self._state = refill_tokens(
                    self._state, now=now, rate_per_s=self._rate, burst=self._burst
                )
                if self._state.tokens >= cost:
                    self._state = BucketState(
                        tokens=self._state.tokens - cost, updated_at=now
                    )
                    return slept
                missing = cost - self._state.tokens
                wait_s = missing / self._rate
            await asyncio.sleep(wait_s)
            slept += wait_s


def production_metadata(
    *,
    guard: ScaleGuard,
    plan: WavePlan,
    namespace: str,
    kueue_queue: str,
    request_cpu: str,
    request_memory: str,
    image: str,
) -> dict[str, Any]:
    """Stable JSON block embedded in the real-run report."""

    return {
        "scale": "10k-production" if plan.total >= LOCAL_JOBS_THRESHOLD else "rehearsal",
        "jobs": plan.total,
        "namespace": namespace,
        "kueue_queue": kueue_queue,
        "kube_context": guard.context,
        "min_nodes": guard.min_nodes,
        "node_count_at_guard": guard.node_count,
        "confirmed": guard.confirm_production,
        "force": guard.force,
        "image": image,
        "request_cpu": request_cpu,
        "request_memory": request_memory,
        "waves": plan.as_dict(),
    }