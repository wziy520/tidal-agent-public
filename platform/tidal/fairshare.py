"""Hierarchical fair sharing: weighted DRF across tenants, EDF within a tenant.

``drf_allocate`` answers "which tenant is next"; ``edf_sort`` answers "which
task inside that tenant".  Scores are rounded to three decimals on purpose so
deadline/priority tie-breaks take over when shares are nearly equal; without
rounding, floating-point noise would drown out EDF.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

from tidal.models import QueueEntry, ResourceUsage
from tidal.scheduling_policy import DEFAULT_BAND_WEIGHT

EPS = 1e-9
SCORE_PRECISION = 3
DEFAULT_WEIGHT = 1.0
DEFAULT_ALPHA = 0.2
DEFAULT_T_REF_S = 3600.0


def _deadline_key(deadline: datetime | None) -> tuple[int, float]:
    if deadline is None:
        return (1, float("inf"))
    return (0, deadline.timestamp())


def edf_sort(entries: list[QueueEntry]) -> list[QueueEntry]:
    """Sort a copy of ``entries`` by deadline, then priority, then FIFO sequence."""

    return sorted(
        entries,
        key=lambda e: (
            *_deadline_key(e.deadline),
            -e.priority,
            e.enqueue_seq,
        ),
    )


def band_edf_sort(
    entries: list[QueueEntry],
    band_weights: Mapping[str, float],
) -> list[QueueEntry]:
    """Policy order inside a tenant: band weight, EDF, priority, then FIFO/aging.

    ``band_weights`` is keyed by task id; an unknown id gets the neutral
    weight.  Callers keep the legacy :func:`edf_sort` when no policy applies.
    """

    def key(entry: QueueEntry) -> tuple[object, ...]:
        band = -float(band_weights.get(entry.task_id, DEFAULT_BAND_WEIGHT))
        return (
            band,
            *_deadline_key(entry.deadline),
            -entry.priority,
            entry.queued_at.timestamp(),
            entry.enqueue_seq,
        )

    return sorted(entries, key=key)


def order_entries(
    entries: list[QueueEntry], band_weights: Mapping[str, float] | None
) -> list[QueueEntry]:
    if band_weights:
        return band_edf_sort(entries, band_weights)
    return edf_sort(entries)


def aging_boost(
    entry: QueueEntry, now: datetime, *, t_ref_s: float = DEFAULT_T_REF_S
) -> float:
    """Return a 0..1 anti-starvation boost that grows with queue wait time."""

    if t_ref_s <= 0:
        return 0.0
    waited = max(0.0, (now - entry.queued_at).total_seconds())
    return min(1.0, waited / t_ref_s)


def _score(
    tenant: str,
    queue: list[QueueEntry],
    usage: ResourceUsage,
    weight: float,
    *,
    alpha: float,
    t_ref_s: float,
) -> tuple[float, tuple[int, float], int, int, str]:
    head = queue[0]
    share = max(usage.cpu, usage.mem)
    safe_weight = max(weight, EPS)
    reference = usage.evaluated_at if usage.evaluated_at is not None else head.queued_at
    age = aging_boost(head, reference, t_ref_s=t_ref_s)
    score = share / safe_weight - alpha * age
    return (
        round(score, SCORE_PRECISION),
        _deadline_key(head.deadline),
        -head.priority,
        head.enqueue_seq,
        tenant,
    )


def drf_allocate(
    candidates: Mapping[str, list[QueueEntry]],
    usage: Mapping[str, ResourceUsage],
    weights: Mapping[str, float],
    capacity_slots: int,
    *,
    alpha: float = DEFAULT_ALPHA,
    t_ref_s: float = DEFAULT_T_REF_S,
    band_weights: Mapping[str, float] | None = None,
    max_picks: Mapping[str, int] | None = None,
) -> list[str]:
    """Pick up to ``capacity_slots`` task ids by weighted DRF + aging."""

    if capacity_slots <= 0:
        return []
    queues = {
        tenant: order_entries(list(entries), band_weights)
        for tenant, entries in candidates.items()
        if entries
    }
    if not queues:
        return []
    local_usage = {tenant: usage.get(tenant, ResourceUsage()) for tenant in queues}
    picked: list[str] = []
    picked_by_tenant: dict[str, int] = {}
    caps = max_picks or {}

    def _at_cap(tenant: str) -> bool:
        cap = caps.get(tenant)
        return cap is not None and picked_by_tenant.get(tenant, 0) >= cap

    while len(picked) < capacity_slots:
        eligible = [tenant for tenant in queues if not _at_cap(tenant)]
        if not eligible:
            break
        best_tenant: str | None = None
        best_key: tuple[float, tuple[int, float], int, int, str] | None = None
        for tenant in sorted(eligible):
            queue = queues[tenant]
            key = _score(
                tenant,
                queue,
                local_usage[tenant],
                weights.get(tenant, DEFAULT_WEIGHT),
                alpha=alpha,
                t_ref_s=t_ref_s,
            )
            if best_key is None or key < best_key:
                best_key, best_tenant = key, tenant
        if best_tenant is None:  # pragma: no cover - queues are non-empty
            break
        head = queues[best_tenant].pop(0)
        picked.append(head.task_id)
        picked_by_tenant[best_tenant] = picked_by_tenant.get(best_tenant, 0) + 1
        current = local_usage[best_tenant]
        local_usage[best_tenant] = current.model_copy(
            update={
                "cpu": min(
                    1.0, current.cpu + head.est_cpu / max(current.cpu_capacity, EPS)
                ),
                "mem": min(
                    1.0, current.mem + head.est_mem_gb / max(current.mem_capacity, EPS)
                ),
            }
        )
        if not queues[best_tenant] or _at_cap(best_tenant):
            del queues[best_tenant]
    return picked