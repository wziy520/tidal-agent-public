"""Active token/lease revocation list plus E3 ``revoke_prefix`` bridge.

TTL alone leaves a window ("already left, token still valid for 20 min").
Offboarding therefore records the uid in a revocation list and calls E3's
batch lease revocation synchronously (Spec 10 §2.2.5).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict


@runtime_checkable
class LeaseRevoker(Protocol):
    """Exact E3 ``LeaseRepo.revoke_prefix`` signature (Spec 10 §4.3)."""

    async def revoke_prefix(
        self,
        *,
        owner_uid: str | None = None,
        host: str | None = None,
        reason: str,
        now: datetime,
    ) -> int: ...


class RevocationResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    uid: str
    revoked_at: datetime
    leases_revoked: int = 0
    already_revoked: bool = False


class RevocationRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    uid: str
    revoked_at: datetime
    reason: str
    leases_revoked: int = 0


class TokenRevoker:
    """Persistent-in-process revocation list; E3 owns durable lease storage."""

    def __init__(self, lease_revoker: LeaseRevoker | None = None) -> None:
        self._lease_revoker = lease_revoker
        self._records: dict[str, RevocationRecord] = {}

    async def revoke_prefix(
        self, uid: str, *, reason: str, now: datetime | None = None
    ) -> RevocationResult:
        timestamp = now or datetime.now(UTC)
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        already = uid in self._records
        if not already:
            # Record before calling E3: the account stays revoked even if the
            # lease sweep fails (fail-closed + alert).
            self._records[uid] = RevocationRecord(
                uid=uid, revoked_at=timestamp, reason=reason
            )
        leases = 0
        if self._lease_revoker is not None:
            leases = await self._lease_revoker.revoke_prefix(
                owner_uid=uid, host=None, reason=reason, now=timestamp
            )
        record = self._records[uid].model_copy(update={"leases_revoked": leases})
        self._records[uid] = record
        return RevocationResult(
            uid=uid,
            revoked_at=record.revoked_at,
            leases_revoked=leases,
            already_revoked=already,
        )

    def is_revoked(self, uid: str) -> bool:
        return uid in self._records

    def revoked_at(self, uid: str) -> datetime | None:
        record = self._records.get(uid)
        return record.revoked_at if record is not None else None

    def record(self, uid: str) -> RevocationRecord | None:
        return self._records.get(uid)