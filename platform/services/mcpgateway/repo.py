"""Repository protocols and guarded in-memory implementations.

Production wires PG adapters behind the same protocols (DDL in spec 2.2); the
gateway logic only depends on these shapes, which keeps unit tests offline.
"""

from __future__ import annotations

import asyncio
from typing import Protocol, runtime_checkable

from services.mcpgateway.schemas import (
    EncryptedCredential,
    McpServer,
    TenantGrant,
    ToolState,
    ToolVersion,
)


@runtime_checkable
class McpServerRepo(Protocol):
    async def get(self, name: str) -> McpServer | None: ...

    async def save(self, server: McpServer) -> None: ...

    async def list(
        self, page: int, limit: int, enabled: bool | None = None
    ) -> tuple[list[McpServer], int]: ...


@runtime_checkable
class ToolVersionRepo(Protocol):
    async def save(self, version: ToolVersion) -> None: ...

    async def get(self, server: str, tool: str, uid: str) -> ToolVersion | None: ...

    async def get_active(self, server: str, tool: str) -> ToolVersion | None: ...

    async def latest(self, server: str, tool: str) -> ToolVersion | None: ...

    async def list(
        self, server: str, state: ToolState | None = None
    ) -> list[ToolVersion]: ...

    async def last_discovered_at(self, server: str): ...


@runtime_checkable
class GrantRepo(Protocol):
    async def get(self, tenant_id: str, server_name: str) -> TenantGrant | None: ...

    async def save(self, grant: TenantGrant) -> None: ...

    async def list_for_tenant(self, tenant_id: str) -> list[TenantGrant]: ...

    async def list_for_server(self, server_name: str) -> list[TenantGrant]: ...


@runtime_checkable
class CredentialRepo(Protocol):
    async def get(self, tenant_id: str, server_name: str) -> EncryptedCredential | None: ...

    async def put(self, credential: EncryptedCredential) -> None: ...


class MemoryServerRepo:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._servers: dict[str, McpServer] = {}

    async def get(self, name: str) -> McpServer | None:
        async with self._lock:
            return self._servers.get(name)

    async def save(self, server: McpServer) -> None:
        async with self._lock:
            self._servers[server.name] = server

    async def list(
        self, page: int, limit: int, enabled: bool | None = None
    ) -> tuple[list[McpServer], int]:
        async with self._lock:
            servers = [
                server
                for server in self._servers.values()
                if enabled is None or server.enabled is enabled
            ]
        servers.sort(key=lambda server: (server.created_at, server.name))
        start = (page - 1) * limit
        return servers[start : start + limit], len(servers)


class MemoryToolVersionRepo:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._versions: dict[tuple[str, str, str], ToolVersion] = {}

    async def save(self, version: ToolVersion) -> None:
        async with self._lock:
            self._versions[(version.server_name, version.tool_name, version.tool_uid)] = version

    async def get(self, server: str, tool: str, uid: str) -> ToolVersion | None:
        async with self._lock:
            return self._versions.get((server, tool, uid))

    async def get_active(self, server: str, tool: str) -> ToolVersion | None:
        active = await self.list(server, ToolState.ACTIVE)
        for version in active:
            if version.tool_name == tool:
                return version
        return None

    async def latest(self, server: str, tool: str) -> ToolVersion | None:
        versions = [v for v in await self.list(server) if v.tool_name == tool]
        if not versions:
            return None
        return max(versions, key=lambda version: version.discovered_at)

    async def list(self, server: str, state: ToolState | None = None) -> list[ToolVersion]:
        async with self._lock:
            versions = [
                version
                for version in self._versions.values()
                if version.server_name == server and (state is None or version.state is state)
            ]
        versions.sort(key=lambda version: (version.discovered_at, version.tool_name))
        return versions

    async def last_discovered_at(self, server: str):
        versions = await self.list(server)
        if not versions:
            return None
        return max(version.discovered_at for version in versions)


class MemoryGrantRepo:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._grants: dict[tuple[str, str], TenantGrant] = {}

    async def get(self, tenant_id: str, server_name: str) -> TenantGrant | None:
        async with self._lock:
            return self._grants.get((tenant_id, server_name))

    async def save(self, grant: TenantGrant) -> None:
        async with self._lock:
            self._grants[(grant.tenant_id, grant.server_name)] = grant

    async def list_for_tenant(self, tenant_id: str) -> list[TenantGrant]:
        async with self._lock:
            return [g for g in self._grants.values() if g.tenant_id == tenant_id]

    async def list_for_server(self, server_name: str) -> list[TenantGrant]:
        async with self._lock:
            return [g for g in self._grants.values() if g.server_name == server_name]


class MemoryCredentialRepo:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._items: dict[tuple[str, str], EncryptedCredential] = {}

    async def get(self, tenant_id: str, server_name: str) -> EncryptedCredential | None:
        async with self._lock:
            return self._items.get((tenant_id, server_name))

    async def put(self, credential: EncryptedCredential) -> None:
        async with self._lock:
            self._items[(credential.tenant_id, credential.server_name)] = credential