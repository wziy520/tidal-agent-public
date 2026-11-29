"""PostgreSQL organisation directory and quota repository (E1).

Mirrors the in-memory :class:`~tidal.adapters.memory_org.MemoryOrgDirectory`
contract; tables are owned by ``alembic/versions/0002_org_abac.py``.  Every
write is an upsert, so lifecycle replays are idempotent.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from tidal.adapters.pg_base import PgRepoBase
from tidal.org import (
    Clearance,
    DataLevel,
    Membership,
    OrgKind,
    OrgUnit,
    ProjectGrant,
)
from tidal.quota_tree import OrgQuota

_METADATA = sa.MetaData()

ORG_UNIT = sa.Table(
    "org_unit",
    _METADATA,
    sa.Column("id", sa.Text(), primary_key=True),
    sa.Column("parent_id", sa.Text()),
    sa.Column("kind", sa.Text(), nullable=False),
    sa.Column("name", sa.Text(), nullable=False),
    sa.Column("path", sa.Text(), nullable=False, unique=True),
    sa.Column("cost_center", sa.Text()),
    sa.Column("data_domain", sa.Text()),
    sa.Column("sovereignty_profile", sa.Text()),
    sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'active'")),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)

MEMBERSHIP = sa.Table(
    "membership",
    _METADATA,
    sa.Column("uid", sa.Text(), primary_key=True),
    sa.Column("org_unit_id", sa.Text(), nullable=False),
    sa.Column("title", sa.Text(), nullable=False, server_default=sa.text("''")),
    sa.Column(
        "employment_type",
        sa.Text(),
        nullable=False,
        server_default=sa.text("'full_time'"),
    ),
    sa.Column("valid_from", sa.DateTime(timezone=True), nullable=False),
    sa.Column("valid_to", sa.DateTime(timezone=True)),
    sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'active'")),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)

PROJECT_GRANT = sa.Table(
    "project_grant",
    _METADATA,
    sa.Column("uid", sa.Text(), primary_key=True),
    sa.Column("project_id", sa.Text(), primary_key=True),
    sa.Column("role", sa.Text(), nullable=False, server_default=sa.text("'viewer'")),
    sa.Column(
        "data_levels",
        ARRAY(sa.Text()),
        nullable=False,
        server_default=sa.text("'{L2}'::text[]"),
    ),
    sa.Column(
        "need_to_know", sa.Boolean(), nullable=False, server_default=sa.text("false")
    ),
    sa.Column("sponsor", sa.Text(), nullable=False),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)

CLEARANCE = sa.Table(
    "clearance",
    _METADATA,
    sa.Column("uid", sa.Text(), primary_key=True),
    sa.Column("scope", sa.Text(), primary_key=True),
    sa.Column("level", sa.Text(), nullable=False),
    sa.Column("basis", sa.Text(), nullable=False),
    sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)

ORG_QUOTA = sa.Table(
    "org_quota",
    _METADATA,
    sa.Column("org_unit_id", sa.Text(), primary_key=True),
    sa.Column("parent_id", sa.Text()),
    sa.Column("max_concurrent", sa.Integer()),
    sa.Column("daily_cpu_hours", sa.Double()),
    sa.Column("daily_tokens", sa.BigInteger()),
    sa.Column("weight", sa.Double(), nullable=False, server_default=sa.text("1.0")),
    sa.Column(
        "borrow_limit", sa.Double(), nullable=False, server_default=sa.text("0.0")
    ),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)


def _now(clock: Callable[[], datetime] | None) -> datetime:
    value = (clock or (lambda: datetime.now(UTC)))()
    return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _unit(row: Mapping) -> OrgUnit:
    return OrgUnit(
        id=row["id"],
        parent_id=row["parent_id"],
        kind=OrgKind(row["kind"]),
        name=row["name"],
        path=row["path"],
        cost_center=row["cost_center"],
        data_domain=row["data_domain"],
        sovereignty_profile=row["sovereignty_profile"],
        status=row["status"],
    )


def _membership(row: Mapping) -> Membership:
    return Membership(
        uid=row["uid"],
        org_unit_id=row["org_unit_id"],
        title=row["title"],
        employment_type=row["employment_type"],
        valid_from=row["valid_from"],
        valid_to=row["valid_to"],
        status=row["status"],
    )


def _grant(row: Mapping) -> ProjectGrant:
    return ProjectGrant(
        uid=row["uid"],
        project_id=row["project_id"],
        role=row["role"],
        data_levels=frozenset(DataLevel(level) for level in row["data_levels"] or ()),
        need_to_know=row["need_to_know"],
        sponsor=row["sponsor"],
        expires_at=row["expires_at"],
    )


def _clearance(row: Mapping) -> Clearance:
    return Clearance(
        uid=row["uid"],
        level=DataLevel(row["level"]),
        scope=row["scope"],
        basis=row["basis"],
        reviewed_at=row["reviewed_at"],
        expires_at=row["expires_at"],
    )


def _quota(row: Mapping) -> OrgQuota:
    return OrgQuota(
        org_unit_id=row["org_unit_id"],
        parent_id=row["parent_id"],
        max_concurrent=row["max_concurrent"],
        daily_cpu_hours=row["daily_cpu_hours"],
        daily_tokens=row["daily_tokens"],
        weight=row["weight"],
        borrow_limit=row["borrow_limit"],
    )


async def _upsert(session: AsyncSession, table: sa.Table, values: dict) -> None:
    insert_stmt = pg_insert(table).values(**values)
    updates = {
        name: getattr(insert_stmt.excluded, name)
        for name in values
        if name not in {"id", "uid", "org_unit_id", "project_id", "scope", "created_at"}
    }
    if updates:
        key_columns = [
            column
            for column in table.primary_key.columns
            if column.name in values
        ]
        insert_stmt = insert_stmt.on_conflict_do_update(
            index_elements=key_columns, set_=updates
        )
    else:
        insert_stmt = insert_stmt.on_conflict_do_nothing(
            index_elements=[column for column in table.primary_key.columns]
        )
    await session.execute(insert_stmt)


class PgOrgDirectory(PgRepoBase):
    """Org units, memberships, grants, clearances and quota nodes."""

    def __init__(self, session_factory, *, clock: Callable[[], datetime] | None = None) -> None:
        super().__init__(session_factory)
        self._clock = clock

    # --- OrgUnitRepo ------------------------------------------------------
    async def get(self, unit_id: str, *, session: AsyncSession | None = None):
        async with self._scope(session) as s:
            row = await _get(s, ORG_UNIT, id=unit_id)
            return None if row is None else _unit(row)

    async def by_path(self, path: str, *, session: AsyncSession | None = None):
        async with self._scope(session) as s:
            row = (
                await s.execute(sa.select(ORG_UNIT).where(ORG_UNIT.c.path == path))
            ).mappings().first()
            return None if row is None else _unit(dict(row))

    async def children(self, parent_id: str, *, session: AsyncSession | None = None):
        async with self._scope(session) as s:
            rows = (
                await s.execute(
                    sa.select(ORG_UNIT)
                    .where(ORG_UNIT.c.parent_id == parent_id)
                    .order_by(ORG_UNIT.c.path)
                )
            ).mappings().all()
            return [_unit(row) for row in rows]

    async def save(self, unit: OrgUnit, *, session: AsyncSession | None = None) -> None:
        now = _now(self._clock)
        async with self._scope(session) as s:
            existing = await _get(s, ORG_UNIT, id=unit.id)
            await _upsert(
                s,
                ORG_UNIT,
                {
                    "id": unit.id,
                    "parent_id": unit.parent_id,
                    "kind": unit.kind.value,
                    "name": unit.name,
                    "path": unit.path,
                    "cost_center": unit.cost_center,
                    "data_domain": unit.data_domain,
                    "sovereignty_profile": unit.sovereignty_profile,
                    "status": unit.status,
                    "created_at": existing["created_at"] if existing is not None else now,
                    "updated_at": now,
                },
            )

    async def list_units(self, *, session: AsyncSession | None = None) -> list[OrgUnit]:
        async with self._scope(session) as s:
            rows = (
                await s.execute(sa.select(ORG_UNIT).order_by(ORG_UNIT.c.path))
            ).mappings().all()
            return [_unit(row) for row in rows]

    # --- MembershipRepo ---------------------------------------------------
    async def by_uid(self, uid: str, *, session: AsyncSession | None = None):
        async with self._scope(session) as s:
            row = await _get(s, MEMBERSHIP, uid=uid)
            return None if row is None else _membership(row)

    async def list_by_org(self, org_unit_id: str, *, session: AsyncSession | None = None):
        async with self._scope(session) as s:
            rows = (
                await s.execute(
                    sa.select(MEMBERSHIP).where(
                        MEMBERSHIP.c.org_unit_id == org_unit_id
                    )
                )
            ).mappings().all()
            return [_membership(row) for row in rows]

    async def save_membership(
        self, membership: Membership, *, session: AsyncSession | None = None
    ) -> None:
        async with self._scope(session) as s:
            await _upsert(
                s,
                MEMBERSHIP,
                {
                    "uid": membership.uid,
                    "org_unit_id": membership.org_unit_id,
                    "title": membership.title,
                    "employment_type": membership.employment_type,
                    "valid_from": membership.valid_from,
                    "valid_to": membership.valid_to,
                    "status": membership.status,
                    "updated_at": _now(self._clock),
                },
            )

    async def list_memberships(
        self, *, session: AsyncSession | None = None
    ) -> list[Membership]:
        async with self._scope(session) as s:
            rows = (
                await s.execute(sa.select(MEMBERSHIP).order_by(MEMBERSHIP.c.uid))
            ).mappings().all()
            return [_membership(row) for row in rows]

    # --- ProjectGrantRepo -------------------------------------------------
    async def active_grants(
        self, uid: str, now: datetime, *, session: AsyncSession | None = None
    ) -> list[ProjectGrant]:
        async with self._scope(session) as s:
            rows = (
                await s.execute(
                    sa.select(PROJECT_GRANT)
                    .where(
                        PROJECT_GRANT.c.uid == uid,
                        PROJECT_GRANT.c.expires_at > now,
                    )
                    .order_by(PROJECT_GRANT.c.project_id)
                )
            ).mappings().all()
            return [_grant(row) for row in rows]

    async def list_grants(
        self, uid: str, *, session: AsyncSession | None = None
    ) -> list[ProjectGrant]:
        async with self._scope(session) as s:
            rows = (
                await s.execute(
                    sa.select(PROJECT_GRANT)
                    .where(PROJECT_GRANT.c.uid == uid)
                    .order_by(PROJECT_GRANT.c.project_id)
                )
            ).mappings().all()
            return [_grant(row) for row in rows]

    async def save_grant(
        self, grant: ProjectGrant, *, session: AsyncSession | None = None
    ) -> None:
        async with self._scope(session) as s:
            await _upsert(
                s,
                PROJECT_GRANT,
                {
                    "uid": grant.uid,
                    "project_id": grant.project_id,
                    "role": grant.role,
                    "data_levels": sorted(level.value for level in grant.data_levels),
                    "need_to_know": grant.need_to_know,
                    "sponsor": grant.sponsor,
                    "expires_at": grant.expires_at,
                    "updated_at": _now(self._clock),
                },
            )

    async def revoke_grants(
        self,
        uid: str,
        keep_projects: frozenset[str],
        actor: str,
        *,
        session: AsyncSession | None = None,
    ) -> int:
        del actor
        statement = sa.delete(PROJECT_GRANT).where(PROJECT_GRANT.c.uid == uid)
        if keep_projects:
            statement = statement.where(
                PROJECT_GRANT.c.project_id.not_in(sorted(keep_projects))
            )
        async with self._scope(session) as s:
            result = await s.execute(statement)
            return int(result.rowcount or 0)

    async def revoke(
        self,
        uid: str,
        project_id: str,
        actor: str,
        *,
        session: AsyncSession | None = None,
    ) -> None:
        del actor
        async with self._scope(session) as s:
            await s.execute(
                sa.delete(PROJECT_GRANT).where(
                    PROJECT_GRANT.c.uid == uid,
                    PROJECT_GRANT.c.project_id == project_id,
                )
            )

    # --- ClearanceRepo ----------------------------------------------------
    async def active_clearances(
        self, uid: str, now: datetime, *, session: AsyncSession | None = None
    ) -> list[Clearance]:
        async with self._scope(session) as s:
            rows = (
                await s.execute(
                    sa.select(CLEARANCE)
                    .where(CLEARANCE.c.uid == uid, CLEARANCE.c.expires_at > now)
                    .order_by(CLEARANCE.c.scope, CLEARANCE.c.level)
                )
            ).mappings().all()
            return [_clearance(row) for row in rows]

    async def list_clearances(
        self, uid: str, *, session: AsyncSession | None = None
    ) -> list[Clearance]:
        async with self._scope(session) as s:
            rows = (
                await s.execute(
                    sa.select(CLEARANCE)
                    .where(CLEARANCE.c.uid == uid)
                    .order_by(CLEARANCE.c.scope, CLEARANCE.c.level)
                )
            ).mappings().all()
            return [_clearance(row) for row in rows]

    async def save_clearance(
        self, clearance: Clearance, *, session: AsyncSession | None = None
    ) -> None:
        async with self._scope(session) as s:
            await _upsert(
                s,
                CLEARANCE,
                {
                    "uid": clearance.uid,
                    "scope": clearance.scope,
                    "level": clearance.level.value,
                    "basis": clearance.basis,
                    "reviewed_at": clearance.reviewed_at,
                    "expires_at": clearance.expires_at,
                    "updated_at": _now(self._clock),
                },
            )

    async def revoke_prefix_memberships(
        self, uid: str, *, session: AsyncSession | None = None
    ) -> None:
        async with self._scope(session) as s:
            for table in (MEMBERSHIP, PROJECT_GRANT, CLEARANCE):
                await s.execute(sa.delete(table).where(table.c.uid == uid))

    # --- quota tree -------------------------------------------------------
    async def save_quota(
        self, quota: OrgQuota, *, session: AsyncSession | None = None
    ) -> None:
        async with self._scope(session) as s:
            await _upsert(
                s,
                ORG_QUOTA,
                {
                    "org_unit_id": quota.org_unit_id,
                    "parent_id": quota.parent_id,
                    "max_concurrent": quota.max_concurrent,
                    "daily_cpu_hours": quota.daily_cpu_hours,
                    "daily_tokens": quota.daily_tokens,
                    "weight": quota.weight,
                    "borrow_limit": quota.borrow_limit,
                    "updated_at": _now(self._clock),
                },
            )

    async def list_quotas(
        self, *, session: AsyncSession | None = None
    ) -> list[OrgQuota]:
        async with self._scope(session) as s:
            rows = (
                await s.execute(sa.select(ORG_QUOTA).order_by(ORG_QUOTA.c.org_unit_id))
            ).mappings().all()
            return [_quota(row) for row in rows]

    async def get_quota(
        self, org_unit_id: str, *, session: AsyncSession | None = None
    ) -> OrgQuota | None:
        async with self._scope(session) as s:
            row = await _get(s, ORG_QUOTA, org_unit_id=org_unit_id)
            return None if row is None else _quota(row)


async def _get(session: AsyncSession, table: sa.Table, **keys: str) -> dict | None:
    statement = sa.select(table).where(
        *(table.c[name] == value for name, value in keys.items())
    )
    row = (await session.execute(statement)).mappings().first()
    return None if row is None else dict(row)


__all__ = ["PgOrgDirectory"]