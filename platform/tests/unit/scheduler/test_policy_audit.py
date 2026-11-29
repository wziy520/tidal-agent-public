"""Regression tests for policy preemption and admission-ramp audit fixes."""

from __future__ import annotations

from services.scheduler.admission import compute_admission_quota
from services.scheduler.policy import select_band_preemption_victims
from tests.conftest import FIXED_NOW, make_task
from tidal.scheduling_policy import PriorityBand, default_policy


def _policy() -> object:
    return default_policy().model_copy(
        update={
            "priority_bands": (
                PriorityBand(
                    name="high",
                    weight=100.0,
                    match={"priority_min": 90},
                    preempt_lower=True,
                ),
                PriorityBand(name="low", weight=10.0, match={}),
            ),
            "task_type_defaults": {},
        }
    )


def test_band_preemption_victims_bounded_by_pending_tasks() -> None:
    """P1-9: one pending high-band task evicts at most one victim."""

    running = [
        make_task(
            id=f"{index}" * 32,
            priority=50,
            state="RUNNING",
            started_at=FIXED_NOW,
        )
        for index in range(5)
    ]
    pending = make_task(id="h" * 32, priority=95, state="QUEUED")
    plan = select_band_preemption_victims(
        _policy(),  # type: ignore[arg-type]
        queued=[pending],
        running=running,
        tenant_bu={},
        now=FIXED_NOW,
        min_runtime_s=0,
    )
    assert len(plan.victims) == 1
    assert plan.high_priority_pending == (pending.id,)


def test_restart_mid_window_does_not_reramp_from_zero() -> None:
    """P3-7: no observed open transition means full-speed admission."""

    plan = compute_admission_quota(
        0.9,
        node_count=10,
        running=0,
        admitted_not_started=0,
        now=FIXED_NOW,
        window_opened_at=None,
        density_cap_per_node=10,
        ref_cpu_per_agent=2.0,
        agent_cpu_budget=100.0,
        beta=0.5,
        batch_max=500,
        ramp_up_s=600,
    )
    assert plan.batch_size > 0
    assert plan.ramp_factor == 1.0