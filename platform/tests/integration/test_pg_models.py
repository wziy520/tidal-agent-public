"""PG models for the MCP registry and RunMetadata match their service models."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from services.mcpgateway.schemas import (
    EncryptedCredential,
    McpServer,
    TenantGrant,
    ToolState,
    ToolVersion,
)
from services.runner.models import RunMetadata
from services.wiring.pg_convert import (
    credential_from_mapping,
    credential_to_values,
    grant_from_mapping,
    grant_to_values,
    mcp_server_from_mapping,
    mcp_server_to_values,
    run_metadata_from_mapping,
    run_metadata_to_values,
    tool_version_from_mapping,
    tool_version_to_values,
)
from services.wiring.pg_models import (
    McpCredentialRow,
    McpServerRow,
    McpTenantGrantRow,
    McpToolVersionRow,
    RunMetadataRow,
)

NOW = datetime(2026, 11, 20, 21, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


def _server() -> McpServer:
    return McpServer(
        name="internal-weather",
        base_url="https://mcp.example.com",
        auth_type="bearer",
        auth_ref="vault://secret/mcp",
        tool_allowlist={"echo": "L2"},
        param_constraints={"echo": [{"path": "args.q", "op": "max_len", "value": 100}]},
        tool_hashes={"echo": "a" * 64},
        visible_tenants=("t1", "t2"),
        enabled=True,
        version=2,
        created_by="admin",
        created_at=NOW,
        updated_at=NOW,
    )


def test_run_metadata_columns_match_model() -> None:
    columns = set(RunMetadataRow.__table__.columns.keys())
    assert columns == set(RunMetadata.model_fields)


def test_mcp_server_round_trip() -> None:
    server = _server()
    values = mcp_server_to_values(server)
    assert set(values) == set(McpServerRow.__table__.columns.keys())
    assert mcp_server_from_mapping(values) == server


def test_tool_version_round_trip() -> None:
    version = ToolVersion(
        server_name="internal-weather",
        tool_name="echo",
        tool_uid="b" * 64,
        schema_hash="c" * 64,
        schema_doc={"name": "echo"},
        state=ToolState.ACTIVE,
        approved_by="admin",
        approved_at=NOW,
        discovered_at=NOW,
    )
    values = tool_version_to_values(version)
    assert set(values) == set(McpToolVersionRow.__table__.columns.keys())
    assert tool_version_from_mapping(values) == version


def test_grant_and_credential_round_trip() -> None:
    grant = TenantGrant(
        tenant_id="t1",
        server_name="internal-weather",
        tool_levels={"echo": "L1"},
        created_by="admin",
        created_at=NOW,
    )
    assert set(grant_to_values(grant)) == set(
        McpTenantGrantRow.__table__.columns.keys()
    )
    assert grant_from_mapping(grant_to_values(grant)) == grant

    credential = EncryptedCredential(
        tenant_id="t1",
        server_name="internal-weather",
        ciphertext=b"cipher",
        nonce=b"nonce",
        updated_at=NOW,
    )
    assert set(credential_to_values(credential)) == set(
        McpCredentialRow.__table__.columns.keys()
    )
    assert credential_from_mapping(credential_to_values(credential)) == credential


def test_run_metadata_round_trip() -> None:
    meta = RunMetadata(
        task_id="a" * 32,
        tenant_id="t1",
        job_name="tidal-aaaaaaaa",
        namespace="tidal-u-u1",
        attempt=2,
        preemptions=1,
        checkpoint_uri="s3://tidal-artifacts/t1/a/checkpoints/3",
        checkpoint_step=3,
        drain_reason="window_closing",
        drain_deadline_at=NOW,
        last_heartbeat_at=NOW,
        last_step=3,
        tokens_used=1234,
        cpu_seconds=42.5,
        retry_after=NOW,
        updated_at=NOW,
    )
    values = run_metadata_to_values(meta)
    assert set(values) == set(RunMetadataRow.__table__.columns.keys())
    assert run_metadata_from_mapping(values) == meta