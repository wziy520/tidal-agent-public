"""PostgreSQL MCP registry adapters with a fake AsyncSession.

The in-memory repos are covered by the harness tests; these tests pin the PG
row<->DTO conversion and the enabled/state filters without requiring a database.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from services.mcpgateway.schemas import (
    EncryptedCredential,
    McpServer,
    TenantGrant,
    ToolState,
    ToolVersion,
)
from services.mcpgateway.wiring.pg_repos import (
    PgCredentialRepo,
    PgGrantRepo,
    PgServerRepo,
    PgToolVersionRepo,
)
from services.wiring.pg_models import (
    McpCredentialRow,
    McpServerRow,
    McpTenantGrantRow,
    McpToolVersionRow,
)

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


def _factory():  # pragma: no cover - sessions are always injected in tests
    raise AssertionError("session factory must not be used")


class FakeResult:
    def __init__(self, rows) -> None:
        self._rows = list(rows)

    def scalars(self) -> FakeResult:
        return self

    def all(self) -> list:
        return self._rows

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class FakeSession:
    def __init__(self, *, get_row=None, rows=(), scalar_value=None) -> None:
        self._get_row = get_row
        self._rows = list(rows)
        self._scalar_value = scalar_value
        self.executed: list = []
        self.scalar_statements: list = []

    async def get(self, model, key):  # noqa: ANN001, ARG002
        return self._get_row

    async def execute(self, statement):  # noqa: ANN001
        self.executed.append(statement)
        return FakeResult(self._rows)

    async def scalar(self, statement):  # noqa: ANN001
        self.scalar_statements.append(statement)
        return self._scalar_value


def _server_row() -> McpServerRow:
    return McpServerRow(
        name="github",
        base_url="https://git.example.com/mcp",
        transport="streamable_http",
        auth_type="api_key",
        auth_ref="vault://test/github",
        tool_allowlist={"search": "L1"},
        param_constraints={},
        tool_hashes={"search": "u" * 64},
        visible_tenants=["*"],
        enabled=True,
        timeout_s=30,
        max_result_bytes=1_048_576,
        version=2,
        created_by="admin-1",
        created_at=NOW,
        updated_at=NOW,
    )


def _version_row() -> McpToolVersionRow:
    return McpToolVersionRow(
        server_name="github",
        tool_name="search",
        tool_uid="u" * 64,
        schema_hash="h" * 64,
        schema_doc={"name": "search"},
        state="ACTIVE",
        approved_by="admin-1",
        approved_at=NOW,
        discovered_at=NOW,
    )


def _grant_row() -> McpTenantGrantRow:
    return McpTenantGrantRow(
        tenant_id="tenant-1",
        server_name="github",
        enabled=True,
        tool_levels={"search": "L1"},
        created_by="admin-1",
        created_at=NOW,
    )


def _credential_row() -> McpCredentialRow:
    return McpCredentialRow(
        tenant_id="tenant-1",
        server_name="github",
        ciphertext=b"ciphertext",
        nonce=b"nonce",
        key_version=3,
        updated_at=NOW,
    )


@pytest.mark.asyncio
async def test_server_repo_get_maps_row_and_missing_returns_none():
    repo = PgServerRepo(_factory)
    server = await repo.get("github", session=FakeSession(get_row=_server_row()))
    assert isinstance(server, McpServer)
    assert server.name == "github"
    assert server.visible_tenants == ("*",)
    assert server.version == 2

    assert await repo.get("missing", session=FakeSession()) is None


@pytest.mark.asyncio
async def test_server_repo_save_emits_upsert():
    session = FakeSession()
    repo = PgServerRepo(_factory)
    server = McpServer(
        name="github",
        base_url="https://git.example.com/mcp",
        created_at=NOW,
        updated_at=NOW,
    )
    await repo.save(server, session=session)
    assert len(session.executed) == 1
    assert "ON CONFLICT" in str(session.executed[0]).upper()


@pytest.mark.asyncio
async def test_server_repo_list_with_and_without_enabled_filter():
    session = FakeSession(rows=[_server_row()], scalar_value=1)
    repo = PgServerRepo(_factory)

    servers, total = await repo.list(1, 10, True, session=session)
    assert total == 1
    assert [item.name for item in servers] == ["github"]
    assert len(session.scalar_statements) == 1

    servers, total = await repo.list(2, 5, None, session=FakeSession(scalar_value=0))
    assert (servers, total) == ([], 0)


@pytest.mark.asyncio
async def test_tool_version_repo_crud_and_filters():
    repo = PgToolVersionRepo(_factory)

    version = await repo.get(
        "github", "search", "u" * 64, session=FakeSession(get_row=_version_row())
    )
    assert isinstance(version, ToolVersion)
    assert version.state is ToolState.ACTIVE
    assert await repo.get("github", "x", "y", session=FakeSession()) is None

    save_session = FakeSession()
    await repo.save(version, session=save_session)
    assert len(save_session.executed) == 1

    active = await repo.get_active(
        "github", "search", session=FakeSession(rows=[_version_row()])
    )
    assert active is not None and active.tool_name == "search"
    assert await repo.get_active("github", "x", session=FakeSession()) is None

    latest = await repo.latest(
        "github", "search", session=FakeSession(rows=[_version_row()])
    )
    assert latest is not None
    assert await repo.latest("github", "x", session=FakeSession()) is None

    listed = await repo.list(
        "github", ToolState.ACTIVE, session=FakeSession(rows=[_version_row()])
    )
    assert [item.tool_name for item in listed] == ["search"]
    assert await repo.list("github", session=FakeSession()) == []

    stamp = await repo.last_discovered_at(
        "github", session=FakeSession(scalar_value=NOW)
    )
    assert stamp == NOW
    assert await repo.last_discovered_at("github", session=FakeSession()) is None


@pytest.mark.asyncio
async def test_grant_repo_lookup_save_and_lists():
    repo = PgGrantRepo(_factory)

    grant = await repo.get(
        "tenant-1", "github", session=FakeSession(get_row=_grant_row())
    )
    assert isinstance(grant, TenantGrant)
    assert grant.tool_levels == {"search": "L1"}
    assert await repo.get("tenant-1", "missing", session=FakeSession()) is None

    save_session = FakeSession()
    await repo.save(grant, session=save_session)
    assert len(save_session.executed) == 1

    by_tenant = await repo.list_for_tenant(
        "tenant-1", session=FakeSession(rows=[_grant_row()])
    )
    assert [item.tenant_id for item in by_tenant] == ["tenant-1"]
    by_server = await repo.list_for_server(
        "github", session=FakeSession(rows=[_grant_row()])
    )
    assert [item.server_name for item in by_server] == ["github"]
    assert await repo.list_for_tenant("none", session=FakeSession()) == []


@pytest.mark.asyncio
async def test_credential_repo_lookup_and_put():
    repo = PgCredentialRepo(_factory)

    credential = await repo.get(
        "tenant-1", "github", session=FakeSession(get_row=_credential_row())
    )
    assert isinstance(credential, EncryptedCredential)
    assert credential.ciphertext == b"ciphertext"
    assert credential.key_version == 3
    assert await repo.get("tenant-1", "missing", session=FakeSession()) is None

    save_session = FakeSession()
    await repo.put(credential, session=save_session)
    assert len(save_session.executed) == 1