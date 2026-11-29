"""PostgreSQL WORM object store (E2-T9).

Object-Lock semantics are emulated by an append-only table plus a database
trigger that rejects UPDATE/DELETE.  Content-addressed duplicates are idempotent
only when the bytes match; any overwrite attempt raises :class:`WormViolation`.
This keeps anchors durable and multi-replica readable across restarts even
before the S3 Object-Lock bucket is wired into the same deployment.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from tidal.adapters.pg_base import PgRepoBase


def _errors():
    """Lazy import avoids a service<->adapter import cycle (audit P3-6)."""

    from services.apiserver.audit_anchor import AnchorValidationError, WormViolation

    return AnchorValidationError, WormViolation

_METADATA = sa.MetaData()
WORM_OBJECT = sa.Table(
    "worm_object",
    _METADATA,
    sa.Column("key", sa.Text(), primary_key=True),
    sa.Column("body", sa.LargeBinary(), nullable=False),
    sa.Column("sha256", sa.Text(), nullable=False),
    sa.Column("retain_until", sa.DateTime(timezone=True), nullable=False),
    sa.Column(
        "lock_mode", sa.Text(), nullable=False, server_default=sa.text("'COMPLIANCE'")
    ),
    sa.Column("metadata", JSONB(), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
)


class PgWormStore(PgRepoBase):
    """Durable, immutable anchor/object store with fail-closed semantics."""

    async def put_immutable(
        self,
        key: str,
        body: bytes,
        *,
        retain_until: datetime,
        metadata: Mapping[str, str],
        session: AsyncSession | None = None,
    ) -> str:
        if retain_until.tzinfo is None:
            raise _errors()[0]("retain_until must be timezone-aware")
        digest = hashlib.sha256(body).hexdigest()
        values = {
            "key": key,
            "body": body,
            "sha256": digest,
            "retain_until": retain_until,
            "lock_mode": "COMPLIANCE",
            "metadata": dict(metadata),
            "created_at": datetime.now(UTC),
        }
        statement = (
            pg_insert(WORM_OBJECT)
            .values(**values)
            .on_conflict_do_nothing(index_elements=[WORM_OBJECT.c.key])
        )
        async with self._scope(session) as current:
            result = await current.execute(statement)
            if result.rowcount:
                return digest
            existing = (
                await current.execute(
                    sa.select(WORM_OBJECT.c.body).where(WORM_OBJECT.c.key == key)
                )
            ).scalar_one_or_none()
        if existing is not None and bytes(existing) == body:
            return digest
        raise _errors()[1](f"WORM object {key!r} cannot be overwritten")

    async def get(
        self, key: str, *, session: AsyncSession | None = None
    ) -> bytes | None:
        async with self._scope(session) as current:
            row = (
                await current.execute(
                    sa.select(WORM_OBJECT.c.body).where(WORM_OBJECT.c.key == key)
                )
            ).scalar_one_or_none()
            return None if row is None else bytes(row)

    async def exists(self, key: str, *, session: AsyncSession | None = None) -> bool:
        async with self._scope(session) as current:
            count = await current.scalar(
                sa.select(sa.func.count())
                .select_from(WORM_OBJECT)
                .where(WORM_OBJECT.c.key == key)
            )
            return bool(count)

    async def delete(self, key: str) -> None:
        raise _errors()[1](f"WORM object {key!r} cannot be deleted")


__all__ = ["PgWormStore"]