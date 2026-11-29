"""PostgreSQL multi-repo changeset repository (E4).

Tables ``distribution_plan`` and ``changeset`` are created by
``alembic/versions/0005_changesets.py``.  Optimistic locking is preserved: an
update whose ``updated_at`` moves backwards is rejected with ``Conflict``
exactly like the in-memory store.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from tidal.adapters.pg_base import PgRepoBase
from tidal.changeset import (
    Changeset,
    ChangesetState,
    ChangesetTarget,
    DistributionPlan,
    PlanState,
)
from tidal.errors import Conflict

_METADATA = sa.MetaData()

PLAN = sa.Table(
    "distribution_plan",
    _METADATA,
    sa.Column("plan_id", sa.Text(), primary_key=True),
    sa.Column("task_id", sa.Text(), nullable=False),
    sa.Column("owner_uid", sa.Text(), nullable=False),
    sa.Column("targets", JSONB(), nullable=False),
    sa.Column("state", sa.Text(), nullable=False),
    sa.Column("rate_limit_per_host", sa.Integer(), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)

CHANGESET = sa.Table(
    "changeset",
    _METADATA,
    sa.Column("changeset_id", sa.Text(), primary_key=True),
    sa.Column("plan_id", sa.Text(), nullable=False),
    sa.Column("repo", sa.Text(), nullable=False),
    sa.Column("base_branch", sa.Text(), nullable=False),
    sa.Column("head_branch", sa.Text(), nullable=False),
    sa.Column("commit_sha", sa.Text()),
    sa.Column("pr_url", sa.Text()),
    sa.Column("state", sa.Text(), nullable=False),
    sa.Column("attempts", sa.Integer(), nullable=False),
    sa.Column("error", sa.Text()),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)


def _plan(row: Mapping) -> DistributionPlan:
    targets = tuple(ChangesetTarget.model_validate(item) for item in row["targets"] or ())
    return DistributionPlan(
        plan_id=row["plan_id"],
        task_id=row["task_id"],
        owner_uid=row["owner_uid"],
        targets=targets,
        state=PlanState(row["state"]),
        rate_limit_per_host=row["rate_limit_per_host"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _changeset(row: Mapping) -> Changeset:
    return Changeset(
        changeset_id=row["changeset_id"],
        plan_id=row["plan_id"],
        repo=row["repo"],
        base_branch=row["base_branch"],
        head_branch=row["head_branch"],
        commit_sha=row["commit_sha"],
        pr_url=row["pr_url"],
        state=ChangesetState(row["state"]),
        attempts=row["attempts"],
        error=row["error"],
        updated_at=row["updated_at"],
    )


def _plan_values(plan: DistributionPlan) -> dict[str, Any]:
    return {
        "plan_id": plan.plan_id,
        "task_id": plan.task_id,
        "owner_uid": plan.owner_uid,
        "targets": [target.model_dump(mode="json") for target in plan.targets],
        "state": plan.state.value,
        "rate_limit_per_host": plan.rate_limit_per_host,
        "created_at": plan.created_at,
        "updated_at": plan.updated_at,
    }


def _changeset_values(changeset: Changeset) -> dict[str, Any]:
    return {
        "changeset_id": changeset.changeset_id,
        "plan_id": changeset.plan_id,
        "repo": changeset.repo,
        "base_branch": changeset.base_branch,
        "head_branch": changeset.head_branch,
        "commit_sha": changeset.commit_sha,
        "pr_url": changeset.pr_url,
        "state": changeset.state.value,
        "attempts": changeset.attempts,
        "error": changeset.error,
        "updated_at": changeset.updated_at,
    }


class PgChangesetStore(PgRepoBase):
    async def save_plan(
        self, plan: DistributionPlan, *, session: AsyncSession | None = None
    ) -> None:
        values = _plan_values(plan)
        statement = pg_insert(PLAN).values(**values)
        statement = statement.on_conflict_do_update(
            index_elements=[PLAN.c.plan_id],
            set_={
                name: getattr(statement.excluded, name)
                for name in values
                if name not in {"plan_id", "created_at"}
            },
            where=PLAN.c.updated_at < statement.excluded.updated_at,
        ).returning(PLAN.c.plan_id)
        async with self._scope(session) as s:
            if await s.scalar(statement) is None:
                raise Conflict(f"stale plan update for {plan.plan_id}")

    async def get_plan(
        self, plan_id: str, *, session: AsyncSession | None = None
    ) -> DistributionPlan | None:
        async with self._scope(session) as s:
            row = await _get(s, PLAN, plan_id=plan_id)
            return None if row is None else _plan(row)

    async def plans_by_task(
        self, task_id: str, *, session: AsyncSession | None = None
    ) -> list[DistributionPlan]:
        async with self._scope(session) as s:
            rows = (
                await s.execute(
                    sa.select(PLAN)
                    .where(PLAN.c.task_id == task_id)
                    .order_by(PLAN.c.created_at, PLAN.c.plan_id)
                )
            ).mappings().all()
            return [_plan(row) for row in rows]

    async def save_changeset(
        self, changeset: Changeset, *, session: AsyncSession | None = None
    ) -> None:
        values = _changeset_values(changeset)
        statement = pg_insert(CHANGESET).values(**values)
        statement = statement.on_conflict_do_update(
            index_elements=[CHANGESET.c.changeset_id],
            set_={
                name: getattr(statement.excluded, name)
                for name in values
                if name != "changeset_id"
            },
            where=CHANGESET.c.updated_at < statement.excluded.updated_at,
        ).returning(CHANGESET.c.changeset_id)
        async with self._scope(session) as s:
            if await s.scalar(statement) is None:
                raise Conflict(f"stale changeset update for {changeset.changeset_id}")

    async def changesets(
        self, plan_id: str, *, session: AsyncSession | None = None
    ) -> list[Changeset]:
        async with self._scope(session) as s:
            rows = (
                await s.execute(
                    sa.select(CHANGESET)
                    .where(CHANGESET.c.plan_id == plan_id)
                    .order_by(CHANGESET.c.repo, CHANGESET.c.changeset_id)
                )
            ).mappings().all()
            return [_changeset(row) for row in rows]

    async def by_state(
        self, state: ChangesetState, *, session: AsyncSession | None = None
    ) -> list[Changeset]:
        async with self._scope(session) as s:
            rows = (
                await s.execute(
                    sa.select(CHANGESET).where(CHANGESET.c.state == state.value)
                )
            ).mappings().all()
            return [_changeset(row) for row in rows]

    async def get_changeset(
        self, changeset_id: str, *, session: AsyncSession | None = None
    ) -> Changeset | None:
        async with self._scope(session) as s:
            row = await _get(s, CHANGESET, changeset_id=changeset_id)
            return None if row is None else _changeset(row)


async def _get(session: AsyncSession, table: sa.Table, **keys: str) -> dict | None:
    statement = sa.select(table).where(
        *(table.c[name] == value for name, value in keys.items())
    )
    row = (await session.execute(statement)).mappings().first()
    return None if row is None else dict(row)


__all__ = ["PgChangesetStore"]