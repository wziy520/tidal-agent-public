"""SQLAlchemy models for service-local tables that were previously side-stored.

The MCP gateway registry (spec 03 §2.2) and runner ``RunMetadata`` had in-memory
implementations only; these models register them on the same ``Base`` as the
domain schema, so a single Alembic migration owns the whole database.  The
gateway/runner protocols stay unchanged -- a PG adapter can be swapped in
without touching business logic.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    SmallInteger,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from services.apiserver.repository.settlement_models import SettlementBase
from tidal.adapters.pg_schema import Base

__all__ = [
    "CredentialRow",
    "DistributionRecordRow",
    "McpCredentialRow",
    "McpServerRow",
    "McpTenantGrantRow",
    "McpToolVersionRow",
    "NotificationPreferenceRow",
    "RunMetadataRow",
    "all_metadata",
    "service_metadata",
]


class ServiceBase(DeclarativeBase):
    """Service-local metadata; kept separate so domain metadata stays stable."""

    metadata = MetaData()


service_metadata = ServiceBase.metadata


def all_metadata() -> MetaData:
    """Domain + service + API-layer tables in one metadata for Alembic."""

    combined = MetaData()
    for table in Base.metadata.sorted_tables:
        table.to_metadata(combined)
    for table in service_metadata.sorted_tables:
        table.to_metadata(combined)
    for table in SettlementBase.metadata.sorted_tables:
        table.to_metadata(combined)
    return combined


class McpServerRow(ServiceBase):
    __tablename__ = "mcp_servers"
    __table_args__ = (
        CheckConstraint("transport = 'streamable_http'", name="ck_mcp_transport"),
        CheckConstraint(
            "auth_type IN ('none','api_key','bearer',"
            "'oauth2_client_credentials','oauth2_token_exchange')",
            name="ck_mcp_auth_type",
        ),
        CheckConstraint("timeout_s BETWEEN 1 AND 120", name="ck_mcp_timeout"),
        CheckConstraint(
            "max_result_bytes BETWEEN 1024 AND 16777216", name="ck_mcp_max_result"
        ),
        CheckConstraint("version >= 1", name="ck_mcp_version"),
    )

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    base_url: Mapped[str] = mapped_column(Text, nullable=False)
    transport: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'streamable_http'")
    )
    auth_type: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'none'")
    )
    auth_ref: Mapped[str | None] = mapped_column(Text)
    tool_allowlist: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    param_constraints: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    tool_hashes: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    visible_tenants: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    timeout_s: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("30")
    )
    max_result_bytes: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1048576")
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1")
    )
    created_by: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("''")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class McpToolVersionRow(ServiceBase):
    __tablename__ = "mcp_tool_versions"
    __table_args__ = (
        CheckConstraint(
            "state IN ('PENDING','ACTIVE','REVOKED','BLOCKED')",
            name="ck_mcp_tool_state",
        ),
        Index("idx_mcp_tool_server", "server_name", "tool_name"),
    )

    server_name: Mapped[str] = mapped_column(
        Text,
        ForeignKey("mcp_servers.name", ondelete="CASCADE"),
        primary_key=True,
    )
    tool_name: Mapped[str] = mapped_column(Text, primary_key=True)
    tool_uid: Mapped[str] = mapped_column(Text, primary_key=True)
    schema_hash: Mapped[str] = mapped_column(Text, nullable=False)
    schema_doc: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    state: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'PENDING'")
    )
    approved_by: Mapped[str | None] = mapped_column(Text)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    discovered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class McpTenantGrantRow(ServiceBase):
    __tablename__ = "mcp_tenant_grants"
    __table_args__ = (Index("idx_mcp_grant_server", "server_name"),)

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    server_name: Mapped[str] = mapped_column(
        Text,
        ForeignKey("mcp_servers.name", ondelete="CASCADE"),
        primary_key=True,
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    tool_levels: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_by: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("''")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class McpCredentialRow(ServiceBase):
    __tablename__ = "mcp_credentials"

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    server_name: Mapped[str] = mapped_column(
        Text,
        ForeignKey("mcp_servers.name", ondelete="CASCADE"),
        primary_key=True,
    )
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    key_version: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, server_default=text("1")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class RunMetadataRow(ServiceBase):
    __tablename__ = "run_metadata"
    __table_args__ = (
        CheckConstraint("attempt >= 1", name="ck_run_metadata_attempt"),
        CheckConstraint("preemptions >= 0", name="ck_run_metadata_preemptions"),
        CheckConstraint("last_step >= 0", name="ck_run_metadata_step"),
        CheckConstraint("tokens_used >= 0", name="ck_run_metadata_tokens"),
        CheckConstraint("cpu_seconds >= 0", name="ck_run_metadata_cpu"),
        Index("idx_run_metadata_job", "job_name"),
        Index("idx_run_metadata_tenant", "tenant_id"),
    )

    task_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    job_name: Mapped[str | None] = mapped_column(Text)
    namespace: Mapped[str | None] = mapped_column(Text)
    attempt: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1")
    )
    preemptions: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    checkpoint_uri: Mapped[str | None] = mapped_column(Text)
    checkpoint_step: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    drain_reason: Mapped[str | None] = mapped_column(Text)
    drain_deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_step: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    tokens_used: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    cpu_seconds: Mapped[float] = mapped_column(
        Double, nullable=False, server_default=text("0")
    )
    retry_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

class DistributionRecordRow(ServiceBase):
    __tablename__ = "distribution_records"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('git_push','file_sync','webhook','console')",
            name="ck_distribution_kind",
        ),
        CheckConstraint(
            "state IN ('pending','distributing','delivered','failed','conflict_mr')",
            name="ck_distribution_state",
        ),
        CheckConstraint("attempts BETWEEN 0 AND 3", name="ck_distribution_attempts"),
        Index("idx_distribution_task", "task_id"),
        Index("idx_distribution_owner", "owner_uid"),
        Index("idx_distribution_state", "state"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    task_id: Mapped[str] = mapped_column(Text, nullable=False)
    owner_uid: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    target: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    state: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'pending'")
    )
    attempts: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, server_default=text("0")
    )
    result_ref: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class NotificationPreferenceRow(ServiceBase):
    __tablename__ = "notification_preferences"
    __table_args__ = (
        CheckConstraint(
            "channels <@ ARRAY['im','email','inapp']::text[]",
            name="ck_notification_channels",
        ),
    )

    uid: Mapped[str] = mapped_column(Text, primary_key=True)
    channels: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{inapp}'::text[]")
    )
    events: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")
    )
    im_webhook: Mapped[str | None] = mapped_column(Text)
    email: Mapped[str | None] = mapped_column(Text)


class CredentialRow(ServiceBase):
    __tablename__ = "credentials"
    __table_args__ = (
        CheckConstraint(
            "purpose IN ('git_push','git_clone','mcp','file_sync','webhook')",
            name="ck_credentials_purpose",
        ),
        CheckConstraint(
            "status IN ('active','revoked','expired')",
            name="ck_credentials_status",
        ),
        Index("idx_credentials_owner", "owner_uid"),
        Index("idx_credentials_binding", "owner_uid", "purpose", "host"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    owner_uid: Mapped[str] = mapped_column(Text, nullable=False)
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    host: Mapped[str] = mapped_column(Text, nullable=False)
    scope: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    dek_wrapped: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'active'")
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
