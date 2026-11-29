"""PostgreSQL adapters for the MCP gateway registry (spec 03 §2.2).

Drop-in implementations of the in-memory repository protocols; the gateway
service and pinning logic stay unchanged.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.schema import Table

from services.mcpgateway.schemas import (
    EncryptedCredential,
    McpServer,
    TenantGrant,
    ToolState,
    ToolVersion,
)
from services.wiring.pg_convert import (
    credential_from_mapping,
    credential_to_values,
    grant_from_mapping,
    grant_to_values,
    mcp_server_from_mapping,
    mcp_server_to_values,
    tool_version_from_mapping,
    tool_version_to_values,
)
from services.wiring.pg_models import (
    McpCredentialRow,
    McpServerRow,
    McpTenantGrantRow,
    McpToolVersionRow,
)
from tidal.adapters.pg_base import PgRepoBase

__all__ = [
    "PgCredentialRepo",
    "PgGrantRepo",
    "PgServerRepo",
    "PgToolVersionRepo",
]


def _row_values(row: Any) -> dict[str, Any]:
    return {column.name: getattr(row, column.name) for column in row.__table__.columns}


def _upsert(table: Table, values: dict[str, Any], keys: list[Any]):  # noqa: ANN202
    statement = pg_insert(table).values(**values)
    update_columns = {
        name: getattr(statement.excluded, name)
        for name in values
        if name not in {key.name for key in keys}
    }
    return statement.on_conflict_do_update(
        index_elements=keys, set_=update_columns
    )


class PgServerRepo(PgRepoBase):
    async def get(
        self, name: str, *, session: AsyncSession | None = None
    ) -> McpServer | None:
        async with self._scope(session) as current:
            row = await current.get(McpServerRow, name)
            return None if row is None else mcp_server_from_mapping(_row_values(row))

    async def save(
        self, server: McpServer, *, session: AsyncSession | None = None
    ) -> None:
        statement = _upsert(
            McpServerRow.__table__,
            mcp_server_to_values(server),
            [McpServerRow.name],
        )
        async with self._scope(session) as current:
            await current.execute(statement)

    async def list(
        self,
        page: int,
        limit: int,
        enabled: bool | None = None,
        *,
        session: AsyncSession | None = None,
    ) -> tuple[list[McpServer], int]:
        conditions = [] if enabled is None else [McpServerRow.enabled.is_(enabled)]
        async with self._scope(session) as current:
            total = int(
                await current.scalar(
                    select(func.count()).select_from(McpServerRow).where(*conditions)
                )
                or 0
            )
            rows = (
                await current.execute(
                    select(McpServerRow)
                    .where(*conditions)
                    .order_by(McpServerRow.created_at, McpServerRow.name)
                    .offset((page - 1) * limit)
                    .limit(limit)
                )
            ).scalars().all()
            return [mcp_server_from_mapping(_row_values(row)) for row in rows], total


class PgToolVersionRepo(PgRepoBase):
    async def save(
        self, version: ToolVersion, *, session: AsyncSession | None = None
    ) -> None:
        statement = _upsert(
            McpToolVersionRow.__table__,
            tool_version_to_values(version),
            [
                McpToolVersionRow.server_name,
                McpToolVersionRow.tool_name,
                McpToolVersionRow.tool_uid,
            ],
        )
        async with self._scope(session) as current:
            await current.execute(statement)

    async def get(
        self,
        server: str,
        tool: str,
        uid: str,
        *,
        session: AsyncSession | None = None,
    ) -> ToolVersion | None:
        async with self._scope(session) as current:
            row = await current.get(
                McpToolVersionRow, (server, tool, uid)
            )
            return None if row is None else tool_version_from_mapping(_row_values(row))

    async def get_active(
        self, server: str, tool: str, *, session: AsyncSession | None = None
    ) -> ToolVersion | None:
        async with self._scope(session) as current:
            row = (
                await current.execute(
                    select(McpToolVersionRow)
                    .where(
                        McpToolVersionRow.server_name == server,
                        McpToolVersionRow.tool_name == tool,
                        McpToolVersionRow.state == ToolState.ACTIVE.value,
                    )
                    .order_by(McpToolVersionRow.discovered_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            return None if row is None else tool_version_from_mapping(_row_values(row))

    async def latest(
        self, server: str, tool: str, *, session: AsyncSession | None = None
    ) -> ToolVersion | None:
        async with self._scope(session) as current:
            row = (
                await current.execute(
                    select(McpToolVersionRow)
                    .where(
                        McpToolVersionRow.server_name == server,
                        McpToolVersionRow.tool_name == tool,
                    )
                    .order_by(McpToolVersionRow.discovered_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            return None if row is None else tool_version_from_mapping(_row_values(row))

    async def list(
        self,
        server: str,
        state: ToolState | None = None,
        *,
        session: AsyncSession | None = None,
    ) -> list[ToolVersion]:
        conditions = [McpToolVersionRow.server_name == server]
        if state is not None:
            conditions.append(McpToolVersionRow.state == state.value)
        async with self._scope(session) as current:
            rows = (
                await current.execute(
                    select(McpToolVersionRow)
                    .where(*conditions)
                    .order_by(
                        McpToolVersionRow.discovered_at, McpToolVersionRow.tool_name
                    )
                )
            ).scalars().all()
            return [tool_version_from_mapping(_row_values(row)) for row in rows]

    async def last_discovered_at(
        self, server: str, *, session: AsyncSession | None = None
    ):
        async with self._scope(session) as current:
            return await current.scalar(
                select(func.max(McpToolVersionRow.discovered_at)).where(
                    McpToolVersionRow.server_name == server
                )
            )


class PgGrantRepo(PgRepoBase):
    async def get(
        self,
        tenant_id: str,
        server_name: str,
        *,
        session: AsyncSession | None = None,
    ) -> TenantGrant | None:
        async with self._scope(session) as current:
            row = await current.get(
                McpTenantGrantRow, (tenant_id, server_name)
            )
            return None if row is None else grant_from_mapping(_row_values(row))

    async def save(
        self, grant: TenantGrant, *, session: AsyncSession | None = None
    ) -> None:
        statement = _upsert(
            McpTenantGrantRow.__table__,
            grant_to_values(grant),
            [McpTenantGrantRow.tenant_id, McpTenantGrantRow.server_name],
        )
        async with self._scope(session) as current:
            await current.execute(statement)

    async def list_for_tenant(
        self, tenant_id: str, *, session: AsyncSession | None = None
    ) -> list[TenantGrant]:
        async with self._scope(session) as current:
            rows = (
                await current.execute(
                    select(McpTenantGrantRow).where(
                        McpTenantGrantRow.tenant_id == tenant_id
                    )
                )
            ).scalars().all()
            return [grant_from_mapping(_row_values(row)) for row in rows]

    async def list_for_server(
        self, server_name: str, *, session: AsyncSession | None = None
    ) -> list[TenantGrant]:
        async with self._scope(session) as current:
            rows = (
                await current.execute(
                    select(McpTenantGrantRow).where(
                        McpTenantGrantRow.server_name == server_name
                    )
                )
            ).scalars().all()
            return [grant_from_mapping(_row_values(row)) for row in rows]


class PgCredentialRepo(PgRepoBase):
    async def get(
        self,
        tenant_id: str,
        server_name: str,
        *,
        session: AsyncSession | None = None,
    ) -> EncryptedCredential | None:
        async with self._scope(session) as current:
            row = await current.get(
                McpCredentialRow, (tenant_id, server_name)
            )
            return (
                None
                if row is None
                else credential_from_mapping(_row_values(row))
            )

    async def put(
        self, credential: EncryptedCredential, *, session: AsyncSession | None = None
    ) -> None:
        statement = _upsert(
            McpCredentialRow.__table__,
            credential_to_values(credential),
            [McpCredentialRow.tenant_id, McpCredentialRow.server_name],
        )
        async with self._scope(session) as current:
            await current.execute(statement)