"""PostgreSQL task-approval repository (workflow approval gates).

The sandboxed DAG suspends at ``approval_gate``; every replica must observe the
same signatures, so the record lives in PG (not a pod-local file).  The runner
relays the sandbox's get/upsert calls and the API server signs them; both use
this adapter.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from tidal.adapters.pg_base import PgRepoBase
from tidal.errors import Conflict
from tidal.task_approval import TaskApproval, merge_approval

_METADATA = sa.MetaData()
TASK_APPROVAL = sa.Table(
    "task_approvals",
    _METADATA,
    sa.Column("approval_id", sa.Text(), primary_key=True),
    sa.Column("task_id", sa.Text(), nullable=False),
    sa.Column("tenant_id", sa.Text(), nullable=False),
    sa.Column("owner_uid", sa.Text(), nullable=False),
    sa.Column("action", sa.Text(), nullable=False, server_default=""),
    sa.Column("args_hash", sa.Text(), nullable=False, server_default=""),
    sa.Column("approvers", JSONB(), nullable=False),
    sa.Column("approved_by", JSONB(), nullable=False),
    sa.Column("required", sa.Integer(), nullable=False),
    sa.Column("state", sa.Text(), nullable=False),
    sa.Column("policy", sa.Text(), nullable=False, server_default=""),
    sa.Column("note", sa.Text(), nullable=False, server_default=""),
    sa.Column("token", sa.Text(), nullable=False, server_default=""),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
)
sa.Index("idx_task_approvals_task", TASK_APPROVAL.c.task_id)


def _record(row: Mapping[str, Any]) -> TaskApproval:
    return TaskApproval(
        approval_id=row["approval_id"],
        task_id=row["task_id"],
        tenant_id=row["tenant_id"],
        owner_uid=row["owner_uid"],
        action=row["action"],
        args_hash=row["args_hash"],
        approvers=tuple(str(uid) for uid in (row["approvers"] or ())),
        approved_by=tuple(str(uid) for uid in (row["approved_by"] or ())),
        required=int(row["required"]),
        state=row["state"],
        policy=row["policy"],
        note=row["note"],
        token=row["token"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
    )


def _values(record: TaskApproval) -> dict[str, Any]:
    return {
        "approval_id": record.approval_id,
        "task_id": record.task_id,
        "tenant_id": record.tenant_id,
        "owner_uid": record.owner_uid,
        "action": record.action,
        "args_hash": record.args_hash,
        "approvers": list(record.approvers),
        "approved_by": list(record.approved_by),
        "required": record.required,
        "state": record.state,
        "policy": record.policy,
        "note": record.note,
        "token": record.token,
        "created_at": record.created_at,
        "expires_at": record.expires_at,
    }


class PgTaskApprovalStore(PgRepoBase):
    async def get(
        self, approval_id: str, *, session: AsyncSession | None = None
    ) -> TaskApproval | None:
        async with self._scope(session) as current:
            row = (
                await current.execute(
                    sa.select(TASK_APPROVAL).where(
                        TASK_APPROVAL.c.approval_id == approval_id
                    )
                )
            ).mappings().first()
            return None if row is None else _record(dict(row))

    async def list_for_task(
        self, task_id: str, *, session: AsyncSession | None = None
    ) -> list[TaskApproval]:
        async with self._scope(session) as current:
            rows = (
                await current.execute(
                    sa.select(TASK_APPROVAL)
                    .where(TASK_APPROVAL.c.task_id == task_id)
                    .order_by(
                        TASK_APPROVAL.c.created_at, TASK_APPROVAL.c.approval_id
                    )
                )
            ).mappings().all()
            return [_record(dict(row)) for row in rows]

    async def upsert(
        self, record: TaskApproval, *, session: AsyncSession | None = None
    ) -> TaskApproval:
        """Insert or refresh a gate without losing collected signatures.

        The row is locked (``SELECT ... FOR UPDATE``) before the read-merge-
        write so a concurrent signer and a sandbox re-dispatch cannot clobber
        each other.  Same-generation records merge ``approved_by``; a new
        ``args_hash`` replaces the previous generation entirely.
        """

        async with self._scope(session) as current:
            row = await self._locked_row(current, record.approval_id)
            if row is None:
                insert = (
                    pg_insert(TASK_APPROVAL)
                    .values(**_values(record))
                    .on_conflict_do_nothing(
                        index_elements=[TASK_APPROVAL.c.approval_id]
                    )
                )
                inserted = await current.execute(insert)
                if inserted.rowcount == 1:
                    return record
                # A concurrent writer inserted first: lock and merge with it.
                row = await self._locked_row(current, record.approval_id)
                if row is None:  # pragma: no cover - delete race is not a flow
                    raise Conflict(
                        f"approval {record.approval_id!r} disappeared during upsert"
                    )
            existing = _record(dict(row))
            merged = merge_approval(existing, record)
            if merged == existing:
                return existing
            values = _values(merged)
            values.pop("approval_id")
            await current.execute(
                sa.update(TASK_APPROVAL)
                .where(TASK_APPROVAL.c.approval_id == merged.approval_id)
                .values(**values)
            )
            return merged

    async def compare_and_swap(
        self,
        record: TaskApproval,
        *,
        expected: TaskApproval,
        session: AsyncSession | None = None,
    ) -> TaskApproval | None:
        """Optimistic lock over ``approved_by``/``state``/``args_hash``.

        No schema change is needed: the fields a signer can mutate are the
        version token.  ``None`` means the record changed since ``expected``
        was read; the caller reloads and re-applies the signature.
        """

        values = _values(record)
        values.pop("approval_id")
        expected_signatures = sa.cast(
            sa.literal(json.dumps(list(expected.approved_by))), JSONB
        )
        statement = (
            sa.update(TASK_APPROVAL)
            .where(
                TASK_APPROVAL.c.approval_id == record.approval_id,
                TASK_APPROVAL.c.args_hash == expected.args_hash,
                TASK_APPROVAL.c.state == expected.state,
                TASK_APPROVAL.c.approved_by == expected_signatures,
            )
            .values(**values)
        )
        async with self._scope(session) as current:
            result = await current.execute(statement)
            return record if result.rowcount == 1 else None

    @staticmethod
    async def _locked_row(
        current: AsyncSession, approval_id: str
    ) -> Mapping[str, Any] | None:
        return (
            await current.execute(
                sa.select(TASK_APPROVAL)
                .where(TASK_APPROVAL.c.approval_id == approval_id)
                .with_for_update()
            )
        ).mappings().first()


__all__ = ["PgTaskApprovalStore", "TASK_APPROVAL"]