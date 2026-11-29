"""Hierarchical quota enforcement for submission and scheduling (E1-T2).

``QuotaTree`` is pure domain logic; this module binds it to the organisation
directory and a usage provider so the API server (submit) and the scheduler
(admission) make the *same* ancestor-min decision.  A missing org binding or
an org tree without quota nodes is "not governed" (``None``), never "deny".
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Protocol

from tidal.errors import NotFound, QuotaExceeded
from tidal.models import Tenant
from tidal.org import OrgUnit
from tidal.quota_tree import OrgQuota, QuotaDecision, QuotaRequest, QuotaTree, Usage
from tidal.statemachine import TaskState

UsageProvider = Callable[[frozenset[str], datetime], Awaitable[Usage]]
_ACTIVE_STATES = frozenset(
    {TaskState.QUEUED, TaskState.ADMITTED, TaskState.RUNNING, TaskState.CHECKPOINTED}
)


class QuotaDirectory(Protocol):
    async def list_units(self) -> list[OrgUnit]: ...

    async def list_quotas(self) -> list[OrgQuota]: ...


class QuotaAuditSink(Protocol):
    async def append(self, **fields: Any) -> None: ...


class OrgQuotaGate:
    """Ancestor-min quota checks over org units and descendants' usage."""

    def __init__(
        self,
        directory: QuotaDirectory,
        usage_provider: UsageProvider,
        *,
        audit: QuotaAuditSink | None = None,
    ) -> None:
        self.directory = directory
        self.usage_provider = usage_provider
        self.audit = audit

    async def tree(self) -> QuotaTree:
        return QuotaTree(
            await self.directory.list_units(),
            await self.directory.list_quotas(),
        )

    async def check_org_unit(
        self,
        org_unit_id: str,
        requested: QuotaRequest,
        *,
        now: datetime,
        tree: QuotaTree | None = None,
    ) -> QuotaDecision:
        current = tree or await self.tree()
        chain = current.ancestor_chain(org_unit_id)
        usage: dict[str, Usage] = {}
        for unit in chain:
            ids = _subtree_ids(current, unit)
            usage[unit.id] = await self.usage_provider(frozenset(ids), now)
        return current.check(org_unit_id, usage, requested, window_open=True)

    async def check_tenant(
        self,
        tenant: Tenant,
        requested: QuotaRequest,
        *,
        now: datetime,
        actor: str,
        request_id: str = "",
    ) -> QuotaDecision | None:
        """Return ``None`` when the tenant is not bound to an org unit."""

        if not tenant.org_unit_id:
            return None
        try:
            decision = await self.check_org_unit(
                tenant.org_unit_id, requested, now=now
            )
        except NotFound:
            return None
        if not decision.allowed:
            await self._audit_denial(
                tenant,
                decision,
                actor=actor,
                request_id=request_id,
            )
            raise QuotaExceeded(
                "hierarchical quota exceeded at "
                f"{decision.limiting_ancestor}: "
                + "; ".join(decision.reason_chain),
                code="quota_exceeded",
            )
        return decision

    async def exclusions(
        self,
        tenants: list[Tenant],
        *,
        now: datetime,
    ) -> frozenset[str]:
        """Tenants that may not receive another concurrent task this cycle."""

        try:
            tree = await self.tree()
        except NotFound:
            return frozenset()
        if not tree.quotas:
            return frozenset()
        excluded: set[str] = set()
        for tenant in tenants:
            if not tenant.org_unit_id or tenant.org_unit_id not in tree.units:
                continue
            try:
                decision = await self.check_org_unit(
                    tenant.org_unit_id,
                    QuotaRequest(concurrent=1),
                    now=now,
                    tree=tree,
                )
            except NotFound:
                continue
            if not decision.allowed:
                excluded.add(tenant.id)
        return frozenset(excluded)

    async def _audit_denial(
        self,
        tenant: Tenant,
        decision: QuotaDecision,
        *,
        actor: str,
        request_id: str,
    ) -> None:
        if self.audit is None:
            return
        await self.audit.append(
            tenant_id=tenant.id,
            actor=actor or "system",
            action="quota.hierarchical_rejected",
            resource_type="quota",
            resource_id=tenant.org_unit_id,
            payload={
                "org_unit_id": tenant.org_unit_id,
                "limiting_ancestor": decision.limiting_ancestor,
                "reason": decision.reason,
                "reason_chain": list(decision.reason_chain),
            },
            request_id=request_id,
        )


def _subtree_ids(tree: QuotaTree, unit: OrgUnit) -> list[str]:
    prefix = f"{unit.path}/"
    return [
        candidate.id
        for candidate in tree.units.values()
        if candidate.path == unit.path or candidate.path.startswith(prefix)
    ]


def request_for_submission(*, est_cpu: float, est_duration_s: int) -> QuotaRequest:
    """Translate task estimates into quota-tree units (CPU hours)."""

    cpu_hours = max(0.0, float(est_cpu)) * max(0, int(est_duration_s)) / 3600.0
    return QuotaRequest(concurrent=1, cpu_hours=cpu_hours)


async def usage_from_tasks_async(
    task_repo: Any,
    unit_ids: frozenset[str],
    now: datetime,
) -> Usage:
    rows, _total = await task_repo.list(None, None, 1, 100_000)
    concurrent = 0
    cpu_seconds = 0.0
    tokens = 0
    today = now.date()
    for task in rows:
        if getattr(task, "org_unit_id", None) not in unit_ids:
            continue
        if task.state in _ACTIVE_STATES:
            concurrent += 1
        updated = getattr(task, "updated_at", None)
        if updated is not None and updated.date() == today:
            cpu_seconds += float(getattr(task, "cpu_seconds", 0.0) or 0.0)
            tokens += int(getattr(task, "tokens_used", 0) or 0)
    return Usage(
        concurrent=concurrent,
        cpu_hours=cpu_seconds / 3600.0,
        tokens=tokens,
    )


__all__ = [
    "OrgQuotaGate",
    "QuotaDirectory",
    "UsageProvider",
    "request_for_submission",
    "usage_from_tasks_async",
]