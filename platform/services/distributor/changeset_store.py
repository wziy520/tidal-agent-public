"""In-memory changeset repository (development and tests).

Keeps the same optimistic-lock semantics as the legacy distribution store: an
update whose ``updated_at`` moves backwards is rejected with ``Conflict``.
"""

from __future__ import annotations

import asyncio

from tidal.changeset import Changeset, ChangesetState, DistributionPlan
from tidal.errors import Conflict


class MemoryChangesetStore:
    """Optimistic-lock store used by tests and the memory dev stack."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._plans: dict[str, DistributionPlan] = {}
        self._changesets: dict[str, Changeset] = {}

    async def save_plan(self, plan: DistributionPlan) -> None:
        async with self._lock:
            existing = self._plans.get(plan.plan_id)
            if existing is not None and plan.updated_at < existing.updated_at:
                raise Conflict(f"stale plan update for {plan.plan_id}")
            self._plans[plan.plan_id] = plan

    async def get_plan(self, plan_id: str) -> DistributionPlan | None:
        async with self._lock:
            return self._plans.get(plan_id)

    async def plans_by_task(self, task_id: str) -> list[DistributionPlan]:
        async with self._lock:
            plans = [p for p in self._plans.values() if p.task_id == task_id]
        plans.sort(key=lambda p: (p.created_at, p.plan_id))
        return plans

    async def save_changeset(self, cs: Changeset) -> None:
        async with self._lock:
            existing = self._changesets.get(cs.changeset_id)
            if existing is not None and cs.updated_at < existing.updated_at:
                raise Conflict(f"stale changeset update for {cs.changeset_id}")
            self._changesets[cs.changeset_id] = cs

    async def changesets(self, plan_id: str) -> list[Changeset]:
        async with self._lock:
            rows = [c for c in self._changesets.values() if c.plan_id == plan_id]
        rows.sort(key=lambda c: (c.repo, c.changeset_id))
        return rows

    async def by_state(self, state: ChangesetState) -> list[Changeset]:
        async with self._lock:
            return [c for c in self._changesets.values() if c.state is state]

    async def get_changeset(self, changeset_id: str) -> Changeset | None:
        async with self._lock:
            return self._changesets.get(changeset_id)


__all__ = ["MemoryChangesetStore"]