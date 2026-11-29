"""In-memory lease/approval repositories.

These adapters back development, tests and the memory wiring; production uses
the equivalent PG tables created by ``alembic/versions/0004_leases_keys.py``.
All collections are guarded by one lock so renew/revoke races serialize inside
a process; cross-process ordering is enforced by the PG row's renew counter.
"""

from __future__ import annotations

import asyncio
from datetime import datetime

from tidal.errors import Conflict
from tidal.lease import (
    ApprovalRepo,
    ApprovalStatus,
    CredentialApproval,
    CredentialLease,
    LeaseRepo,
    LeaseStatus,
    SensitiveCredentialPolicy,
    SensitivePolicyRepo,
)


class MemoryLeaseRepo(LeaseRepo):
    def __init__(self) -> None:
        self._leases: dict[str, CredentialLease] = {}
        self._lock = asyncio.Lock()

    async def create(self, lease: CredentialLease) -> None:
        async with self._lock:
            if lease.lease_id in self._leases:
                raise Conflict("credential lease already exists")
            self._leases[lease.lease_id] = lease

    async def get(self, lease_id: str) -> CredentialLease | None:
        async with self._lock:
            return self._leases.get(lease_id)

    async def by_task(self, task_id: str) -> list[CredentialLease]:
        async with self._lock:
            return [item for item in self._leases.values() if item.task_id == task_id]

    async def by_owner(
        self, owner_uid: str, active_only: bool = True
    ) -> list[CredentialLease]:
        async with self._lock:
            return [
                item
                for item in self._leases.values()
                if item.owner_uid == owner_uid
                and (not active_only or item.status in {LeaseStatus.ACTIVE, LeaseStatus.RENEWED})
            ]

    async def by_credential(self, credential_id: str) -> list[CredentialLease]:
        async with self._lock:
            return [
                item
                for item in self._leases.values()
                if item.credential_id == credential_id
            ]

    async def save(self, lease: CredentialLease) -> None:
        """State-aware CAS mirroring :class:`PgLeaseRepo` (audit P2-3)."""

        async with self._lock:
            existing = self._leases.get(lease.lease_id)
            if existing is None:
                raise Conflict(f"credential lease not found: {lease.lease_id}")
            if lease.status is LeaseStatus.REVOKED:
                self._leases[lease.lease_id] = lease
                return
            if existing.status in {LeaseStatus.REVOKED, LeaseStatus.EXPIRED}:
                if lease.status is LeaseStatus.EXPIRED:
                    return
                raise Conflict(f"stale lease update: {lease.lease_id}")
            if lease.status is LeaseStatus.EXPIRED:
                if existing.renew_count != lease.renew_count:
                    return
            elif lease.status is LeaseStatus.RENEWED:
                if existing.renew_count != lease.renew_count - 1:
                    raise Conflict(f"stale lease update: {lease.lease_id}")
            elif existing.renew_count != lease.renew_count:
                raise Conflict(f"stale lease update: {lease.lease_id}")
            self._leases[lease.lease_id] = lease

    async def revoke_by_credential(
        self, credential_id: str, *, reason: str, now: datetime
    ) -> int:
        async with self._lock:
            count = 0
            for lease_id, lease in list(self._leases.items()):
                if lease.credential_id != credential_id:
                    continue
                if lease.status is LeaseStatus.REVOKED:
                    continue
                self._leases[lease_id] = lease.revoked(now, reason)
                count += 1
            return count

    async def revoke_prefix(
        self,
        *,
        owner_uid: str | None = None,
        host: str | None = None,
        reason: str,
        now: datetime,
    ) -> int:
        async with self._lock:
            count = 0
            for lease_id, lease in list(self._leases.items()):
                if owner_uid is not None and lease.owner_uid != owner_uid:
                    continue
                if host is not None and lease.host != host:
                    continue
                if lease.status is LeaseStatus.REVOKED:
                    continue
                self._leases[lease_id] = lease.revoked(now, reason)
                count += 1
            return count

    async def sweep_expired(self, now: datetime) -> int:
        async with self._lock:
            count = 0
            for lease_id, lease in list(self._leases.items()):
                if lease.status in {LeaseStatus.ACTIVE, LeaseStatus.RENEWED} and now >= lease.expires_at:
                    self._leases[lease_id] = lease.expired(now)
                    count += 1
            return count


class MemoryApprovalPolicyRepo(SensitivePolicyRepo):
    def __init__(self) -> None:
        self._policies: dict[str, SensitiveCredentialPolicy] = {}
        self._lock = asyncio.Lock()

    async def get(self, credential_id: str) -> SensitiveCredentialPolicy | None:
        async with self._lock:
            return self._policies.get(credential_id)

    async def save(self, policy: SensitiveCredentialPolicy) -> None:
        async with self._lock:
            self._policies[policy.credential_id] = policy


class MemoryApprovalRepo(ApprovalRepo):
    def __init__(self) -> None:
        self._approvals: dict[str, CredentialApproval] = {}
        self._lock = asyncio.Lock()

    async def create(self, approval: CredentialApproval) -> None:
        async with self._lock:
            if approval.approval_id in self._approvals:
                raise Conflict("approval request already exists")
            self._approvals[approval.approval_id] = approval

    async def get(self, approval_id: str) -> CredentialApproval | None:
        async with self._lock:
            return self._approvals.get(approval_id)

    async def by_task(self, task_id: str) -> list[CredentialApproval]:
        async with self._lock:
            return [
                item for item in self._approvals.values() if item.task_id == task_id
            ]

    async def save(self, approval: CredentialApproval) -> None:
        async with self._lock:
            self._approvals[approval.approval_id] = approval

    async def sweep_expired(self, now: datetime) -> int:
        async with self._lock:
            count = 0
            for approval_id, approval in list(self._approvals.items()):
                if (
                    approval.status is ApprovalStatus.PENDING
                    and now >= approval.expires_at
                ):
                    self._approvals[approval_id] = approval.model_copy(
                        update={"status": ApprovalStatus.EXPIRED, "decided_at": now}
                    )
                    count += 1
            return count


__all__ = [
    "MemoryApprovalPolicyRepo",
    "MemoryApprovalRepo",
    "MemoryLeaseRepo",
]