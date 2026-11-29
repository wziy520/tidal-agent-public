"""Admission quota, tenant exclusions and fair candidate selection (S-03).

``tidal/queue.py`` is not part of the Wave-1 domain core, so the quota
formula from Spec 01 §2.4 lives here as a documented service-local helper.
The formula is pure and clock-injected: headroom x capacity x density cap,
damped by beta and a linear ramp after window open.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from services.scheduler.ports import CapacitySnapshot
from tidal.fairshare import drf_allocate, order_entries
from tidal.models import QueueEntry, ResourceUsage, Task, Tenant, UsageRecord

DEFAULT_PER_TENANT_CAP = 50
DEFAULT_REF_MEM_GB = 4.0
SECONDS_PER_HOUR = 3600.0
EPS = 1e-9


@dataclass(frozen=True)
class AdmissionPlan:
    capacity_slots: int
    target_concurrency: int
    gap: int
    batch_size: int
    ramp_factor: float
    reason: str
    policy_slots: int = 0
    limiting: str = ""


def _clamp01(value: float) -> float:
    if value <= 0.0:
        return 0.0
    if value >= 1.0:
        return 1.0
    return value


def compute_capacity_slots(
    node_count: int,
    density_cap_per_node: int,
    agent_cpu_budget: float,
    ref_cpu_per_agent: float,
) -> int:
    """Density and CPU-budget bound on concurrently runnable agent pods."""

    return min(
        max(0, node_count) * max(0, density_cap_per_node),
        int(math.floor(max(0.0, agent_cpu_budget) / max(ref_cpu_per_agent, EPS))),
    )


def compute_admission_quota(
    headroom: float,
    *,
    node_count: int,
    running: int,
    admitted_not_started: int,
    now: datetime,
    window_opened_at: datetime | None,
    density_cap_per_node: int,
    ref_cpu_per_agent: float,
    agent_cpu_budget: float,
    beta: float = 0.5,
    batch_max: int = 500,
    ramp_up_s: int = 600,
    window_end: datetime | None = None,
    drain_lead_s: float = 0.0,
) -> AdmissionPlan:
    """Compute how many tasks this cycle may admit (Spec 01 §2.4)."""

    capacity_slots = compute_capacity_slots(
        node_count, density_cap_per_node, agent_cpu_budget, ref_cpu_per_agent
    )
    target = int(math.floor(_clamp01(headroom) * capacity_slots))
    gap = max(0, target - max(0, running) - max(0, admitted_not_started))
    ramp = _ramp_factor(now, window_opened_at, ramp_up_s)
    batch = max(0, int(math.floor(beta * gap * ramp)))
    batch = min(batch, max(0, batch_max))

    if window_end is not None and (window_end - now).total_seconds() <= drain_lead_s:
        return AdmissionPlan(capacity_slots, target, gap, 0, ramp, "draining")
    if capacity_slots <= 0:
        return AdmissionPlan(capacity_slots, target, gap, 0, ramp, "no_capacity")
    if gap <= 0:
        return AdmissionPlan(capacity_slots, target, gap, 0, ramp, "no_gap")
    return AdmissionPlan(capacity_slots, target, gap, batch, ramp, "admission")


def _ramp_factor(
    now: datetime, window_opened_at: datetime | None, ramp_up_s: int
) -> float:
    """Linear ramp anchored on the observed window-open transition.

    P3-7: ``window_opened_at is None`` (a scheduler restart mid-window, or a
    window that was already open) deliberately runs at full speed instead of
    re-ramping; re-ramping after every restart would starve admission.
    """

    if window_opened_at is None or ramp_up_s <= 0:
        return 1.0
    elapsed = max(0.0, (now - window_opened_at).total_seconds())
    return _clamp01(elapsed / float(ramp_up_s))


def group_candidates(
    entries: Sequence[QueueEntry],
    per_tenant_cap: int = DEFAULT_PER_TENANT_CAP,
    *,
    band_weights: Mapping[str, float] | None = None,
) -> dict[str, list[QueueEntry]]:
    """Group by tenant, band/EDF-sort each queue and cap its sample size."""

    grouped: dict[str, list[QueueEntry]] = {}
    for entry in entries:
        grouped.setdefault(entry.tenant_id, []).append(entry)
    return {
        tenant: order_entries(list(items), band_weights)[
            : max(1, per_tenant_cap)
        ]
        for tenant, items in grouped.items()
    }


def choose_batch(
    candidates: Mapping[str, list[QueueEntry]],
    usage: Mapping[str, ResourceUsage],
    weights: Mapping[str, float],
    capacity_slots: int,
    *,
    per_tenant_cap: int = DEFAULT_PER_TENANT_CAP,
    alpha: float = 0.2,
    t_ref_s: float = 3600.0,
    band_weights: Mapping[str, float] | None = None,
    max_picks: Mapping[str, int] | None = None,
) -> list[str]:
    """Select task ids by tenant-fair DRF while preserving EDF within a tenant."""

    capped = {
        tenant: order_entries(list(entries), band_weights)[
            : max(1, per_tenant_cap)
        ]
        for tenant, entries in candidates.items()
        if entries
    }
    return drf_allocate(
        capped,
        usage,
        weights,
        max(0, capacity_slots),
        alpha=alpha,
        t_ref_s=t_ref_s,
        band_weights=band_weights,
        max_picks=max_picks,
    )


def thin_by_cpu(
    task_ids: Sequence[str],
    tasks: Mapping[str, Task],
    budget: float,
    reserved: float = 0.0,
) -> tuple[list[str], list[str]]:
    """Second-pass CPU trim so admission never oversells the CPU budget."""

    remaining = float(budget) - float(reserved)
    kept: list[str] = []
    dropped: list[str] = []
    for task_id in task_ids:
        task = tasks.get(task_id)
        if task is None:
            dropped.append(task_id)
            continue
        if task.est_cpu <= remaining + EPS:
            kept.append(task_id)
            remaining -= task.est_cpu
        else:
            dropped.append(task_id)
    return kept, dropped


def build_usage(
    running_counts: Mapping[str, int],
    capacity: CapacitySnapshot,
    now: datetime,
    *,
    ref_cpu_per_agent: float = 2.0,
    ref_mem_gb: float = DEFAULT_REF_MEM_GB,
) -> dict[str, ResourceUsage]:
    """Normalise currently running tasks into DRF shares."""

    if capacity.allocatable_cpu <= 0.0 or capacity.allocatable_mem_gb <= 0.0:
        return {
            tenant_id: ResourceUsage(evaluated_at=now)
            for tenant_id in running_counts
        }
    usage: dict[str, ResourceUsage] = {}
    for tenant_id, running in running_counts.items():
        cpu = (max(0, running) * ref_cpu_per_agent) / capacity.allocatable_cpu
        mem = (max(0, running) * ref_mem_gb) / capacity.allocatable_mem_gb
        usage[tenant_id] = ResourceUsage(
            cpu=_clamp01(cpu),
            mem=_clamp01(mem),
            cpu_capacity=capacity.allocatable_cpu,
            mem_capacity=capacity.allocatable_mem_gb,
            evaluated_at=now,
        )
    return usage


def compute_exclusions(
    tenants: Sequence[Tenant],
    running_counts: Mapping[str, int],
    usage: Mapping[str, UsageRecord] | None = None,
) -> frozenset[str]:
    """Tenants that reached concurrency or daily hard quota (Spec §3.1)."""

    totals = usage or {}
    excluded: set[str] = set()
    for tenant in tenants:
        if running_counts.get(tenant.id, 0) >= tenant.quota.max_concurrent:
            excluded.add(tenant.id)
            continue
        record = totals.get(tenant.id)
        if record is None:
            continue
        cpu_hours = record.cpu_seconds / SECONDS_PER_HOUR
        if cpu_hours >= tenant.quota.daily_cpu_hours or record.tokens >= tenant.quota.daily_tokens:
            excluded.add(tenant.id)
    return frozenset(excluded)