"""PostgreSQL 16 adapters (SQLAlchemy 2 async + asyncpg).

Public facade: task/queue repositories plus engine helpers.  Tenant, audit,
usage and event repositories live in :mod:`tidal.adapters.pg_aux`; SQL lives in
:mod:`tidal.adapters.pg_sql`; the schema lives in
:mod:`tidal.adapters.pg_schema`.  Everything is re-exported here so services
import from one stable module.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

import sqlalchemy as sa
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from tidal.adapters._const import (
    AGGREGATE_TASK_ID,
    DEFAULT_CLAIM_LEASE_S,
    GLOBAL_DEPTH_KEY,
)
from tidal.adapters.pg_aux import PgAuditRepo, PgEventSink, PgTenantRepo, PgUsageRepo
from tidal.adapters.pg_base import PgRepoBase
from tidal.adapters.pg_convert import (
    TASK_FIELDS,
    audit_from_mapping,
    audit_to_values,
    queue_entry_from_mapping,
    task_from_mapping,
    task_to_values,
    tenant_from_mapping,
    tenant_to_values,
    validate_page,
)
from tidal.adapters.pg_schema import (
    AuditLogRow,
    Base,
    GateStateRow,
    QueueEntryRow,
    TaskEventRow,
    TaskRow,
    TenantRow,
    UsageRecordRow,
    create_schema,
    drop_schema,
    ensure_event_partitions,
    event_partition_name,
    next_month,
)
from tidal.adapters.pg_sql import (
    AUDIT_LOCK_SQL,
    DEPTH_SQL,
    DEQUEUE_FILL_SQL,
    DEQUEUE_HEADS_SQL,
    POSITION_SQL,
    POSITION_TENANT_SQL,
    RECLAIM_SQL,
)
from tidal.adapters.scim import ScimGroup
from tidal.errors import Conflict, NotFound, UpstreamError, ValidationError
from tidal.models import (
    GENESIS_HASH,
    FeedbackRecord,
    QueueEntry,
    ReviewAction,
    ReviewItem,
    Task,
    TaskState,
    TaskType,
)

_METADATA = sa.MetaData()

REVIEW_ITEMS = sa.Table(
    "review_items",
    _METADATA,
    sa.Column("id", sa.Text(), primary_key=True),
    sa.Column("task_id", sa.Text(), nullable=False, unique=True),
    sa.Column("tenant_id", sa.Text(), nullable=False),
    sa.Column("owner_uid", sa.Text(), nullable=False),
    sa.Column("task_type", sa.Text(), nullable=False),
    sa.Column("title", sa.Text(), nullable=False),
    sa.Column("artifact_uri", sa.Text()),
    sa.Column("diff_summary", sa.Text(), nullable=False),
    sa.Column("ai_self_review", sa.Text(), nullable=False),
    sa.Column("risk_level", sa.Text(), nullable=False),
    sa.Column("state", sa.Text(), nullable=False),
    sa.Column("edited_artifact", sa.Text()),
    sa.Column("rejection_feedback", sa.Text()),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("adopted_at", sa.DateTime(timezone=True)),
    sa.Column("rejected_at", sa.DateTime(timezone=True)),
)

REVIEW_ACTIONS = sa.Table(
    "review_actions",
    _METADATA,
    sa.Column("id", sa.Text(), primary_key=True),
    sa.Column("task_id", sa.Text(), nullable=False),
    sa.Column("tenant_id", sa.Text(), nullable=False),
    sa.Column("owner_uid", sa.Text(), nullable=False),
    sa.Column("actor_uid", sa.Text(), nullable=False),
    sa.Column("action", sa.Text(), nullable=False),
    sa.Column("feedback", sa.Text(), nullable=False),
    sa.Column("rerun", sa.Boolean(), nullable=False),
    sa.Column("rerun_task_id", sa.Text()),
    sa.Column("edited_artifact", sa.Text()),
    sa.Column("request_id", sa.Text(), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
)

FEEDBACK_RECORDS = sa.Table(
    "feedback_records",
    _METADATA,
    sa.Column("id", sa.Text(), primary_key=True),
    sa.Column("task_id", sa.Text(), nullable=False),
    sa.Column("tenant_id", sa.Text(), nullable=False),
    sa.Column("owner_uid", sa.Text(), nullable=False),
    sa.Column("time_saved_hours", sa.Double()),
    sa.Column("quality_rating", sa.SmallInteger()),
    sa.Column("usefulness", sa.SmallInteger()),
    sa.Column("suggestions", sa.Text(), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
)

SCIM_GROUPS = sa.Table(
    "scim_groups",
    _METADATA,
    sa.Column("group_id", sa.Text(), primary_key=True),
    sa.Column("display_name", sa.Text(), nullable=False, unique=True),
    sa.Column("external_id", sa.Text()),
    sa.Column("members", ARRAY(sa.Text()), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)

__all__ = [
    "AGGREGATE_TASK_ID",
    "AUDIT_LOCK_SQL",
    "AuditLogRow",
    "Base",
    "Conflict",
    "DEQUEUE_FILL_SQL",
    "NotFound",
    "ValidationError",
    "DEQUEUE_HEADS_SQL",
    "DEPTH_SQL",
    "GENESIS_HASH",
    "GLOBAL_DEPTH_KEY",
    "GateStateRow",
    "POSITION_SQL",
    "POSITION_TENANT_SQL",
    "PgAuditRepo",
    "PgEventSink",
    "PgFeedbackStore",
    "PgQueueRepo",
    "PgRepoBase",
    "PgReviewActionStore",
    "PgReviewItemStore",
    "PgScimGroupStore",
    "PgTaskRepo",
    "PgTenantRepo",
    "PgUsageRepo",
    "QueueEntry",
    "QueueEntryRow",
    "RECLAIM_SQL",
    "Task",
    "TaskEventRow",
    "TaskState",
    "TaskRow",
    "TenantRow",
    "TASK_FIELDS",
    "UpstreamError",
    "UsageRecordRow",
    "create_engine",
    "create_schema",
    "create_session_factory",
    "drop_schema",
    "ensure_event_partitions",
    "event_partition_name",
    "audit_from_mapping",
    "audit_to_values",
    "next_month",
    "queue_entry_from_mapping",
    "task_from_mapping",
    "task_to_values",
    "tenant_from_mapping",
    "tenant_to_values",
    "text",
    "validate_page",
]


def _review_item_values(item: ReviewItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "task_id": item.task_id,
        "tenant_id": item.tenant_id,
        "owner_uid": item.owner_uid,
        "task_type": item.task_type.value,
        "title": item.title,
        "artifact_uri": item.artifact_uri,
        "diff_summary": item.diff_summary,
        "ai_self_review": item.ai_self_review,
        "risk_level": item.risk_level,
        "state": item.state,
        "edited_artifact": item.edited_artifact,
        "rejection_feedback": item.rejection_feedback,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
        "adopted_at": item.adopted_at,
        "rejected_at": item.rejected_at,
    }


def _review_item(row: Mapping[str, Any]) -> ReviewItem:
    return ReviewItem(
        id=row["id"],
        task_id=row["task_id"],
        tenant_id=row["tenant_id"],
        owner_uid=row["owner_uid"],
        task_type=TaskType(row["task_type"]),
        title=row["title"],
        artifact_uri=row["artifact_uri"],
        diff_summary=row["diff_summary"],
        ai_self_review=row["ai_self_review"],
        risk_level=row["risk_level"],
        state=row["state"],
        edited_artifact=row["edited_artifact"],
        rejection_feedback=row["rejection_feedback"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        adopted_at=row["adopted_at"],
        rejected_at=row["rejected_at"],
    )


def _review_action_values(action: ReviewAction) -> dict[str, Any]:
    return {
        "id": action.id,
        "task_id": action.task_id,
        "tenant_id": action.tenant_id,
        "owner_uid": action.owner_uid,
        "actor_uid": action.actor_uid,
        "action": action.action,
        "feedback": action.feedback,
        "rerun": action.rerun,
        "rerun_task_id": action.rerun_task_id,
        "edited_artifact": action.edited_artifact,
        "request_id": action.request_id,
        "created_at": action.created_at,
    }


def _review_action(row: Mapping[str, Any]) -> ReviewAction:
    return ReviewAction(
        id=row["id"],
        task_id=row["task_id"],
        tenant_id=row["tenant_id"],
        owner_uid=row["owner_uid"],
        actor_uid=row["actor_uid"],
        action=row["action"],
        feedback=row["feedback"],
        rerun=row["rerun"],
        rerun_task_id=row["rerun_task_id"],
        edited_artifact=row["edited_artifact"],
        request_id=row["request_id"],
        created_at=row["created_at"],
    )


def _feedback_values(record: FeedbackRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "task_id": record.task_id,
        "tenant_id": record.tenant_id,
        "owner_uid": record.owner_uid,
        "time_saved_hours": record.time_saved_hours,
        "quality_rating": record.quality_rating,
        "usefulness": record.usefulness,
        "suggestions": record.suggestions,
        "created_at": record.created_at,
    }


def _feedback(row: Mapping[str, Any]) -> FeedbackRecord:
    return FeedbackRecord(
        id=row["id"],
        task_id=row["task_id"],
        tenant_id=row["tenant_id"],
        owner_uid=row["owner_uid"],
        time_saved_hours=row["time_saved_hours"],
        quality_rating=row["quality_rating"],
        usefulness=row["usefulness"],
        suggestions=row["suggestions"],
        created_at=row["created_at"],
    )


def _scim_group(row: Mapping[str, Any]) -> ScimGroup:
    return ScimGroup(
        group_id=row["group_id"],
        display_name=row["display_name"],
        members=tuple(row["members"] or ()),
        external_id=row["external_id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class PgTaskRepo(PgRepoBase):
    async def get(
        self, task_id: str, *, session: AsyncSession | None = None
    ) -> Task | None:
        async with self._scope(session) as s:
            row = await s.get(TaskRow, task_id)
            if row is None:
                return None
            return task_from_mapping(
                {name: getattr(row, name) for name in TASK_FIELDS}
            )

    async def save(self, task: Task, *, session: AsyncSession | None = None) -> None:
        values = task_to_values(task)
        insert_stmt = pg_insert(TaskRow).values(**values)
        excluded = insert_stmt.excluded
        update_columns = {
            name: getattr(excluded, name) for name in values if name != "id"
        }
        # P0-1 (scheduling audit): the CAS transition and this upsert must agree
        # on the database clock.  Writing ``now()`` server-side stops a Python
        # clock that is behind the transaction clock from making the row look
        # "newer" than the update (which raised a false Conflict on every
        # transition).  The stale guard still compares against the caller's
        # ``updated_at`` so genuinely older snapshots are rejected.
        update_columns["updated_at"] = func.now()
        statement = (
            insert_stmt.on_conflict_do_update(
                index_elements=[TaskRow.id],
                set_=update_columns,
                where=TaskRow.updated_at <= excluded.updated_at,
            )
            .returning(TaskRow.id)
        )
        try:
            async with self._scope(session) as s:
                row = (await s.execute(statement)).first()
                if row is None:
                    raise Conflict(
                        f"stale task update for {task.id}: updated_at moved backwards"
                    )
        except IntegrityError as exc:
            raise Conflict(f"task {task.id} violates a unique constraint") from exc

    async def by_idempotency(
        self, tenant_id: str, key: str, *, session: AsyncSession | None = None
    ) -> Task | None:
        async with self._scope(session) as s:
            row = (
                await s.execute(
                    select(TaskRow)
                    .where(
                        TaskRow.tenant_id == tenant_id,
                        TaskRow.idempotency_key == key,
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            return task_from_mapping(
                {name: getattr(row, name) for name in TASK_FIELDS}
            )

    async def list(
        self,
        tenant_id: str | None,
        state: TaskState | None,
        page: int,
        limit: int,
        *,
        session: AsyncSession | None = None,
    ) -> tuple[list[Task], int]:
        validate_page(page, limit)
        conditions = []
        if tenant_id is not None:
            conditions.append(TaskRow.tenant_id == tenant_id)
        if state is not None:
            conditions.append(TaskRow.state == state.value)
        async with self._scope(session) as s:
            total = int(
                await s.scalar(
                    select(func.count()).select_from(TaskRow).where(*conditions)
                )
                or 0
            )
            rows = (
                await s.execute(
                    select(TaskRow)
                    .where(*conditions)
                    .order_by(TaskRow.created_at.desc(), TaskRow.id.asc())
                    .offset((page - 1) * limit)
                    .limit(limit)
                )
            ).scalars().all()
            return [
                task_from_mapping(
                    {name: getattr(row, name) for name in TASK_FIELDS}
                )
                for row in rows
            ], total

    async def count_running(
        self, tenant_id: str, *, session: AsyncSession | None = None
    ) -> int:
        async with self._scope(session) as s:
            return int(
                await s.scalar(
                    select(func.count())
                    .select_from(TaskRow)
                    .where(
                        TaskRow.tenant_id == tenant_id,
                        TaskRow.state == TaskState.RUNNING.value,
                    )
                )
                or 0
            )


class PgQueueRepo(PgRepoBase):
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        claim_lease_s: int = DEFAULT_CLAIM_LEASE_S,
    ) -> None:
        super().__init__(session_factory)
        if claim_lease_s <= 0:
            raise ValidationError("claim_lease_s must be > 0")
        self._claim_lease_s = claim_lease_s

    async def enqueue(
        self, entry: QueueEntry, *, session: AsyncSession | None = None
    ) -> None:
        values: dict[str, Any] = {
            "task_id": entry.task_id,
            "tenant_id": entry.tenant_id,
            "priority": entry.priority,
            "deadline": entry.deadline,
            "enqueue_seq": entry.enqueue_seq,
            "queued_at": entry.queued_at,
            "est_cpu": entry.est_cpu,
            "est_mem_gb": entry.est_mem_gb,
            "state": "QUEUED",
        }
        if entry.run_after is not None:
            values["run_after"] = entry.run_after
        try:
            async with self._scope(session) as s:
                s.add(QueueEntryRow(**values))
                await s.flush()
        except IntegrityError as exc:
            raise Conflict(f"task {entry.task_id} is already queued") from exc

    async def dequeue_batch(
        self,
        limit: int,
        exclude_tenants: frozenset[str],
        *,
        session: AsyncSession | None = None,
    ) -> list[QueueEntry]:
        if limit <= 0:
            return []
        params = {
            "limit": limit,
            "exclude": list(exclude_tenants),
            "owner": f"pg:{uuid.uuid4().hex}",
            "lease": float(self._claim_lease_s),
        }
        async with self._scope(session) as s:
            heads = (await s.execute(DEQUEUE_HEADS_SQL, params)).mappings().all()
            rows = list(heads)
            remaining = limit - len(rows)
            if remaining > 0:
                fill = (
                    (await s.execute(DEQUEUE_FILL_SQL, {**params, "limit": remaining}))
                    .mappings()
                    .all()
                )
                rows.extend(fill)
            return [queue_entry_from_mapping(row) for row in rows]

    async def position(
        self, task_id: str, *, session: AsyncSession | None = None
    ) -> int:
        async with self._scope(session) as s:
            return int(await s.scalar(POSITION_SQL, {"task_id": task_id}) or 0)

    async def tenant_position(
        self, task_id: str, *, session: AsyncSession | None = None
    ) -> int:
        """1-based position inside the task's own tenant (0 if not queued)."""

        async with self._scope(session) as s:
            return int(
                await s.scalar(POSITION_TENANT_SQL, {"task_id": task_id}) or 0
            )

    async def requeue(
        self, entry: QueueEntry, *, session: AsyncSession | None = None
    ) -> None:
        statement = (
            update(QueueEntryRow)
            .where(QueueEntryRow.task_id == entry.task_id)
            .values(
                priority=entry.priority,
                deadline=entry.deadline,
                enqueue_seq=entry.enqueue_seq,
                queued_at=entry.queued_at,
                run_after=(
                    entry.run_after if entry.run_after is not None else func.now()
                ),
                est_cpu=entry.est_cpu,
                est_mem_gb=entry.est_mem_gb,
                state="QUEUED",
                claim_owner=None,
                claim_expires_at=None,
            )
        )
        async with self._scope(session) as s:
            result = await s.execute(statement)
            if result.rowcount == 0:
                raise NotFound(f"queue entry not found: {entry.task_id}")

    async def depth(self, *, session: AsyncSession | None = None) -> dict[str, int]:
        async with self._scope(session) as s:
            rows = (await s.execute(DEPTH_SQL)).all()
        result = {GLOBAL_DEPTH_KEY: 0}
        for tenant_id, count in rows:
            if tenant_id is None:
                result[GLOBAL_DEPTH_KEY] = int(count)
            else:
                result[tenant_id] = int(count)
        return result

    async def reclaim_expired(self, *, session: AsyncSession | None = None) -> int:
        async with self._scope(session) as s:
            result = await s.execute(RECLAIM_SQL)
            return int(result.rowcount or 0)


