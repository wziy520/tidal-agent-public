"""E7a: owner-bucketed weighted round-robin with per-owner rate limits."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from services.distributor.fairness import (
    FairDistributionRunner,
    FairnessConfig,
    OwnerFairQueue,
)

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


def test_owner_queue__round_robin_prevents_batch_starvation() -> None:
    config = FairnessConfig(per_owner_rate=100, window_s=60)
    queue = OwnerFairQueue(config)
    for index in range(5):
        queue.add("batch-owner", f"b{index}")
    queue.add("small-owner", "s0")
    order = []
    while (item := queue.next_ready(NOW)) is not None:
        order.append(item)
    owners = [owner for owner, _ in order]
    # The small owner is served before the batch owner's queue is drained.
    assert owners.index("small-owner") < 4
    assert len(order) == 6


def test_owner_queue__weighted_round_robin_ratio() -> None:
    config = FairnessConfig(per_owner_rate=100, window_s=60)
    queue = OwnerFairQueue(config, weights={"heavy": 3.0, "light": 1.0})
    for index in range(4):
        queue.add("heavy", f"h{index}")
        queue.add("light", f"l{index}")
    order = [queue.next_ready(NOW) for _ in range(4)]
    owners = [owner for owner, _ in order if owner is not None]
    assert owners.count("heavy") == 3
    assert owners.count("light") == 1


def test_owner_queue__per_owner_rate_limit_skips_without_blocking_others() -> None:
    config = FairnessConfig(per_owner_rate=2, window_s=60)
    queue = OwnerFairQueue(config)
    for index in range(4):
        queue.add("fast", f"f{index}")
    queue.add("other", "o0")
    picked = []
    while (item := queue.next_ready(NOW)) is not None:
        picked.append(item)
    assert picked.count(("other", "o0")) == 1
    assert sum(1 for owner, _ in picked if owner == "fast") == 2
    assert [key for owner, key in queue.pending_items()] == ["f2", "f3"] or sorted(
        key for _owner, key in queue.pending_items()
    ) == ["f2", "f3"]


def test_owner_queue__per_owner_override_rate() -> None:
    config = FairnessConfig(
        per_owner_rate=10, window_s=60, per_owner_limits={"tight": 1}
    )
    queue = OwnerFairQueue(config)
    queue.add("tight", "t0")
    queue.add("tight", "t1")
    queue.add("loose", "l0")
    queue.add("loose", "l1")
    picked = []
    while (item := queue.next_ready(NOW)) is not None:
        picked.append(item)
    assert sum(1 for owner, _ in picked if owner == "tight") == 1
    assert sum(1 for owner, _ in picked if owner == "loose") == 2


def test_owner_queue__rate_window_slides() -> None:
    config = FairnessConfig(per_owner_rate=1, window_s=60)
    queue = OwnerFairQueue(config)
    queue.add("owner", "r0")
    queue.add("owner", "r1")
    assert queue.next_ready(NOW) == ("owner", "r0")
    assert queue.next_ready(NOW) is None
    later = NOW + timedelta(seconds=61)
    assert queue.next_ready(later) == ("owner", "r1")


def test_owner_queue__deterministic_tie_break() -> None:
    config = FairnessConfig(per_owner_rate=100)
    first = OwnerFairQueue(config)
    second = OwnerFairQueue(config)
    for owner in ("b", "a"):
        first.add(owner, f"{owner}0")
        second.add(owner, f"{owner}0")
    assert first.next_ready(NOW) == second.next_ready(NOW)


def test_owner_queue__empty_returns_none() -> None:
    assert OwnerFairQueue(FairnessConfig()).next_ready(NOW) is None


def test_owner_queue__config_validation() -> None:
    with pytest.raises(ValueError):
        FairnessConfig(per_owner_rate=0)
    with pytest.raises(ValueError):
        FairnessConfig(window_s=0)
    with pytest.raises(ValueError):
        FairnessConfig(max_batch=0)


class _Executor:
    def __init__(self, failures: set[str] | None = None) -> None:
        self.calls: list[str] = []
        self.failures = failures or set()

    async def execute(self, record_id: str):
        self.calls.append(record_id)
        if record_id in self.failures:
            raise RuntimeError("boom")
        return record_id


async def test_runner__single_owner_failure_does_not_block_others() -> None:
    executor = _Executor(failures={"b0"})
    runner = FairDistributionRunner(
        executor, config=FairnessConfig(per_owner_rate=100)
    )
    report = await runner.run(
        [("owner-a", "a0"), ("owner-b", "b0"), ("owner-a", "a1")],
        now=NOW,
    )
    assert "a0" in report.executed
    assert "a1" in report.executed
    assert [item[0] for item in report.errors] == ["b0"]
    assert executor.calls.count("b0") == 1


async def test_runner__rate_limited_items_are_deferred() -> None:
    executor = _Executor()
    runner = FairDistributionRunner(
        executor, config=FairnessConfig(per_owner_rate=1, window_s=60)
    )
    report = await runner.run(
        [("owner-a", "a0"), ("owner-a", "a1"), ("owner-b", "b0")], now=NOW
    )
    assert report.executed == ("a0", "b0")
    assert report.deferred == ("a1",)


async def test_runner__reports_order_by_owner_bucket() -> None:
    executor = _Executor()
    runner = FairDistributionRunner(
        executor, config=FairnessConfig(per_owner_rate=100)
    )
    report = await runner.run(
        [("batch", "b0"), ("batch", "b1"), ("small", "s0")], now=NOW
    )
    assert report.executed.index("s0") < report.executed.index("b1")