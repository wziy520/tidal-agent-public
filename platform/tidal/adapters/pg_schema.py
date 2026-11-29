"""SQLAlchemy 2 async schema for the TidalAgent PostgreSQL 16 store.

Mirrors Spec 01 section 4.  ``task_events`` is range-partitioned by ``ts``;
``create_schema`` creates the parent plus rolling monthly partitions.  The
``audit_log`` table adds an ``entry_id`` column (contract ``AuditEntry`` has
one) with a unique constraint.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Sequence,
    SmallInteger,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

JSON_VARIANT = JSON().with_variant(JSONB(), "postgresql")


class Base(DeclarativeBase):
    pass


# PG16 does not allow identity columns on partitioned tables; a sequence
# default is inherited by every partition and works on all supported versions.
TASK_EVENTS_ID_SEQ = Sequence("task_events_id_seq", metadata=Base.metadata)


class TenantRow(Base):
    __tablename__ = "tenants"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('employee', 'team', 'org_unit')", name="ck_tenants_kind"
        ),
        CheckConstraint("max_concurrent > 0", name="ck_tenants_max_concurrent"),
        CheckConstraint("daily_cpu_hours > 0", name="ck_tenants_daily_cpu_hours"),
        CheckConstraint("daily_tokens > 0", name="ck_tenants_daily_tokens"),
        CheckConstraint("weight > 0", name="ck_tenants_weight"),
        CheckConstraint("storage_gb >= 0", name="ck_tenants_storage_gb"),
        CheckConstraint(
            "mcp_calls_per_day >= 0", name="ck_tenants_mcp_calls"
        ),
        CheckConstraint("egress_gb >= 0", name="ck_tenants_egress_gb"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    owner_uid: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'employee'"))
    namespace: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    max_concurrent: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("20"))
    daily_cpu_hours: Mapped[float] = mapped_column(
        Double, nullable=False, server_default=text("200.0")
    )
    daily_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("20000000")
    )
    weight: Mapped[float] = mapped_column(Double, nullable=False, server_default=text("1.0"))
    # E1 governance binding + additive quotas.  Dropping any of these silently
    # re-opens quota/ABAC bypasses (audit P0-2), so they are first-class columns.
    org_unit_id: Mapped[str | None] = mapped_column(Text)
    bu: Mapped[str | None] = mapped_column(Text)
    data_domain: Mapped[str | None] = mapped_column(Text)
    sovereignty_profile: Mapped[str | None] = mapped_column(Text)
    storage_gb: Mapped[float] = mapped_column(
        Double, nullable=False, server_default=text("0")
    )
    mcp_calls_per_day: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    egress_gb: Mapped[float] = mapped_column(
        Double, nullable=False, server_default=text("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class TaskRow(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        CheckConstraint(
            "task_type IN ('code_dev','code_eval','review','doc','data')",
            name="ck_tasks_type",
        ),
        CheckConstraint("length(title) BETWEEN 1 AND 200", name="ck_tasks_title"),
        CheckConstraint("priority BETWEEN 0 AND 100", name="ck_tasks_priority"),
        CheckConstraint("attempts >= 0", name="ck_tasks_attempts"),
        CheckConstraint("max_attempts > 0", name="ck_tasks_max_attempts"),
        CheckConstraint("est_cpu > 0", name="ck_tasks_est_cpu"),
        CheckConstraint("est_mem_gb > 0", name="ck_tasks_est_mem_gb"),
        CheckConstraint("est_duration_s > 0", name="ck_tasks_est_duration"),
        CheckConstraint("tokens_used >= 0", name="ck_tasks_tokens"),
        CheckConstraint("cpu_seconds >= 0", name="ck_tasks_cpu_seconds"),
        CheckConstraint(
            "data_level IN ('L1','L2','L3','L4')", name="ck_tasks_data_level"
        ),
        CheckConstraint(
            "zone IS NULL OR zone IN ('Z0','Z1','Z2','Z3','Z4')",
            name="ck_tasks_zone",
        ),
        CheckConstraint(
            "review_state IS NULL OR review_state IN "
            "('pending','adopted','rejected','adopted_edited')",
            name="ck_tasks_review_state",
        ),
        CheckConstraint(
            "clearance IN ('L1','L2','L3','L4')", name="ck_tasks_clearance"
        ),
        CheckConstraint("batch_index >= 0", name="ck_tasks_batch_index"),
        CheckConstraint("batch_size >= 1", name="ck_tasks_batch_size"),
        CheckConstraint(
            "batch_index < batch_size", name="ck_tasks_batch_bounds"
        ),
        Index(
            "idx_tasks_org_unit_state",
            "org_unit_id",
            "state",
            postgresql_where=text("org_unit_id IS NOT NULL"),
        ),
        Index(
            "uq_tasks_idem",
            "tenant_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index("idx_tasks_tenant_state", "tenant_id", "state"),
        Index(
            "idx_tasks_deadline",
            "deadline",
            postgresql_where=text("state IN ('QUEUED','RUNNING')"),
        ),
        Index(
            "idx_tasks_lease",
            "lease_expires_at",
            postgresql_where=text("state IN ('ADMITTED','RUNNING')"),
        ),
        Index(
            "idx_tasks_reconcile",
            "state",
            "updated_at",
            postgresql_where=text(
                "state IN ('ADMITTED','RUNNING','CHECKPOINTED','PREEMPTED')"
            ),
        ),
        Index(
            "idx_tasks_batch",
            "batch_id",
            "batch_index",
            postgresql_where=text("batch_id IS NOT NULL"),
        ),
        Index(
            "idx_tasks_reviewer",
            "reviewer_uid",
            postgresql_where=text("reviewer_uid IS NOT NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, ForeignKey("tenants.id"), nullable=False)
    owner_uid: Mapped[str] = mapped_column(Text, nullable=False)
    task_type: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    params: Mapped[dict[str, Any]] = mapped_column(
        JSON_VARIANT, nullable=False, server_default=text("'{}'::jsonb")
    )
    priority: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default=text("50"))
    deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    idempotency_key: Mapped[str | None] = mapped_column(Text)
    request_hash: Mapped[str | None] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'DRAFT'"))
    attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, server_default=text("3")
    )
    checkpoint_uri: Mapped[str | None] = mapped_column(Text)
    checkpoint_step: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    result_uri: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    est_cpu: Mapped[float] = mapped_column(Double, nullable=False, server_default=text("2.0"))
    est_mem_gb: Mapped[float] = mapped_column(Double, nullable=False, server_default=text("4.0"))
    est_duration_s: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1800")
    )
    tokens_used: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    cpu_seconds: Mapped[float] = mapped_column(
        Double, nullable=False, server_default=text("0")
    )
    lease_owner: Mapped[str | None] = mapped_column(Text)
    lease_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # E1/Spec-10 ABAC attributes: persisted, never re-derived from user params.
    org_unit_id: Mapped[str | None] = mapped_column(Text)
    project_id: Mapped[str | None] = mapped_column(Text)
    data_level: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'L2'")
    )
    zone: Mapped[str | None] = mapped_column(Text)
    # Spec 13 workflow clearance floor + independent reviewer (P0-5/P0-7).
    clearance: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'L2'")
    )
    reviewer_uid: Mapped[str | None] = mapped_column(Text)
    # Batch/matrix lineage (one row per expanded child task).
    batch_id: Mapped[str | None] = mapped_column(Text)
    batch_index: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    batch_size: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1")
    )
    parent_task_id: Mapped[str | None] = mapped_column(Text)
    # Spec 15 review workbench annotation (never re-derived from params).
    review_state: Mapped[str | None] = mapped_column(Text)
    adopted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))


class QueueEntryRow(Base):
    __tablename__ = "queue_entries"
    __table_args__ = (
        CheckConstraint("est_cpu > 0", name="ck_queue_est_cpu"),
        CheckConstraint("est_mem_gb > 0", name="ck_queue_est_mem"),
        CheckConstraint(
            "state IN ('QUEUED','CLAIMED','ADMITTED')", name="ck_queue_state"
        ),
        Index(
            "idx_queue_claim",
            "priority",
            "queued_at",
            "id",
            postgresql_where=text("state = 'QUEUED'"),
        ),
        Index(
            "idx_queue_tenant_ready",
            "tenant_id",
            "priority",
            "queued_at",
            postgresql_where=text("state = 'QUEUED'"),
        ),
        Index(
            "idx_queue_claim_expiry",
            "claim_expires_at",
            postgresql_where=text("state = 'CLAIMED'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    task_id: Mapped[str] = mapped_column(
        Text, ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    tenant_id: Mapped[str] = mapped_column(Text, ForeignKey("tenants.id"), nullable=False)
    priority: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    enqueue_seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    queued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    run_after: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    est_cpu: Mapped[float] = mapped_column(Double, nullable=False)
    est_mem_gb: Mapped[float] = mapped_column(Double, nullable=False)
    state: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'QUEUED'")
    )
    claim_owner: Mapped[str | None] = mapped_column(Text)
    claim_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TaskEventRow(Base):
    __tablename__ = "task_events"
    __table_args__ = (
        Index("idx_events_task", "task_id", "ts"),
        Index(
            "idx_events_unpublished",
            "ts",
            postgresql_where=text("published_at IS NULL"),
        ),
        {"postgresql_partition_by": "RANGE (ts)"},
    )

    id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        server_default=text("nextval('task_events_id_seq')"),
    )
    task_id: Mapped[str] = mapped_column(Text, nullable=False)
    from_state: Mapped[str] = mapped_column(Text, nullable=False)
    to_state: Mapped[str] = mapped_column(Text, nullable=False)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), primary_key=True, server_default=text("now()")
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    event_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), nullable=False, server_default=text("gen_random_uuid()")
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UsageRecordRow(Base):
    __tablename__ = "usage_records"
    __table_args__ = (
        Index("idx_usage_tenant_day", "tenant_id", "ts"),
        CheckConstraint("tokens >= 0", name="ck_usage_tokens"),
        CheckConstraint("tokens_in >= 0", name="ck_usage_tokens_in"),
        CheckConstraint("tokens_out >= 0", name="ck_usage_tokens_out"),
        CheckConstraint("cpu_seconds >= 0", name="ck_usage_cpu"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    task_id: Mapped[str] = mapped_column(Text, nullable=False)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    tokens_in: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    tokens_out: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    cpu_seconds: Mapped[float] = mapped_column(
        Double, nullable=False, server_default=text("0")
    )
    source: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'runner'")
    )


class AuditLogRow(Base):
    __tablename__ = "audit_log"
    __table_args__ = (Index("idx_audit_tenant_ts", "tenant_id", "ts"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    entry_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    tenant_id: Mapped[str | None] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    target: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSON_VARIANT, nullable=False, server_default=text("'{}'::jsonb")
    )
    prev_hash: Mapped[str] = mapped_column(Text, nullable=False)
    hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)


class GateStateRow(Base):
    __tablename__ = "gate_state"
    __table_args__ = (CheckConstraint("id = 1", name="ck_gate_state_singleton"),)

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, server_default=text("1"))
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    headroom: Mapped[float] = mapped_column(Double, nullable=False)
    margins: Mapped[dict[str, Any]] = mapped_column(JSON_VARIANT, nullable=False)
    window_open: Mapped[bool] = mapped_column(Boolean, nullable=False)
    admittable: Mapped[bool] = mapped_column(Boolean, nullable=False)
    phase: Mapped[str] = mapped_column(Text, nullable=False)
    stale: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    version: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


def event_partition_name(month_start: date) -> str:
    return f"task_events_{month_start.year}_{month_start.month:02d}"


def next_month(month_start: date) -> date:
    if month_start.month == 12:
        return date(month_start.year + 1, 1, 1)
    return date(month_start.year, month_start.month + 1, 1)


async def ensure_event_partitions(
    conn: AsyncConnection,
    *,
    reference: datetime | None = None,
    months_ahead: int = 3,
) -> None:
    """Create the rolling monthly partitions for ``task_events``."""

    moment = reference or datetime.now(UTC)
    start = moment.date().replace(day=1)
    for _ in range(months_ahead + 1):
        end = next_month(start)
        name = event_partition_name(start)
        await conn.execute(
            text(
                f"CREATE TABLE IF NOT EXISTS {name} PARTITION OF task_events "
                f"FOR VALUES FROM ('{start.isoformat()}') TO ('{end.isoformat()}')"
            )
        )
        start = end
    # P2-18: without a DEFAULT partition, an event whose ``ts`` falls outside
    # the rolling window fails the INSERT outright.  Route out-of-range rows to
    # a catch-all so writes stay durable and can be re-partitioned later.
    await conn.execute(
        text(
            "CREATE TABLE IF NOT EXISTS task_events_default "
            "PARTITION OF task_events DEFAULT"
        )
    )


async def create_schema(
    engine: AsyncEngine, *, reference: datetime | None = None
) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await ensure_event_partitions(conn, reference=reference)


async def drop_schema(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)