"""Adapters that bind the lifecycle saga to real platform components.

The saga is deliberately IO-free: it depends on narrow protocols.  These
adapters connect it to the org directory, audit chain and lease service without
changing either side's contract.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, Protocol

from tidal.lease import LeaseService
from tidal.models import AuditEntry
from tidal.ports import AuditRepo


class DirectoryLike(Protocol):
    async def by_uid(self, uid: str): ...

    async def save_membership(self, membership) -> None: ...

    async def list_memberships(self) -> list: ...

    async def save_grant(self, grant) -> None: ...

    async def revoke_grants(
        self, uid: str, keep_projects: frozenset[str], actor: str
    ) -> int: ...


class OrgDirectoryLifecycleAdapter:
    """Map the saga's ``get_membership`` naming onto OrgDirectory."""

    def __init__(self, directory: DirectoryLike) -> None:
        self._directory = directory

    async def get_membership(self, uid: str):
        return await self._directory.by_uid(uid)

    async def save_membership(self, membership) -> None:
        await self._directory.save_membership(membership)

    async def list_memberships(self) -> list:
        return await self._directory.list_memberships()

    async def save_grant(self, grant) -> None:
        await self._directory.save_grant(grant)

    async def revoke_grants(
        self, uid: str, keep_projects: frozenset[str], actor: str
    ) -> int:
        return await self._directory.revoke_grants(uid, keep_projects, actor)


class LeaseServiceRevoker:
    """Exact ``LeaseRevoker`` bridge with the saga's missing actor argument."""

    def __init__(self, leases: LeaseService, *, actor: str = "system:identity-sync") -> None:
        self._leases = leases
        self._actor = actor

    async def revoke_prefix(
        self,
        *,
        owner_uid: str | None = None,
        host: str | None = None,
        reason: str,
        now: datetime,
    ) -> int:
        return await self._leases.revoke_prefix(
            owner_uid=owner_uid,
            host=host,
            reason=reason,
            actor=self._actor,
            now=now,
        )


class RepoAuditSink:
    """Saga audit port over the append-only audit chain."""

    def __init__(self, repo: AuditRepo | None) -> None:
        self._repo = repo

    async def append(
        self,
        *,
        action: str,
        actor: str,
        target: str,
        payload: dict[str, object],
        ts: datetime,
    ) -> None:
        if self._repo is None:
            return
        entry = AuditEntry(
            entry_id=uuid.uuid4().hex,
            tenant_id=None,
            actor=actor,
            action=action,
            target=target,
            payload=dict(payload),
            ts=ts,
        )
        await self._repo.append(entry)


class NoopWorkloadControl:
    """Task/volume control bridge for deployments without those adapters."""

    def __init__(self, tasks: Any | None = None) -> None:
        self._tasks = tasks
        self.cancelled: list[str] = []
        self.snapshotted: list[str] = []
        self.reassigned: list[str] = []

    async def cancel_tasks(self, uid: str, *, reason: str) -> int:
        del reason
        self.cancelled.append(uid)
        return 0

    async def snapshot_volumes(self, uid: str) -> str | None:
        self.snapshotted.append(uid)
        return None

    async def reassign_owner(self, uid: str, *, actor: str) -> int:
        del actor
        self.reassigned.append(uid)
        return 0


def revoked_at_or_now(value: datetime | None) -> datetime:
    return value or datetime.now(UTC)


__all__ = [
    "LeaseServiceRevoker",
    "NoopWorkloadControl",
    "OrgDirectoryLifecycleAdapter",
    "RepoAuditSink",
]