class PgReviewItemStore(PgRepoBase):
    """One artifact card per task (unique ``task_id`` upsert)."""

    async def get(
        self, item_id: str, *, session: AsyncSession | None = None
    ) -> ReviewItem | None:
        async with self._scope(session) as s:
            row = (
                await s.execute(
                    sa.select(REVIEW_ITEMS).where(REVIEW_ITEMS.c.id == item_id)
                )
            ).mappings().first()
            return None if row is None else _review_item(dict(row))

    async def get_by_task(
        self, task_id: str, *, session: AsyncSession | None = None
    ) -> ReviewItem | None:
        async with self._scope(session) as s:
            row = (
                await s.execute(
                    sa.select(REVIEW_ITEMS).where(
                        REVIEW_ITEMS.c.task_id == task_id
                    )
                )
            ).mappings().first()
            return None if row is None else _review_item(dict(row))

    async def list(
        self, *, session: AsyncSession | None = None
    ) -> list[ReviewItem]:
        async with self._scope(session) as s:
            rows = (
                await s.execute(
                    sa.select(REVIEW_ITEMS).order_by(
                        REVIEW_ITEMS.c.created_at, REVIEW_ITEMS.c.id
                    )
                )
            ).mappings().all()
            return [_review_item(dict(row)) for row in rows]

    async def save(
        self, item: ReviewItem, *, session: AsyncSession | None = None
    ) -> None:
        values = _review_item_values(item)
        insert = pg_insert(REVIEW_ITEMS).values(**values)
        statement = insert.on_conflict_do_update(
            index_elements=[REVIEW_ITEMS.c.task_id],
            set_={name: getattr(insert.excluded, name) for name in values},
        )
        try:
            async with self._scope(session) as s:
                await s.execute(statement)
        except IntegrityError as exc:
            raise Conflict(
                f"review item {item.id} violates a unique constraint"
            ) from exc


