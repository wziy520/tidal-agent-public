"""PostgreSQL sensitive-credential approval repository (E3-T7).

Approvals are governance evidence: pending requests must survive restarts and
be visible to every apiserver replica.  Rows are keyed by ``approval_id``;
``save`` upserts so the approve/reject flow is idempotent across replicas.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tidal.adapters.pg_base import PgRepoBase
from tidal.errors import Conflict
from tidal.lease import ApprovalActor, ApprovalStatus, CredentialApproval

_METADATA = sa.MetaData()
APPROVAL = sa.Table(
    "credential_approval",
    _METADATA,
    sa.Column("approval_id", sa.Text(), primary_key=True),
    sa.Column("credential_id", sa.Text(), nullable=False),
    sa.Column("task_id", sa.Text(), nullable=False),
    sa.Column("owner_uid", sa.Text(), nullable=False),
    sa.Column("reason", sa.Text(), nullable=False),
    sa.Column("requested_ttl_s", sa.Integer(), nullable=False),
    sa.Column("status", sa.Text(), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("approvals", JSONB(), nullable=False),
    sa.Column("decided_at", sa.DateTime(timezone=True)),
    sa.Column("consumed_by_lease_id", sa.Text()),
)


def _approval(row: Mapping) -> CredentialApproval:
    return CredentialApproval(
        approval_id=row["approval_id"],
        credential_id=row["credential_id"],
        task_id=row["task_id"],
        owner_uid=row["owner_uid"],
        reason=row["reason"],
        requested_ttl_s=row["requested_ttl_s"],
        status=ApprovalStatus(row["status"]),
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        approvals=tuple(
            ApprovalActor(**item) for item in (row["approvals"] or ())
        ),
        decided_at=row["decided_at"],
        consumed_by_lease_id=row["consumed_by_lease_id"],
    )


def _values(approval: CredentialApproval) -> dict[str, Any]:
    return {
        "approval_id": approval.approval_id,
        "credential_id": approval.credential_id,
        "task_id": approval.task_id,
        "owner_uid": approval.owner_uid,
        "reason": approval.reason,
        "requested_ttl_s": approval.requested_ttl_s,
        "status": approval.status.value,
        "created_at": approval.created_at,
        "expires_at": approval.expires_at,
        "approvals": [
            {
                "uid": actor.uid,
                "role": actor.role,
                "approved_at": actor.approved_at.isoformat(),
            }
            for actor in approval.approvals
        ],
        "decided_at": approval.decided_at,
        "consumed_by_lease_id": approval.consumed_by_lease_id,
    }


class PgApprovalRepo(PgRepoBase):
    async def create(
        self, approval: CredentialApproval, *, session: AsyncSession | None = None
    ) -> None:
        try:
            async with self._scope(session) as current:
                await current.execute(APPROVAL.insert().values(**_values(approval)))
        except IntegrityError as exc:
            raise Conflict(
                f"approval request already exists: {approval.approval_id}"
            ) from exc

    async def get(
        self, approval_id: str, *, session: AsyncSession | None = None
    ) -> CredentialApproval | None:
        async with self._scope(session) as current:
            row = (
                await current.execute(
                    sa.select(APPROVAL).where(
                        APPROVAL.c.approval_id == approval_id
                    )
                )
            ).mappings().first()
            return None if row is None else _approval(dict(row))

    async def by_task(
        self, task_id: str, *, session: AsyncSession | None = None
    ) -> list[CredentialApproval]:
        async with self._scope(session) as current:
            rows = (
                await current.execute(
                    sa.select(APPROVAL)
                    .where(APPROVAL.c.task_id == task_id)
                    .order_by(APPROVAL.c.created_at, APPROVAL.c.approval_id)
                )
            ).mappings().all()
            return [_approval(dict(row)) for row in rows]

    async def save(
        self, approval: CredentialApproval, *, session: AsyncSession | None = None
    ) -> None:
        values = _values(approval)
        insert = pg_insert(APPROVAL).values(**values)
        statement = insert.on_conflict_do_update(
            index_elements=[APPROVAL.c.approval_id],
            set_={
                name: getattr(insert.excluded, name)
                for name in values
                if name != "approval_id"
            },
        )
        async with self._scope(session) as current:
            await current.execute(statement)

    async def sweep_expired(
        self, now: datetime, *, session: AsyncSession | None = None
    ) -> int:
        async with self._scope(session) as current:
            result = await current.execute(
                sa.update(APPROVAL)
                .where(
                    APPROVAL.c.status == ApprovalStatus.PENDING.value,
                    APPROVAL.c.expires_at <= now,
                )
                .values(
                    status=ApprovalStatus.EXPIRED.value,
                    decided_at=now,
                )
            )
            return int(result.rowcount or 0)


__all__ = ["PgApprovalRepo"]