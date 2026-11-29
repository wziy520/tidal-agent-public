"""S-03: admission quota, tenant exclusions and fair candidate selection."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import timedelta

import pytest

from services.scheduler.admission import (
    AdmissionPlan,
    build_usage,
    choose_batch,
    compute_admission_quota,
    compute_exclusions,
    group_candidates,
    thin_by_cpu,
)
from services.scheduler.ports import CapacitySnapshot
from tests.conftest import FIXED_NOW, make_entry, make_task, make_tenant
from tidal.models import ResourceUsage, TaskState, UsageRecord


def quota(**overrides):
    defaults = dict(
        node_count=21,
        running=100,
        admitted_not_started=50,
        now=FIXED_NOW,
        window_opened_at=None,
        density_cap_per_node=48,
        ref_cpu_per_agent=2.0,
        agent_cpu_budget=2000.0,
        beta=0.5,
        batch_max=500,
        ramp_up_s=600,
    )
    defaults.update(overrides)
    return compute_admission_quota(**defaults)


def test_quota__headroom_half__gap_and_batch() -> None:
    plan = quota(headroom=0.5)
    assert isinstance(plan, AdmissionPlan)
    assert plan.capacity_slots == 1000
    assert plan.target_concurrency == 500
    assert plan.gap == 350
    assert plan.batch_size == 175
    assert plan.reason == "admission"


def test_quota__density_vs_cpu_budget__takes_min() -> None:
    plan = quota(
        headroom=1.0,
        node_count=10,
        density_cap_per_node=48,
        agent_cpu_budget=20.0,
        ref_cpu_per_agent=2.0,
    )
    assert plan.capacity_slots == 10


def test_quota__ramp_half__halves_batch() -> None:
    plan = quota(headroom=0.5, window_opened_at=FIXED_NOW - timedelta(minutes=5))
    assert plan.ramp_factor == pytest.approx(0.5)
    assert plan.batch_size == 87  # floor(0.5 * 350 * 0.5)


def test_quota__gap_non_positive__zero_batch() -> None:
    plan = quota(headroom=0.1, running=1000, admitted_not_started=0)
    assert plan.gap == 0
    assert plan.batch_size == 0
    assert plan.reason == "no_gap"


def test_quota__batch_over_max__truncated() -> None:
    plan = quota(headroom=1.0, batch_max=10)
    assert plan.batch_size == 10


def test_quota__headroom_clamped() -> None:
    assert quota(headroom=-3.0).target_concurrency == 0
    assert quota(headroom=9.0).target_concurrency == 1000


def test_quota__window_draining__zero_batch() -> None:
    plan = quota(
        headroom=0.9,
        window_end=FIXED_NOW + timedelta(minutes=10),
        drain_lead_s=900,
    )
    assert plan.batch_size == 0
    assert plan.reason == "draining"


def test_quota__zero_capacity__zero_batch() -> None:
    plan = quota(headroom=0.9, node_count=0, agent_cpu_budget=0.0)
    assert plan.capacity_slots == 0
    assert plan.batch_size == 0


def test_group_candidates__edf_and_per_tenant_cap() -> None:
    late = make_entry(task_id="t1", deadline=FIXED_NOW + timedelta(hours=2))
    early = make_entry(task_id="t2", deadline=FIXED_NOW + timedelta(hours=1))
    no_deadline = make_entry(task_id="t3", deadline=None, priority=99)
    other = make_entry(task_id="t4", tenant_id="tenant-2")
    grouped = group_candidates([late, early, no_deadline, other], per_tenant_cap=2)
    assert [e.task_id for e in grouped["tenant-1"]] == ["t2", "t1"]
    assert [e.task_id for e in grouped["tenant-2"]] == ["t4"]


def test_choose_batch__fair_across_tenants_and_bounded() -> None:
    entries = [
        make_entry(task_id=f"a{i}", tenant_id="tenant-a", enqueue_seq=1000 + i)
        for i in range(5)
    ] + [
        make_entry(task_id=f"b{i}", tenant_id="tenant-b", enqueue_seq=2000 + i)
        for i in range(5)
    ]
    chosen = choose_batch(group_candidates(entries), {}, {}, capacity_slots=4)
    assert len(chosen) == 4
    assert any(x.startswith("a") for x in chosen)
    assert any(x.startswith("b") for x in chosen)


def test_choose_batch__zero_capacity__empty() -> None:
    assert choose_batch({"t": [make_entry()]}, {}, {}, capacity_slots=0) == []


def test_choose_batch__usage_and_weights_influence_order() -> None:
    entries = group_candidates(
        [
            make_entry(task_id="heavy", tenant_id="heavy", enqueue_seq=1),
            make_entry(task_id="light", tenant_id="light", enqueue_seq=2),
        ]
    )
    usage = {
        "heavy": ResourceUsage(cpu=0.9, mem=0.9, cpu_capacity=100, mem_capacity=100),
        "light": ResourceUsage(cpu=0.1, mem=0.1, cpu_capacity=100, mem_capacity=100),
    }
    chosen = choose_batch(entries, usage, {"heavy": 1.0, "light": 1.0}, capacity_slots=1)
    assert chosen == ["light"]


def test_thin_by_cpu__drops_task_over_budget_and_preserves_order() -> None:
    tasks = {
        "a": make_task(id="a", est_cpu=2.0),
        "b": make_task(id="b", est_cpu=6.0),
        "c": make_task(id="c", est_cpu=1.0),
    }
    kept, dropped = thin_by_cpu(["a", "b", "c"], tasks, budget=10.0, reserved=5.0)
    assert kept == ["a", "c"]
    assert dropped == ["b"]


def test_build_usage__normalises_shares() -> None:
    capacity = CapacitySnapshot(
        node_count=10,
        allocatable_cpu=1000.0,
        allocatable_mem_gb=2000.0,
        agent_cpu_budget=1000.0,
    )
    usage = build_usage({"tenant-1": 10}, capacity, FIXED_NOW)
    assert usage["tenant-1"].cpu == pytest.approx(0.02)
    assert usage["tenant-1"].mem == pytest.approx(0.02)
    assert usage["tenant-1"].evaluated_at == FIXED_NOW


def test_compute_exclusions__concurrency_daily_cpu_and_tokens() -> None:
    t1 = make_tenant(id="t1")
    t2 = make_tenant(id="t2")
    t3 = make_tenant(id="t3")
    t4 = make_tenant(id="t4")
    usage = {
        "t3": UsageRecord(
            tenant_id="t3",
            task_id="agg",
            ts=FIXED_NOW,
            cpu_seconds=200.0 * 3600 + 1,
            tokens=0,
        ),
        "t4": UsageRecord(
            tenant_id="t4",
            task_id="agg",
            ts=FIXED_NOW,
            cpu_seconds=0,
            tokens=20_000_001,
        ),
    }
    excluded = compute_exclusions(
        [t1, t2, t3, t4], {"t1": 20, "t2": 1}, usage
    )
    assert excluded == frozenset({"t1", "t3", "t4"})


def test_build_usage__zero_capacity__safe() -> None:
    capacity = CapacitySnapshot(
        node_count=0,
        allocatable_cpu=0.0,
        allocatable_mem_gb=0.0,
        agent_cpu_budget=0.0,
    )
    usage = build_usage({"tenant-1": 5}, capacity, FIXED_NOW)
    assert usage["tenant-1"].cpu == 0.0
    assert usage["tenant-1"].mem == 0.0


def test_admission_plan_is_frozen() -> None:
    plan = quota(headroom=0.5)
    with pytest.raises(FrozenInstanceError):
        plan.batch_size = 0  # type: ignore[misc]


def test_state_enum_import_sanity() -> None:
    assert TaskState.QUEUED.value == "QUEUED"