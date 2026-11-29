"""PostgreSQL credential-lease and sensitive-policy repositories (E3).

Tables: ``credential_lease`` and ``sensitive_credential_policy`` created by
``alembic/versions/0004_leases_keys.py``.  Renewals are compare-and-set on the
``renew_count`` column so two runner replicas cannot both renew a lease.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tidal.adapters.pg_base import PgRepoBase
from tidal.errors import Conflict
from tidal.lease import (
    ApprovalStatus,
    CredentialLease,
    LeaseStatus,
    SensitiveCredentialPolicy,
)

_METADATA = sa.MetaData()
_ACTIVE = ("active", "renewed")

LEASE = sa.Table(
    "credential_lease",
    _METADATA,
    sa.Column("lease_id", sa.Text(), primary_key=True),
    sa.Column("credential_id", sa.Text(), nullable=False),
    sa.Column("task_id", sa.Text(), nullable=False),
    sa.Column("owner_uid", sa.Text(), nullable=False),
    sa.Column("host", sa.Text()),
    sa.Column("scope", JSONB(), nullable=False),
    sa.Column("issued_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("ttl_s", sa.Integer(), nullable=False),
    sa.Column("renew_count", sa.Integer(), nullable=False),
    sa.Column("max_renews", sa.Integer(), nullable=False),
    sa.Column("status", sa.Text(), nullable=False),
    sa.Column("revoked_at", sa.DateTime(timezone=True)),
    sa.Column("expired_at", sa.DateTime(timezone=True)),
    sa.Column("revoke_reason", sa.Text()),
    sa.Column("approval_ids", ARRAY(sa.Text()), nullable=False),
)

POLICY = sa.Table(
    "sensitive_credential_policy",
    _METADATA,
    sa.Column("credential_id", sa.Text(), primary_key=True),
    sa.Column("requires_approval", sa.Boolean(), nullable=False),
    sa.Column("approver_roles", ARRAY(sa.Text()), nullable=False),
    sa.Column("dual_approval", sa.Boolean(), nullable=False),
    sa.Column("max_ttl_s", sa.Integer(), nullable=False),
)


def _lease(row: Mapping) -> CredentialLease:
    return CredentialLease(
        lease_id=row["lease_id"],
        credential_id=row["credential_id"],
        task_id=row["task_id"],
        owner_uid=row["owner_uid"],
        host=row["host"],
        scope=dict(row["scope"] or {}),
        issued_at=row["issued_at"],
        expires_at=row["expires_at"],
        ttl_s=row["ttl_s"],
        renew_count=row["renew_count"],
        max_renews=row["max_renews"],
        status=LeaseStatus(row["status"]),
        revoked_at=row["revoked_at"],
        expired_at=row["expired_at"],
        revoke_reason=row["revoke_reason"],
        approval_ids=tuple(row["approval_ids"] or ()),
    )


def _policy(row: Mapping) -> SensitiveCredentialPolicy:
    return SensitiveCredentialPolicy(
        credential_id=row["credential_id"],
        requires_approval=row["requires_approval"],
        approver_roles=frozenset(row["approver_roles"] or ()),
        dual_approval=row["dual_approval"],
        max_ttl_s=row["max_ttl_s"],
    )


def _values(lease: CredentialLease) -> dict[str, Any]:
    return {
        "lease_id": lease.lease_id,
        "credential_id": lease.credential_id,
        "task_id": lease.task_id,
        "owner_uid": lease.owner_uid,
        "host": lease.host,
        "scope": dict(lease.scope),
        "issued_at": lease.issued_at,
        "expires_at": lease.expires_at,
        "ttl_s": lease.ttl_s,
        "renew_count": lease.renew_count,
        "max_renews": lease.max_renews,
        "status": lease.status.value,
        "revoked_at": lease.revoked_at,
        "expired_at": lease.expired_at,
        "revoke_reason": lease.revoke_reason,
        "approval_ids": list(lease.approval_ids),
    }


class PgLeaseRepo(PgRepoBase):
    async def create(
        self, lease: CredentialLease, *, session: AsyncSession | None = None
    ) -> None:
        try:
            async with self._scope(session) as s:
                await s.execute(LEASE.insert().values(**_values(lease)))
        except IntegrityError as exc:
            raise Conflict(f"credential lease already exists: {lease.lease_id}") from exc

    async def get(
        self, lease_id: str, *, session: AsyncSession | None = None
    ) -> CredentialLease | None:
        async with self._scope(session) as s:
            row = await _get(s, LEASE, lease_id=lease_id)
            return None if row is None else _lease(row)

    async def by_task(
        self, task_id: str, *, session: AsyncSession | None = None
    ) -> list[CredentialLease]:
        return await self._many(
            LEASE.select().where(LEASE.c.task_id == task_id), session=session
        )

    async def by_owner(
        self,
        owner_uid: str,
        active_only: bool = True,
        *,
        session: AsyncSession | None = None,
    ) -> list[CredentialLease]:
        statement = LEASE.select().where(LEASE.c.owner_uid == owner_uid)
        if active_only:
            statement = statement.where(LEASE.c.status.in_(_ACTIVE))
        return await self._many(statement, session=session)

    async def by_credential(
        self, credential_id: str, *, session: AsyncSession | None = None
    ) -> list[CredentialLease]:
        return await self._many(
            LEASE.select().where(LEASE.c.credential_id == credential_id),
            session=session,
        )

    async def save(
        self, lease: CredentialLease, *, session: AsyncSession | None = None
    ) -> None:
        """Persist a lease transition with strict, state-aware CAS.

        P0-1 (domain audit): renewals may only succeed against a still-active
        row at exactly the expected ``renew_count``; revocation and expiry are
        independent writes so a concurrent renewal can never resurrect a
        REVOKED/EXPIRED lease (previously only ``renew_count`` was compared and
        revoking did not change it).
        """

        statement = sa.update(LEASE)
        if lease.status is LeaseStatus.REVOKED:
            # Revocation always wins and is idempotent.
            statement = statement.where(LEASE.c.lease_id == lease.lease_id)
        elif lease.status is LeaseStatus.EXPIRED:
            statement = statement.where(
                LEASE.c.lease_id == lease.lease_id,
                LEASE.c.status.in_(_ACTIVE),
                LEASE.c.renew_count == lease.renew_count,
            )
        elif lease.status is LeaseStatus.RENEWED:
            statement = statement.where(
                LEASE.c.lease_id == lease.lease_id,
                LEASE.c.status.in_(_ACTIVE),
                LEASE.c.renew_count == lease.renew_count - 1,
            )
        else:  # ACTIVE: only an existing active row may be rewritten
            statement = statement.where(
                LEASE.c.lease_id == lease.lease_id,
                LEASE.c.status.in_(_ACTIVE),
                LEASE.c.renew_count == lease.renew_count,
            )
        async with self._scope(session) as s:
            result = await s.execute(statement.values(**_values(lease)))
            if not result.rowcount:
                if lease.status is LeaseStatus.EXPIRED:
                    current = await self.get(lease.lease_id, session=s)
                    if current is not None and current.is_terminal:
                        return
                raise Conflict(f"stale lease update: {lease.lease_id}")

    async def revoke_by_credential(
        self,
        credential_id: str,
        *,
        reason: str,
        now: datetime,
        session: AsyncSession | None = None,
    ) -> int:
        """Revoke every live lease of one credential (credential-leak response)."""

        async with self._scope(session) as s:
            result = await s.execute(
                sa.update(LEASE)
                .where(
                    LEASE.c.credential_id == credential_id,
                    LEASE.c.status != LeaseStatus.REVOKED.value,
                )
                .values(
                    status=LeaseStatus.REVOKED.value,
                    revoked_at=now,
                    revoke_reason=reason,
                )
            )
            return int(result.rowcount or 0)

    async def revoke_prefix(
        self,
        *,
        owner_uid: str | None = None,
        host: str | None = None,
        reason: str,
        now: datetime,
        session: AsyncSession | None = None,
    ) -> int:
        statement = (
            sa.update(LEASE)
            .where(LEASE.c.status != LeaseStatus.REVOKED.value)
            .values(
                status=LeaseStatus.REVOKED.value,
                revoked_at=now,
                revoke_reason=reason,
            )
        )
        if owner_uid is not None:
            statement = statement.where(LEASE.c.owner_uid == owner_uid)
        if host is not None:
            statement = statement.where(LEASE.c.host == host)
        async with self._scope(session) as s:
            result = await s.execute(statement)
            return int(result.rowcount or 0)

    async def sweep_expired(
        self, now: datetime, *, session: AsyncSession | None = None
    ) -> int:
        async with self._scope(session) as s:
            result = await s.execute(
                sa.update(LEASE)
                .where(
                    LEASE.c.status.in_(_ACTIVE),
                    LEASE.c.expires_at <= now,
                )
                .values(status=LeaseStatus.EXPIRED.value, expired_at=now)
            )
            return int(result.rowcount or 0)

    async def _many(self, statement, *, session: AsyncSession | None) -> list[CredentialLease]:
        statement = statement.order_by(LEASE.c.issued_at, LEASE.c.lease_id)
        async with self._scope(session) as s:
            rows = (await s.execute(statement)).mappings().all()
            return [_lease(row) for row in rows]


class PgSensitivePolicyRepo(PgRepoBase):
    async def get(
        self, credential_id: str, *, session: AsyncSession | None = None
    ) -> SensitiveCredentialPolicy | None:
        async with self._scope(session) as s:
            row = await _get(s, POLICY, credential_id=credential_id)
            return None if row is None else _policy(row)

    async def save(
        self,
        policy: SensitiveCredentialPolicy,
        *,
        session: AsyncSession | None = None,
    ) -> None:
        values = {
            "credential_id": policy.credential_id,
            "requires_approval": policy.requires_approval,
            "approver_roles": sorted(policy.approver_roles),
            "dual_approval": policy.dual_approval,
            "max_ttl_s": policy.max_ttl_s,
        }
        insert_stmt = pg_insert(POLICY).values(**values)
        statement = insert_stmt.on_conflict_do_update(
            index_elements=[POLICY.c.credential_id],
            set_={
                name: getattr(insert_stmt.excluded, name)
                for name in values
                if name != "credential_id"
            },
        )
        async with self._scope(session) as s:
            await s.execute(statement)


async def _get(session: AsyncSession, table: sa.Table, **keys: str) -> dict | None:
    statement = sa.select(table).where(
        *(table.c[name] == value for name, value in keys.items())
    )
    row = (await session.execute(statement)).mappings().first()
    return None if row is None else dict(row)


__all__ = ["PgLeaseRepo", "PgSensitivePolicyRepo", "ApprovalStatus"]