"""Registry CRUD with SSRF validation, optimistic locking and grant downgrades."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError as PydanticValidationError

from services.mcpgateway.repo import GrantRepo, McpServerRepo
from services.mcpgateway.schemas import (
    LEVELS,
    GrantUpsert,
    McpServer,
    McpServerCreate,
    McpServerPatch,
    TenantGrant,
    grant_view,
    server_view,
)
from services.mcpgateway.ssrf import SsrfValidator
from tidal.errors import Conflict, NotFound, ValidationError


class RegistryService:
    def __init__(
        self,
        servers: McpServerRepo,
        grants: GrantRepo,
        validator: SsrfValidator,
        *,
        clock=None,  # noqa: ANN001
    ) -> None:
        self._servers = servers
        self._grants = grants
        self._validator = validator
        self._clock = clock or (lambda: datetime.now(UTC))

    async def create(
        self, payload: McpServerCreate | dict[str, Any], *, actor: str
    ) -> dict[str, Any]:
        payload = _validate_create(payload)
        if await self._servers.get(payload.name) is not None:
            raise Conflict(f"server {payload.name!r} already exists")
        await self._validate_base_url(payload.base_url)
        now = self._clock()
        server = McpServer(
            **payload.model_dump(),
            version=1,
            created_by=actor,
            created_at=now,
            updated_at=now,
        )
        _check_levels(server.tool_allowlist)
        await self._servers.save(server)
        return server_view(server)

    async def get(self, name: str) -> dict[str, Any]:
        return server_view(await self._require(name))

    async def list(
        self, *, page: int, limit: int, enabled: bool | None = None
    ) -> tuple[list[dict[str, Any]], int]:
        if page < 1 or limit < 1:
            raise ValidationError("page and limit must be >= 1")
        servers, total = await self._servers.list(page, limit, enabled)
        return [server_view(server) for server in servers], total

    async def patch(
        self,
        name: str,
        changes: dict[str, Any],
        *,
        if_match: int | None,
        actor: str,
    ) -> dict[str, Any]:
        current = await self._require(name)
        if if_match is not None and if_match != current.version:
            raise Conflict(
                f"version mismatch for {name!r}: expected {current.version}, got {if_match}"
            )
        try:
            patch = McpServerPatch(**changes)
        except PydanticValidationError as exc:
            raise ValidationError(f"invalid server patch: {exc}") from exc
        updates = patch.model_dump(exclude_unset=True)
        if "base_url" in updates and updates["base_url"] is not None:
            await self._validate_base_url(updates["base_url"])
        if "tool_allowlist" in updates and updates["tool_allowlist"] is not None:
            _check_levels(updates["tool_allowlist"])
        if "visible_tenants" in updates and updates["visible_tenants"] is not None:
            updates["visible_tenants"] = tuple(updates["visible_tenants"])
        updated = current.model_copy(
            update={
                **updates,
                "version": current.version + 1,
                "updated_at": self._clock(),
                "created_by": current.created_by,
            }
        )
        await self._servers.save(updated)
        return server_view(updated)

    async def delete(self, name: str, *, actor: str) -> None:
        current = await self._require(name)
        grants = await self._grants.list_for_server(name)
        if grants:
            raise Conflict("server still has tenant grants; disable it instead")
        if current.enabled:
            await self._servers.save(
                current.model_copy(
                    update={
                        "enabled": False,
                        "version": current.version + 1,
                        "updated_at": self._clock(),
                    }
                )
            )

    async def set_grant(
        self, server_name: str, grant: GrantUpsert, *, actor: str
    ) -> dict[str, Any]:
        server = await self._require(server_name)
        for tool, level in grant.tool_levels.items():
            server_level = server.tool_allowlist.get(tool)
            if server_level is None:
                raise ValidationError(f"tool {tool!r} is not allowed by the server")
            if server_level == "L0":
                raise ValidationError(f"tool {tool!r} is permanently disabled (L0)")
            if _rank(level) > _rank(server_level):
                raise ValidationError(
                    f"grant level {level} exceeds server level {server_level} for {tool!r}"
                )
        existing = await self._grants.get(grant.tenant_id, server_name)
        now = self._clock()
        record = TenantGrant(
            tenant_id=grant.tenant_id,
            server_name=server_name,
            enabled=grant.enabled,
            tool_levels=dict(grant.tool_levels),
            created_by=existing.created_by if existing else actor,
            created_at=existing.created_at if existing else now,
        )
        await self._grants.save(record)
        return grant_view(record)

    async def get_grant(self, tenant_id: str, server_name: str) -> dict[str, Any]:
        grant = await self._grants.get(tenant_id, server_name)
        if grant is None:
            raise NotFound(f"no grant for tenant {tenant_id!r} on {server_name!r}")
        return grant_view(grant)

    async def grants_for_tenant(self, tenant_id: str) -> list[TenantGrant]:
        return await self._grants.list_for_tenant(tenant_id)

    async def server_record(self, name: str) -> McpServer:
        return await self._require(name)

    async def grant_record(self, tenant_id: str, server_name: str) -> TenantGrant | None:
        return await self._grants.get(tenant_id, server_name)

    async def _require(self, name: str) -> McpServer:
        server = await self._servers.get(name)
        if server is None:
            raise NotFound(f"server {name!r} not found")
        return server

    async def _validate_base_url(self, base_url: str) -> None:
        await self._validator.validate(base_url)


def _validate_create(payload: McpServerCreate | dict[str, Any]) -> McpServerCreate:
    if isinstance(payload, McpServerCreate):
        return payload
    try:
        return McpServerCreate.model_validate(payload)
    except PydanticValidationError as exc:
        raise ValidationError(f"invalid server definition: {exc}") from exc


def _check_levels(allowlist: dict[str, str]) -> None:
    for tool, level in allowlist.items():
        if level not in LEVELS:
            raise ValidationError(f"invalid level {level!r} for tool {tool!r}")


def _rank(level: str) -> int:
    return LEVELS.index(level)