class PgReviewActionStore(PgRepoBase):
    """Immutable adopt/reject/adopt-with-edits trail."""

    async def append(
        self, action: ReviewAction, *, session: AsyncSession | None = None
    ) -> None:
        try:
            async with self._scope(session) as s:
                await s.execute(
                    sa.insert(REVIEW_ACTIONS).values(
                        **_review_action_values(action)
                    )
                )
        except IntegrityError as exc:
            raise Conflict(f"review action {action.id} already exists") from exc

    async def list_for_task(
        self, task_id: str, *, session: AsyncSession | None = None
    ) -> list[ReviewAction]:
        async with self._scope(session) as s:
            rows = (
                await s.execute(
                    sa.select(REVIEW_ACTIONS)
                    .where(REVIEW_ACTIONS.c.task_id == task_id)
                    .order_by(REVIEW_ACTIONS.c.created_at, REVIEW_ACTIONS.c.id)
                )
            ).mappings().all()
            return [_review_action(dict(row)) for row in rows]

    async def list(
        self, *, session: AsyncSession | None = None
    ) -> list[ReviewAction]:
        async with self._scope(session) as s:
            rows = (
                await s.execute(
                    sa.select(REVIEW_ACTIONS).order_by(
                        REVIEW_ACTIONS.c.created_at, REVIEW_ACTIONS.c.id
                    )
                )
            ).mappings().all()
            return [_review_action(dict(row)) for row in rows]


