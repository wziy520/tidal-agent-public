"""Scheduler policy runtime: hot reload, band weights, band preemption (E7a).

The loop calls :meth:`PolicyRuntime.refresh` once per cycle.  A store failure
never blocks scheduling: the last known policy stays in force (fail-safe but
bounded), and the failure count is exposed for metrics/readiness.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from services.scheduler.policy_store import PolicyStore
from tidal.models import Task, Tenant
from tidal.scheduling_policy import SchedulingPolicy, default_policy

logger = logging.getLogger(__name__)

DEFAULT_PREEMPT_MIN_RUNTIME_S = 300


def is_policy_newer(
    candidate: SchedulingPolicy | None, current: SchedulingPolicy | None
) -> bool:
    if candidate is None:
        return False
    if current is None:
        return True
    return candidate.version > current.version


class PolicyRuntime:
    """Version-fenced policy holder refreshed from the store each cycle."""

    def __init__(self, store: PolicyStore | None = None) -> None:
        self._store = store
        self._policy: SchedulingPolicy | None = None
        self._version = 0
        self.load_failures = 0

    @property
    def policy(self) -> SchedulingPolicy | None:
        return self._policy

    @property
    def version(self) -> int:
        return self._version

    @property
    def enforced(self) -> bool:
        return self._policy is not None and self._policy.is_enforced

    async def refresh(self) -> SchedulingPolicy | None:
        if self._store is None:
            return None
        try:
            policy = await self._store.load()
            version_loader = getattr(self._store, "version", None)
            store_version = int(await version_loader()) if version_loader else None
        except Exception:  # noqa: BLE001 - keep the last known good policy
            self.load_failures += 1
            logger.warning("scheduling policy load failed", exc_info=True)
            return self._policy
        # P2-10: version 0/None is the store's tombstone.  A deleted override
        # must roll back to the built-in default policy instead of pinning the
        # previous row forever.
        if store_version == 0 and self._policy is not None:
            self._policy = default_policy()
            self._version = 0
            logger.info("scheduling policy deleted; reverted to the default policy")
            return self._policy
        if policy is None:
            return self._policy
        newer = (
            store_version > self._version
            if store_version is not None
            else is_policy_newer(policy, self._policy)
        )
        if self._policy is None or newer:
            if self._policy is not None:
                logger.info(
                    "scheduling policy reloaded",
                    extra={"from_version": self._policy.version, "to_version": policy.version},
                )
            self._policy = policy
            self._version = (
                store_version if store_version is not None else policy.version
            )
        return self._policy


def resolve_band_weights(
    policy: SchedulingPolicy,
    entries: Iterable[object],
    tasks: Mapping[str, Task],
    tenants: Mapping[str, Tenant],
) -> dict[str, float]:
    """Map queue entry -> band weight using task type, BU, priority, clearance."""

    weights: dict[str, float] = {}
    for entry in entries:
        task_id = entry.task_id
        task = tasks.get(task_id)
        tenant = tenants.get(entry.tenant_id)
        task_type = None
        clearance = None
        if task is not None:
            task_type = getattr(task.task_type, "value", task.task_type)
            clearance = task.data_level
        bu = None if tenant is None else tenant.bu
        weights[task_id] = policy.band_weight_for(
            task_type=task_type,
            bu=bu,
            priority=int(entry.priority),
            clearance=clearance,
        )
    return weights


def tenant_weights(
    policy: SchedulingPolicy, tenants: Iterable[Tenant]
) -> dict[str, float]:
    """Effective DRF weight = tenant quota weight x BU weight."""

    return {
        tenant.id: policy.tenant_weight(tenant.quota.weight, tenant.bu)
        for tenant in tenants
    }


def per_tenant_max_picks(
    policy: SchedulingPolicy, tenants: Iterable[Tenant]
) -> dict[str, int]:
    """Per-cycle admission rate override; unlimited tenants are omitted."""

    picks: dict[str, int] = {}
    for tenant in tenants:
        override = policy.volume.tenant_volume(tenant.id)
        if override is not None and override.rate_per_cycle is not None:
            picks[tenant.id] = override.rate_per_cycle
    return picks


@dataclass(frozen=True)
class BandPreemptionPlan:
    victims: tuple[str, ...] = ()
    high_priority_pending: tuple[str, ...] = ()


def select_band_preemption_victims(
    policy: SchedulingPolicy,
    *,
    queued: Sequence[Task],
    running: Sequence[Task],
    tenant_bu: Mapping[str, str | None],
    now: datetime,
    min_runtime_s: int = DEFAULT_PREEMPT_MIN_RUNTIME_S,
    exclude: frozenset[str] = frozenset(),
    max_batch: int = 100,
) -> BandPreemptionPlan:
    """High bands with ``preempt_lower`` displace strictly lower running bands."""

    def band_of(task: Task):
        return policy.band_for(
            task_type=getattr(task.task_type, "value", task.task_type),
            bu=tenant_bu.get(task.tenant_id),
            priority=task.priority,
            clearance=task.data_level,
        )

    high = [
        (task, band)
        for task in queued
        if (band := band_of(task)).preempt_lower
    ]
    if not high:
        return BandPreemptionPlan()
    ceiling = max(band.weight for _task, band in high)
    pending = tuple(task.id for task, _band in high)
    victims: list[Task] = []
    for task in running:
        if task.id in exclude:
            continue
        runtime = (now - (task.started_at or now)).total_seconds()
        if runtime < min_runtime_s:
            continue
        if band_of(task).weight < ceiling:
            victims.append(task)
    victims.sort(
        key=lambda task: (
            band_of(task).weight,
            task.started_at or now,
            task.id,
        )
    )
    # P1-9: never drain more victims than the number of waiting high-band
    # tasks; one pending task must not evict an entire batch of work.
    limit = min(max_batch, len(pending))
    return BandPreemptionPlan(
        victims=tuple(task.id for task in victims[:limit]),
        high_priority_pending=pending,
    )


def select_pause_drain_targets(
    policy: SchedulingPolicy,
    *,
    running: Sequence[Task],
    exclude: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    """Running tasks to checkpoint when a pause requested ``drain``."""

    volume = policy.volume
    if not volume.drain_on_pause:
        return ()
    selected: list[str] = []
    for task in running:
        if task.id in exclude:
            continue
        if volume.global_paused or task.tenant_id in volume.paused_tenants:
            selected.append(task.id)
    return tuple(selected)