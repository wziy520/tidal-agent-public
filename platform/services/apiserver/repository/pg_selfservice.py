"""PostgreSQL stores for personal access tokens and MCP connector configs.

Tables are owned by ``alembic/versions/0007_selfservice.py``.  PAT rows hold
only SHA-256 hashes; plaintext never reaches this layer.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from tidal.adapters.pg_base import PgRepoBase
from tidal.errors import Conflict, NotFound
from tidal.selfservice import PersonalAccessToken, UserConnectorConfig

_METADATA = sa.MetaData()

PAT = sa.Table(
    "personal_access_token",
    _METADATA,
    sa.Column("id", sa.Text(), primary_key=True),
    sa.Column("owner_uid", sa.Text(), nullable=False),
    sa.Column("name", sa.Text(), nullable=False),
    sa.Column("token_hash", sa.Text(), nullable=False, unique=True),
    sa.Column("scopes", ARRAY(sa.Text()), nullable=False),
    sa.Column("tenant_id", sa.Text(), nullable=False),
    sa.Column("role", sa.Text(), nullable=False),
    sa.Column("expires_at", sa.DateTime(timezone=True)),
    sa.Column("last_used_at", sa.DateTime(timezone=True)),
    sa.Column("revoked", sa.Boolean(), nullable=False),
    sa.Column("revoked_at", sa.DateTime(timezone=True)),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
)

CONNECTOR_CONFIG = sa.Table(
    "user_connector_config",
    _METADATA,
    sa.Column("id", sa.Text(), primary_key=True),
    sa.Column("owner_uid", sa.Text(), nullable=False),
    sa.Column("connector_id", sa.Text(), nullable=False),
    sa.Column("credential_id", sa.Text()),
    sa.Column("allowed_tools", ARRAY(sa.Text()), nullable=False),
    sa.Column("defaults", JSONB(), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    sa.UniqueConstraint(
        "owner_uid", "connector_id", name="uq_user_connector_owner_connector"
    ),
)


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _token(row: Mapping[str, Any]) -> PersonalAccessToken:
    return PersonalAccessToken(
        id=row["id"],
        owner_uid=row["owner_uid"],
        name=row["name"],
        token_hash=row["token_hash"],
        scopes=tuple(row["scopes"] or ()),
        tenant_id=row["tenant_id"],
        role=row["role"],
        expires_at=row["expires_at"],
        last_used_at=row["last_used_at"],
        revoked=bool(row["revoked"]),
        revoked_at=row["revoked_at"],
        created_at=row["created_at"],
    )


def _config(row: Mapping[str, Any]) -> UserConnectorConfig:
    return UserConnectorConfig(
        id=row["id"],
        owner_uid=row["owner_uid"],
        connector_id=row["connector_id"],
        credential_id=row["credential_id"],
        allowed_tools=tuple(row["allowed_tools"] or ()),
        defaults=dict(row["defaults"] or {}),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _token_values(record: PersonalAccessToken) -> dict[str, Any]:
    return {
        "id": record.id,
        "owner_uid": record.owner_uid,
        "name": record.name,
        "token_hash": record.token_hash,
        "scopes": list(record.scopes),
        "tenant_id": record.tenant_id,
        "role": record.role,
        "expires_at": record.expires_at,
        "last_used_at": record.last_used_at,
        "revoked": record.revoked,
        "revoked_at": record.revoked_at,
        "created_at": record.created_at,
    }


def _config_values(config: UserConnectorConfig) -> dict[str, Any]:
    return {
        "id": config.id,
        "owner_uid": config.owner_uid,
        "connector_id": config.connector_id,
        "credential_id": config.credential_id,
        "allowed_tools": list(config.allowed_tools),
        "defaults": dict(config.defaults),
        "created_at": config.created_at,
        "updated_at": config.updated_at or config.created_at,
    }


class PgPatStore(PgRepoBase):
    async def create(self, record: PersonalAccessToken) -> None:
        try:
            async with self._scope(None) as session:
                await session.execute(pg_insert(PAT).values(**_token_values(record)))
        except IntegrityError as exc:
            raise Conflict("personal access token already exists") from exc

    async def get(self, pat_id: str) -> PersonalAccessToken | None:
        async with self._scope(None) as session:
            row = (
                await session.execute(sa.select(PAT).where(PAT.c.id == pat_id))
            ).mappings().one_or_none()
        return _token(row) if row is not None else None

    async def get_by_hash(self, token_hash: str) -> PersonalAccessToken | None:
        async with self._scope(None) as session:
            row = (
                await session.execute(
                    sa.select(PAT).where(PAT.c.token_hash == token_hash)
                )
            ).mappings().one_or_none()
        return _token(row) if row is not None else None

    async def list_by_owner(self, owner_uid: str) -> list[PersonalAccessToken]:
        async with self._scope(None) as session:
            rows = (
                await session.execute(
                    sa.select(PAT)
                    .where(PAT.c.owner_uid == owner_uid)
                    .order_by(PAT.c.created_at.desc(), PAT.c.id)
                )
            ).mappings().all()
        return [_token(row) for row in rows]

    async def save(self, record: PersonalAccessToken) -> None:
        values = _token_values(record)
        values.pop("id")
        async with self._scope(None) as session:
            result = await session.execute(
                sa.update(PAT).where(PAT.c.id == record.id).values(**values)
            )
            if result.rowcount == 0:
                raise NotFound("personal access token not found")

    async def revoke(
        self, pat_id: str, *, owner_uid: str | None, now: datetime
    ) -> PersonalAccessToken | None:
        async with self._scope(None) as session:
            statement = (
                sa.update(PAT)
                .where(PAT.c.id == pat_id)
                .values(revoked=True, revoked_at=now)
            )
            if owner_uid is not None:
                statement = statement.where(PAT.c.owner_uid == owner_uid)
            result = await session.execute(statement.returning(PAT.c.id))
            if result.scalar_one_or_none() is None:
                return None
            row = (
                await session.execute(sa.select(PAT).where(PAT.c.id == pat_id))
            ).mappings().one()
        return _token(row)

    async def revoke_prefix(
        self, owner_uid: str, *, reason: str, now: datetime
    ) -> int:
        del reason
        async with self._scope(None) as session:
            result = await session.execute(
                sa.update(PAT)
                .where(PAT.c.owner_uid == owner_uid, PAT.c.revoked.is_(False))
                .values(revoked=True, revoked_at=now)
                .returning(PAT.c.id)
            )
            return len(result.scalars().all())


class PgMcpConfigStore(PgRepoBase):
    async def save(self, config: UserConnectorConfig) -> None:
        values = _config_values(config)
        try:
            async with self._scope(None) as session:
                exists = (
                    await session.execute(
                        sa.select(CONNECTOR_CONFIG.c.id).where(
                            CONNECTOR_CONFIG.c.id == config.id
                        )
                    )
                ).scalar_one_or_none()
                if exists is None:
                    await session.execute(
                        pg_insert(CONNECTOR_CONFIG).values(**values)
                    )
                else:
                    update_values = dict(values)
                    update_values.pop("id")
                    await session.execute(
                        sa.update(CONNECTOR_CONFIG)
                        .where(CONNECTOR_CONFIG.c.id == config.id)
                        .values(**update_values)
                    )
        except IntegrityError as exc:
            raise Conflict(
                f"connector {config.connector_id!r} is already configured"
            ) from exc

    async def get(self, config_id: str) -> UserConnectorConfig | None:
        async with self._scope(None) as session:
            row = (
                await session.execute(
                    sa.select(CONNECTOR_CONFIG).where(
                        CONNECTOR_CONFIG.c.id == config_id
                    )
                )
            ).mappings().one_or_none()
        return _config(row) if row is not None else None

    async def get_by_connector(
        self, owner_uid: str, connector_id: str
    ) -> UserConnectorConfig | None:
        async with self._scope(None) as session:
            row = (
                await session.execute(
                    sa.select(CONNECTOR_CONFIG).where(
                        CONNECTOR_CONFIG.c.owner_uid == owner_uid,
                        CONNECTOR_CONFIG.c.connector_id == connector_id,
                    )
                )
            ).mappings().one_or_none()
        return _config(row) if row is not None else None

    async def list_by_owner(self, owner_uid: str) -> list[UserConnectorConfig]:
        async with self._scope(None) as session:
            rows = (
                await session.execute(
                    sa.select(CONNECTOR_CONFIG)
                    .where(CONNECTOR_CONFIG.c.owner_uid == owner_uid)
                    .order_by(CONNECTOR_CONFIG.c.created_at.desc(), CONNECTOR_CONFIG.c.id)
                )
            ).mappings().all()
        return [_config(row) for row in rows]

    async def delete(self, config_id: str) -> None:
        async with self._scope(None) as session:
            await session.execute(
                sa.delete(CONNECTOR_CONFIG).where(CONNECTOR_CONFIG.c.id == config_id)
            )


__all__ = ["PgMcpConfigStore", "PgPatStore"]