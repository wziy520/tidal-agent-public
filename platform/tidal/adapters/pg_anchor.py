"""PostgreSQL audit-anchor repository (E2).

Table ``audit_anchor`` is created by ``alembic/versions/0003_sovereignty.py``;
the WORM copy remains the authoritative evidence.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tidal.adapters.pg_base import PgRepoBase

if TYPE_CHECKING:  # pragma: no cover - typing only
    from services.apiserver.audit_anchor import AuditAnchor

_METADATA = sa.MetaData()
ANCHOR = sa.Table(
    "audit_anchor",
    _METADATA,
    sa.Column("anchor_id", sa.Text(), primary_key=True),
    sa.Column("day", sa.Date(), nullable=False),
    sa.Column("start_entry_id", sa.Text(), nullable=False),
    sa.Column("end_entry_id", sa.Text(), nullable=False),
    sa.Column("count", sa.Integer(), nullable=False),
    sa.Column("prev_root", sa.Text(), nullable=False),
    sa.Column("root", sa.Text(), nullable=False, unique=True),
    sa.Column("signature", sa.Text(), nullable=False),
    sa.Column("key_ref", sa.Text(), nullable=False),
    sa.Column("signer_id", sa.Text(), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("deleted_payloads", JSONB(), nullable=False),
)


def _anchor(row: Mapping) -> AuditAnchor:
    # Imported lazily: the service module imports this adapter at module load,
    # so a top-level import here created a circular-import failure.
    from services.apiserver.audit_anchor import AuditAnchor

    return AuditAnchor(
        anchor_id=row["anchor_id"],
        day=row["day"],
        start_entry_id=row["start_entry_id"],
        end_entry_id=row["end_entry_id"],
        count=row["count"],
        prev_root=row["prev_root"],
        root=row["root"],
        signature=row["signature"],
        key_ref=row["key_ref"],
        signer_id=row["signer_id"],
        created_at=row["created_at"],
        deleted_payloads=tuple(row["deleted_payloads"] or ()),
    )


def _same_content(existing: AuditAnchor, anchor: AuditAnchor) -> bool:
    """Compare every content field except the generation timestamp.

    Two replicas anchoring the same day may stamp different ``created_at``
    values; equality on the whole dataclass wrongly reported a conflict.
    """

    fields = (
        "anchor_id",
        "day",
        "start_entry_id",
        "end_entry_id",
        "count",
        "prev_root",
        "root",
        "signature",
        "key_ref",
        "signer_id",
        "deleted_payloads",
    )
    return all(getattr(existing, name) == getattr(anchor, name) for name in fields)


class PgAuditAnchorRepo(PgRepoBase):
    async def append_root(
        self, anchor: AuditAnchor, *, session: AsyncSession | None = None
    ) -> None:
        values = {
            "anchor_id": anchor.anchor_id,
            "day": anchor.day,
            "start_entry_id": anchor.start_entry_id,
            "end_entry_id": anchor.end_entry_id,
            "count": anchor.count,
            "prev_root": anchor.prev_root,
            "root": anchor.root,
            "signature": anchor.signature,
            "key_ref": anchor.key_ref,
            "signer_id": anchor.signer_id,
            "created_at": anchor.created_at,
            "deleted_payloads": list(anchor.deleted_payloads),
        }
        try:
            # A failed INSERT aborts the surrounding transaction; a savepoint keeps
                # the caller's session usable for the idempotency re-read (P2-7).
                async with self._scope(session) as s, s.begin_nested():
                    await s.execute(ANCHOR.insert().values(**values))
        except IntegrityError as exc:
            from services.apiserver.audit_anchor import AuditIntegrityError

            existing = await self.get(anchor.anchor_id, session=session)
            if existing is not None and _same_content(existing, anchor):
                return
            raise AuditIntegrityError(
                "anchor id or root reused with different content"
            ) from exc

    async def latest_anchor(
        self, day: date, *, session: AsyncSession | None = None
    ) -> AuditAnchor | None:
        anchors = await self.anchors(day, session=session)
        return anchors[-1] if anchors else None

    async def latest_root(
        self, day: date, *, session: AsyncSession | None = None
    ) -> str | None:
        anchor = await self.latest_anchor(day, session=session)
        return None if anchor is None else anchor.root

    async def get(
        self, anchor_id: str, *, session: AsyncSession | None = None
    ) -> AuditAnchor | None:
        async with self._scope(session) as s:
            row = await _get(s, ANCHOR, anchor_id=anchor_id)
            return None if row is None else _anchor(row)

    async def anchors(
        self, day: date, *, session: AsyncSession | None = None
    ) -> list[AuditAnchor]:
        async with self._scope(session) as s:
            rows = (
                await s.execute(
                    sa.select(ANCHOR)
                    .where(ANCHOR.c.day == day)
                    .order_by(ANCHOR.c.created_at, ANCHOR.c.anchor_id)
                )
            ).mappings().all()
            return [_anchor(row) for row in rows]

    async def all_anchors(
        self, *, session: AsyncSession | None = None
    ) -> list[AuditAnchor]:
        async with self._scope(session) as s:
            rows = (
                await s.execute(
                    sa.select(ANCHOR).order_by(ANCHOR.c.created_at, ANCHOR.c.anchor_id)
                )
            ).mappings().all()
            return [_anchor(row) for row in rows]


async def _get(session: AsyncSession, table: sa.Table, **keys: str) -> dict | None:
    statement = sa.select(table).where(
        *(table.c[name] == value for name, value in keys.items())
    )
    row = (await session.execute(statement)).mappings().first()
    return None if row is None else dict(row)


__all__ = ["PgAuditAnchorRepo"]