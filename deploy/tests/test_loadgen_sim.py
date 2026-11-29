"""T-LOAD-03: accelerated fake-first simulation and soak invariants."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from loadgen.collector import reconcile
from loadgen.generator import build_arrival_plan
from loadgen.model import LoadProfile
from loadgen.report import build_report, percentile, render_markdown, report_to_dict
from loadgen.sim import run_simulation

SMALL = LoadProfile(
    tasks=300,
    rate_per_s=20.0,
    burst_rate_per_s=25.0,
    ramp_s=2.0,
    steady_s=10.0,
    burst_s=2.0,
    max_running=80,
    batch_max=100,
    admission_interval_s=5.0,
    duration_median_s=20.0,
    duration_sigma=0.2,
    deadline_ratio=0.0,
    retryable_fail_rate=0.0,
    fatal_fail_rate=0.0,
    preempt_interval_s=30.0,
    preempt_fraction=0.1,
    seed=7,
)


def test_percentiles() -> None:
    values = tuple(float(i) for i in range(1, 101))
    assert percentile(values, 50) == 50
    assert percentile(values, 95) == 95
    assert percentile(values, 99) == 99
    assert percentile((3.0,), 99) == 3.0
    with pytest.raises(ValueError):
        percentile((), 95)
    with pytest.raises(ValueError):
        percentile((1.0, 2.0), 0)
    with pytest.raises(ValueError):
        percentile((1.0, 2.0), 101)


def test_small_simulation_invariants() -> None:
    result = asyncio.run(run_simulation(SMALL))
    assert result.submitted == 300
    assert result.reconcile.balanced
    assert result.reconcile.missing == ()
    assert result.reconcile.duplicates == ()
    assert result.duplicate_jobs == 0
    assert 0 < result.max_running <= SMALL.max_running
    assert result.max_running >= 60
    assert result.preemptions > 0
    assert result.resumes > 0
    assert result.recovery_rate >= 0.99
    assert percentile(result.scheduling_latencies, 95) <= 10.0
    assert percentile(result.scheduling_latencies, 99) <= 30.0


def test_simulation_is_deterministic() -> None:
    first = asyncio.run(run_simulation(SMALL))
    second = asyncio.run(run_simulation(SMALL))
    assert first.scheduling_latencies == second.scheduling_latencies
    assert first.results == second.results
    assert first.max_queue_depth == second.max_queue_depth


def test_retryable_failures_are_retried() -> None:
    profile = replace(
        SMALL,
        retryable_fail_rate=0.30,
        fatal_fail_rate=0.0,
        preempt_interval_s=0.0,
        preempt_fraction=0.0,
        max_attempts=3,
    )
    result = asyncio.run(run_simulation(profile))
    assert result.reconcile.balanced
    assert result.retries > 0
    states = {run.task_id: run.state for run in result.results}
    failed = sum(1 for state in states.values() if state == "FAILED")
    assert failed < 300 * 0.30


def test_preemption_recovery_is_counted() -> None:
    profile = replace(
        SMALL,
        retryable_fail_rate=0.0,
        fatal_fail_rate=0.0,
        preempt_interval_s=20.0,
        preempt_fraction=0.2,
    )
    result = asyncio.run(run_simulation(profile))
    assert result.preemptions >= 5
    assert result.recovery_rate == 1.0
    assert result.max_checkpoint_step >= 1
    for run in result.results:
        if run.resumed:
            assert run.checkpoint_step >= 1


def test_report_pass_and_json() -> None:
    result = asyncio.run(run_simulation(SMALL))
    plan = build_arrival_plan(SMALL)
    report = build_report(
        scenario="unit-small",
        profile=SMALL,
        plan=plan,
        result=result,
        generated_at="2026-11-22T00:00:00Z",
    )
    assert report.passed
    markdown = render_markdown(report)
    for heading in (
        "# TidalAgent 容量报告",
        "## 1. 结论",
        "## 2. 核心指标",
        "## 3. 控制面",
        "## 4. 数据面与干扰",
        "## 5. 瓶颈与建议",
        "## 6. 复现",
    ):
        assert heading in markdown, heading
    assert "PASS" in markdown
    assert "调度延迟 p95" in markdown
    assert "抢占恢复率" in markdown
    assert f"seed={SMALL.seed}" in markdown
    data = report_to_dict(report)
    assert data["scenario"] == "unit-small"
    assert data["result"] == "PASS"
    assert data["metrics"]["scheduling_latency_p95_s"] <= 10.0
    assert data["questions"] and len(data["questions"]) == 5


def test_report_fails_on_lost_task() -> None:
    result = asyncio.run(run_simulation(SMALL))
    broken = replace(result, reconcile=reconcile(["missing-task"], []))
    report = build_report(
        scenario="broken",
        profile=SMALL,
        plan=build_arrival_plan(SMALL),
        result=broken,
    )
    assert not report.passed
    assert "FAIL" in render_markdown(report)


@pytest.mark.slow
def test_10k_soak() -> None:
    profile = LoadProfile(
        tasks=20_000,
        initial_backlog=12_000,
        rate_per_s=1.7,
        burst_rate_per_s=5.1,
        ramp_s=300.0,
        steady_s=5400.0,
        burst_s=300.0,
        max_running=1000,
        admission_interval_s=5.0,
        batch_max=500,
        seed=42,
        retryable_fail_rate=0.0,
        fatal_fail_rate=0.0,
        preempt_interval_s=600.0,
        preempt_fraction=0.02,
    )
    result = asyncio.run(run_simulation(profile))
    assert result.submitted == 20_000
    assert result.reconcile.balanced
    assert result.max_queue_depth >= 10_000
    assert result.queue_above_seconds(10_000) >= 600
    assert result.max_running >= 900
    assert percentile(result.scheduling_latencies, 95) < 10.0
    assert percentile(result.scheduling_latencies, 99) < 30.0
    assert result.recovery_rate >= 0.99