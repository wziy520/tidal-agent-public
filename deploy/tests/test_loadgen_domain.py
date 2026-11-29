"""T-LOAD-01: pure loadgen domain logic (arrivals, sampling, reconciliation)."""

from __future__ import annotations

import asyncio
import statistics
from dataclasses import replace

import pytest
from loadgen.collector import reconcile
from loadgen.fake_launcher import FakeJobLauncher, VirtualClock
from loadgen.generator import (
    build_arrival_plan,
    load_profile,
    tenant_weights,
    zipf_weights,
)
from loadgen.model import LoadProfile, LoadTask, RunResult


def _task(duration_s: float = 300.0) -> LoadTask:
    return LoadTask(
        id="a" * 32,
        index=0,
        tenant_id="tenant-0001",
        task_type="code_dev",
        est_cpu=2.0,
        est_mem_gb=4.0,
        duration_s=duration_s,
        arrival_s=0.0,
        deadline_s=None,
        priority=50,
        preloaded=False,
    )


@pytest.fixture(scope="module")
def plan():
    return build_arrival_plan(LoadProfile(tasks=10_000))


def test_profile_validation() -> None:
    with pytest.raises(ValueError):
        LoadProfile(tasks=0)
    with pytest.raises(ValueError):
        LoadProfile(rate_per_s=0)
    with pytest.raises(ValueError):
        LoadProfile(tenants=0)
    with pytest.raises(ValueError):
        LoadProfile(burst_rate_per_s=1.0, rate_per_s=2.0)
    with pytest.raises(ValueError):
        LoadProfile(deadline_ratio=1.5)


def test_arrival_plan_deterministic(plan) -> None:
    again = build_arrival_plan(LoadProfile(tasks=10_000))
    assert plan.digest == again.digest
    assert [task.id for task in plan.tasks] == [task.id for task in again.tasks]
    assert len(plan.digest) == 64
    int(plan.digest, 16)


def test_arrival_plan_shape(plan) -> None:
    assert len(plan.tasks) == 10_000
    offsets = [task.arrival_s for task in plan.tasks]
    assert offsets == sorted(offsets)
    assert len({task.id for task in plan.tasks}) == 10_000
    for task in plan.tasks:
        assert len(task.id) == 32
        assert task.tenant_id.startswith("tenant-")
        assert task.task_type in {"code_dev", "code_eval", "review", "doc", "data"}
        assert task.est_cpu in {1.0, 2.0, 4.0}
        assert task.duration_s > 0
        assert task.priority in range(101)


def test_injection_rates(plan) -> None:
    profile = plan.profile
    steady = [
        task
        for task in plan.tasks
        if profile.ramp_s <= task.arrival_s < profile.ramp_s + profile.steady_s
    ]
    measured = len(steady) / profile.steady_s
    assert 1.5 <= measured <= 1.9, measured
    assert plan.measured_burst_peak_per_s >= 4.5, plan.measured_burst_peak_per_s
    assert profile.burst_rate_per_s == pytest.approx(5.1)


def test_tenant_distribution(plan) -> None:
    weights = zipf_weights(200, 1.1)
    assert weights == tuple(sorted(weights, reverse=True))
    assert sum(weights) == pytest.approx(1.0)
    top = sum(weights[:10])
    assert 0.45 <= top <= 0.75, top
    counts: dict[str, int] = {}
    for task in plan.tasks:
        counts[task.tenant_id] = counts.get(task.tenant_id, 0) + 1
    ordered = sorted(counts.values(), reverse=True)
    head_share = sum(ordered[:10]) / sum(ordered)
    assert 0.40 <= head_share <= 0.80, head_share
    assert tenant_weights(5)[0][1] > tenant_weights(5)[-1][1]


def test_task_mix(plan) -> None:
    total = len(plan.tasks)
    types = [task.task_type for task in plan.tasks]
    assert types.count("code_dev") / total == pytest.approx(0.30, abs=0.03)
    assert types.count("code_eval") / total == pytest.approx(0.30, abs=0.03)
    assert types.count("data") / total == pytest.approx(0.10, abs=0.03)
    resources = [(task.est_cpu, task.est_mem_gb) for task in plan.tasks]
    assert resources.count((2.0, 4.0)) / total == pytest.approx(0.80, abs=0.03)
    deadlines = sum(1 for task in plan.tasks if task.deadline_s is not None)
    assert deadlines / total == pytest.approx(0.20, abs=0.03)
    durations = [task.duration_s for task in plan.tasks]
    median = statistics.median(durations)
    assert 350 <= median <= 900, median


