"""Changeset reconciliation: poll PR state, converge, never re-open duplicates.

Reconcile only *reads* remote state.  Re-running it is safe: an ``open``
changeset whose merge request is still open stays open, and a terminal
changeset is never touched again.  Stale ``partial`` plans are surfaced to the
owner so the alerting pipeline can act on them.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from tidal.adapters.vault_crypto import append_audit
from tidal.changeset import Changeset, ChangesetRepo, ChangesetState, DistributionPlan, PlanState
from tidal.errors import NotFound
from tidal.models import require_aware
from tidal.ports import AuditRepo, Notifier

logger = logging.getLogger(__name__)

STALE_AFTER_S = 86_400
_TERMINAL_STATUS = {"merged": ChangesetState.MERGED, "closed": ChangesetState.CLOSED}


class ChangesetStatusSource(Protocol):
    async def status(self, *, repo: str, pr_url: str) -> str | None: ...


@dataclass(frozen=True)
class ReconcileReport:
    plan_id: str
    checked: int = 0
    merged: int = 0
    closed: int = 0
    still_open: int = 0
    errors: int = 0
    stale: bool = False
    changesets: tuple[Changeset, ...] = ()


class ChangesetReconciler:
    def __init__(
        self,
        store: ChangesetRepo,
        status_source: ChangesetStatusSource,
        *,
        clock: Callable[[], datetime] | None = None,
        notifier: Notifier | None = None,
        audit: AuditRepo | None = None,
        stale_after_s: int = STALE_AFTER_S,
    ) -> None:
        self._store = store
        self._status_source = status_source
        self._clock = clock or (lambda: datetime.now(UTC))
        self._notifier = notifier
        self._audit = audit
        self._stale_after_s = stale_after_s

    def _now(self) -> datetime:
        return require_aware(self._clock())

    async def reconcile_plan(self, plan_id: str) -> ReconcileReport:
        plan = await self._store.get_plan(plan_id)
        if plan is None:
            raise NotFound("distribution plan not found")
        changesets = await self._store.changesets(plan_id)
        checked = merged = closed = still_open = errors = 0
        updated: list[Changeset] = []
        for cs in changesets:
            if cs.state is not ChangesetState.OPEN or not cs.pr_url:
                updated.append(cs)
                continue
            checked += 1
            try:
                status = await self._status_source.status(
                    repo=cs.repo, pr_url=cs.pr_url
                )
            except Exception:  # noqa: BLE001 - one repo never blocks the rest
                logger.warning("changeset status poll failed", extra={"repo": cs.repo})
                errors += 1
                updated.append(cs)
                continue
            target = _TERMINAL_STATUS.get((status or "").lower())
            if target is None:
                if (status or "").lower() == "open":
                    still_open += 1
                else:
                    errors += 1
                updated.append(cs)
                continue
            converged = cs.transition(target, self._now())
            await self._store.save_changeset(converged)
            await self._audit_event(plan, converged, self._now())
            merged += target is ChangesetState.MERGED
            closed += target is ChangesetState.CLOSED
            updated.append(converged)
        stale = await self._stale(plan)
        return ReconcileReport(
            plan_id=plan_id,
            checked=checked,
            merged=merged,
            closed=closed,
            still_open=still_open,
            errors=errors,
            stale=stale,
            changesets=tuple(updated),
        )

    async def _stale(self, plan: DistributionPlan) -> bool:
        if plan.state is not PlanState.PARTIAL:
            return False
        age = (self._now() - plan.updated_at).total_seconds()
        if age <= self._stale_after_s:
            return False
        await self._audit_event(
            plan,
            None,
            self._now(),
            action="changeset.partial_stale",
        )
        if self._notifier is not None:
            try:
                await self._notifier.notify(
                    plan.owner_uid,
                    "changeset.partial_stale",
                    {"plan_id": plan.plan_id, "task_id": plan.task_id, "age_s": int(age)},
                )
            except Exception:  # noqa: BLE001 - alerting never blocks reconcile
                logger.warning(
                    "stale changeset notification failed", extra={"plan_id": plan.plan_id}
                )
        return True

    async def _audit_event(
        self,
        plan: DistributionPlan,
        changeset: Changeset | None,
        now: datetime,
        *,
        action: str | None = None,
    ) -> None:
        payload = {"plan_id": plan.plan_id, "task_id": plan.task_id}
        if changeset is not None:
            payload.update(
                {
                    "changeset_id": changeset.changeset_id,
                    "repo": changeset.repo,
                    "state": changeset.state.value,
                }
            )
        await append_audit(
            self._audit,
            action or f"changeset.{changeset.state.value if changeset else 'stale'}",
            plan.owner_uid,
            payload,
            now=now,
        )


__all__ = ["ChangesetReconciler", "ChangesetStatusSource", "ReconcileReport"]