class PgFeedbackStore(PgRepoBase):
    """Append-only user value feedback (Spec 15 §2)."""

    async def append(
        self, record: FeedbackRecord, *, session: AsyncSession | None = None
    ) -> None:
        try:
            async with self._scope(session) as s:
                await s.execute(
                    sa.insert(FEEDBACK_RECORDS).values(**_feedback_values(record))
                )
        except IntegrityError as exc:
            raise Conflict(f"feedback {record.id} already exists") from exc

    async def list_for_task(
        self, task_id: str, *, session: AsyncSession | None = None
    ) -> list[FeedbackRecord]:
        async with self._scope(session) as s:
            rows = (
                await s.execute(
                    sa.select(FEEDBACK_RECORDS)
                    .where(FEEDBACK_RECORDS.c.task_id == task_id)
                    .order_by(
                        FEEDBACK_RECORDS.c.created_at, FEEDBACK_RECORDS.c.id
                    )
                )
            ).mappings().all()
            return [_feedback(dict(row)) for row in rows]

    async def list(
        self, *, session: AsyncSession | None = None
    ) -> list[FeedbackRecord]:
        async with self._scope(session) as s:
            rows = (
                await s.execute(
                    sa.select(FEEDBACK_RECORDS).order_by(
                        FEEDBACK_RECORDS.c.created_at, FEEDBACK_RECORDS.c.id
                    )
                )
            ).mappings().all()
            return [_feedback(dict(row)) for row in rows]