def test_loaded_profile_from_mapping() -> None:
    profile = load_profile(
        {
            "tasks": 120,
            "rate_per_s": 5.0,
            "initial_backlog": 40,
            "task_type_weights": {"code_dev": 0.5, "data": 0.5},
            "resource_mix": [[2, 4, 0.9], [4, 8, 0.1]],
        }
    )
    assert profile.tasks == 120
    assert profile.initial_backlog == 40
    assert profile.task_type_weights[0] == ("code_dev", 0.5)
    assert profile.resource_mix[0] == (2.0, 4.0, 0.9)
    with pytest.raises(ValueError):
        load_profile({"unknown": 1})


def test_initial_backlog_preloaded() -> None:
    profile = LoadProfile(tasks=500, initial_backlog=400)
    plan = build_arrival_plan(profile)
    preloaded = [task for task in plan.tasks if task.preloaded]
    assert len(preloaded) == 400
    assert all(task.arrival_s == 0.0 for task in preloaded)
    assert len([task for task in plan.tasks if not task.preloaded]) == 100


def test_reconciliation_balanced() -> None:
    results = [
        RunResult(task_id=f"t{i}", state=state)
        for i, state in enumerate(
            ["SUCCEEDED", "FAILED", "QUEUED", "RUNNING", "SUCCEEDED"]
        )
    ]
    report = reconcile([f"t{i}" for i in range(5)], results)
    assert report.balanced
    assert report.missing == ()
    assert report.duplicates == ()
    assert dict(report.counts)["SUCCEEDED"] == 2
    assert report.total_results == 5


def test_reconciliation_detects_loss_and_duplicates() -> None:
    results = [
        RunResult(task_id="a", state="SUCCEEDED"),
        RunResult(task_id="a", state="SUCCEEDED"),
        RunResult(task_id="b", state="FAILED"),
    ]
    report = reconcile(["a", "b", "c"], results)
    assert not report.balanced
    assert report.missing == ("c",)
    assert report.duplicates == ("a",)
    assert report.submitted == 3


def test_fake_launcher_protocol_and_lifecycle() -> None:
    from tidal.ports import JobLauncher

    clock = VirtualClock()
    launcher = FakeJobLauncher(clock)
    assert isinstance(launcher, JobLauncher)

    async def scenario() -> tuple[object, object, object]:
        task = _task(duration_s=300.0)
        name = await launcher.launch(task, None)
        assert name == f"tidal-{task.id[:8]}"
        clock.advance(45.0)
        assert launcher.tick() == ()
        await launcher.signal_drain(name)
        clock.advance(30.0)
        drained = launcher.tick()
        assert len(drained) == 1
        assert drained[0].exit_code == 75
        assert drained[0].checkpoint_step >= 1

        resumed = await launcher.launch(task, None)
        assert resumed == name
        clock.advance(300.0)
        completed = launcher.tick()
        assert len(completed) == 1
        assert completed[0].exit_code == 0
        assert completed[0].checkpoint_step >= drained[0].checkpoint_step
        return drained[0], completed[0], launcher

    drained, completed, _ = asyncio.run(scenario())
    assert drained.checkpoint_step <= completed.checkpoint_step


def test_fake_launcher_cancel_and_outcomes() -> None:
    clock = VirtualClock()
    launcher = FakeJobLauncher(clock, outcome_fn=lambda task_id, attempt: 1)

    async def scenario() -> None:
        task = _task(duration_s=60.0)
        name = await launcher.launch(task, None)
        await launcher.cancel(name)
        clock.advance(120.0)
        assert launcher.tick() == ()
        assert launcher.active_count() == 0

        other = replace(_task(duration_s=10.0), id="b" * 32)
        await launcher.launch(other, None)
        clock.advance(10.0)
        runs = launcher.tick()
        assert runs[0].exit_code == 1

    asyncio.run(scenario())