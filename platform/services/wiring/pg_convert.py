"""Row <-> model conversions for service-local PG tables.

Pure functions so the mapping is testable without a database and a future
PG adapter only has to open a transaction.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from services.mcpgateway.schemas import (
    EncryptedCredential,
    McpServer,
    TenantGrant,
    ToolState,
    ToolVersion,
)
from services.runner.models import RunMetadata

RUN_METADATA_FIELDS = (
    "task_id",
    "tenant_id",
    "job_name",
    "namespace",
    "attempt",
    "preemptions",
    "checkpoint_uri",
    "checkpoint_step",
    "drain_reason",
    "drain_deadline_at",
    "last_heartbeat_at",
    "last_step",
    "tokens_used",
    "cpu_seconds",
    "retry_after",
    "updated_at",
)


def run_metadata_to_values(meta: RunMetadata) -> dict[str, Any]:
    return {name: getattr(meta, name) for name in RUN_METADATA_FIELDS}


def run_metadata_from_mapping(mapping: Mapping[str, Any]) -> RunMetadata:
    return RunMetadata(**{name: mapping[name] for name in RUN_METADATA_FIELDS})


def mcp_server_to_values(server: McpServer) -> dict[str, Any]:
    values = server.model_dump()
    values["visible_tenants"] = list(server.visible_tenants)
    return values


def mcp_server_from_mapping(mapping: Mapping[str, Any]) -> McpServer:
    return McpServer.model_validate(
        {**dict(mapping), "visible_tenants": tuple(mapping["visible_tenants"])}
    )


def tool_version_to_values(version: ToolVersion) -> dict[str, Any]:
    values = version.model_dump()
    values["state"] = version.state.value
    return values


def tool_version_from_mapping(mapping: Mapping[str, Any]) -> ToolVersion:
    return ToolVersion.model_validate(
        {**dict(mapping), "state": ToolState(str(mapping["state"]))}
    )


def grant_to_values(grant: TenantGrant) -> dict[str, Any]:
    return grant.model_dump()


def grant_from_mapping(mapping: Mapping[str, Any]) -> TenantGrant:
    return TenantGrant.model_validate(dict(mapping))


def credential_to_values(credential: EncryptedCredential) -> dict[str, Any]:
    return credential.model_dump()


def credential_from_mapping(mapping: Mapping[str, Any]) -> EncryptedCredential:
    return EncryptedCredential.model_validate(dict(mapping))