class PgScimGroupStore(PgRepoBase):
    """SCIM 2.0 groups (migration 0013) with a unique display name."""

    async def get(
        self, group_id: str, *, session: AsyncSession | None = None
    ) -> ScimGroup | None:
        async with self._scope(session) as s:
            row = (
                await s.execute(
                    sa.select(SCIM_GROUPS).where(
                        SCIM_GROUPS.c.group_id == group_id
                    )
                )
            ).mappings().first()
            return None if row is None else _scim_group(dict(row))

    async def by_display_name(
        self, display_name: str, *, session: AsyncSession | None = None
    ) -> ScimGroup | None:
        async with self._scope(session) as s:
            row = (
                await s.execute(
                    sa.select(SCIM_GROUPS).where(
                        SCIM_GROUPS.c.display_name == display_name
                    )
                )
            ).mappings().first()
            return None if row is None else _scim_group(dict(row))

    async def list_all(
        self, *, session: AsyncSession | None = None
    ) -> list[ScimGroup]:
        async with self._scope(session) as s:
            rows = (
                await s.execute(
                    sa.select(SCIM_GROUPS).order_by(SCIM_GROUPS.c.group_id)
                )
            ).mappings().all()
            return [_scim_group(dict(row)) for row in rows]

    async def save(
        self, group: ScimGroup, *, session: AsyncSession | None = None
    ) -> ScimGroup:
        values = {
            "group_id": group.group_id,
            "display_name": group.display_name,
            "external_id": group.external_id,
            "members": list(group.members),
            "created_at": group.created_at,
            "updated_at": group.updated_at,
        }
        insert = pg_insert(SCIM_GROUPS).values(**values)
        statement = insert.on_conflict_do_update(
            index_elements=[SCIM_GROUPS.c.group_id],
            set_={
                name: getattr(insert.excluded, name)
                for name in values
                if name != "group_id"
            },
        )
        try:
            async with self._scope(session) as s:
                await s.execute(statement)
        except IntegrityError as exc:
            raise Conflict("group displayName is already in use") from exc
        return group

    async def delete(
        self, group_id: str, *, session: AsyncSession | None = None
    ) -> bool:
        async with self._scope(session) as s:
            result = await s.execute(
                sa.delete(SCIM_GROUPS).where(SCIM_GROUPS.c.group_id == group_id)
            )
            return bool(result.rowcount)


def create_engine(pg_dsn: str, **kwargs: Any) -> AsyncEngine:
    return create_async_engine(pg_dsn, pool_pre_ping=True, **kwargs)


def create_session_factory(
    engine: AsyncEngine,
) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)