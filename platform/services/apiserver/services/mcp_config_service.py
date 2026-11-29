"""User MCP connector self-service orchestration (Spec 11 section 1).

REST routers and the platform MCP server share this layer; no business logic
is duplicated.  Every read/write is owner-scoped, credential references are
validated against the caller's vault metadata and tool selections are checked
against the catalog allowlist before a task is queued.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from pydantic import ValidationError as PydanticValidationError

from services.apiserver.auth.jwt import Principal
from services.apiserver.mcp_catalog import catalog_view, get_connector, tool_level
from services.apiserver.services.audit_service import AuditService
from services.apiserver.services.credential_service import CredentialService
from services.apiserver.settings import APISettings
from services.mcpgateway.hashing import schema_hash as tool_schema_hash
from services.mcpgateway.hashing import tool_uid as make_tool_uid
from services.policy.client import PolicyClient
from services.policy.peps import decide_tool_call
from tidal.authz import PolicyDeniedError
from tidal.distribution import CredentialPurpose
from tidal.errors import (
    Conflict,
    ForbiddenError,
    NotFound,
    UpstreamError,
    ValidationError,
)
from tidal.principal import build_principal
from tidal.selfservice import (
    McpConfigStore,
    McpToolSelection,
    UserConnectorConfig,
)


@runtime_checkable
class ToolDiscovery(Protocol):
    async def list_tools(
        self, *, connector_id: str, server_name: str, principal: Principal
    ) -> list[dict[str, Any]]: ...


class RegistryToolDiscovery:
    """Discover through the mcp-gateway registry/pinning service."""

    def __init__(self, admin) -> None:  # noqa: ANN001 - McpAdminService facade
        self._admin = admin

    @property
    def admin(self):  # noqa: ANN201 - optional registry facade
        return self._admin

    async def list_tools(
        self, *, connector_id: str, server_name: str, principal: Principal
    ) -> list[dict[str, Any]]:
        del connector_id, principal
        if self._admin is None:
            raise UpstreamError("mcp tool discovery is not configured")
        try:
            await self._admin.discover(server_name)
        except NotFound as exc:
            raise NotFound(f"connector {server_name!r} is not registered") from exc
        from services.mcpgateway.schemas import ToolState

        return await self._admin.tools(server_name, ToolState.ACTIVE)


class McpConfigService:
    def __init__(
        self,
        store: McpConfigStore | None,
        settings: APISettings,
        *,
        credentials: CredentialService | None = None,
        policy_client: PolicyClient | None = None,
        audit: AuditService | None = None,
        discovery: ToolDiscovery | None = None,
        admin=None,  # noqa: ANN001 - optional registry facade
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._settings = settings
        self._credentials = credentials
        self._policy_client = policy_client
        self._audit = audit
        self._discovery = discovery or (
            RegistryToolDiscovery(admin) if admin is not None else None
        )
        self._admin = admin or getattr(self._discovery, "admin", None)
        self._clock = clock

    # --- catalog / listing --------------------------------------------------
    async def catalog(
        self, *, category: str | None = None, priority: str | None = None
    ) -> dict[str, Any]:
        registered: set[str] = set()
        if self._admin is not None:
            servers, _total = await self._admin.list(
                page=1, limit=200, enabled=None
            )
            registered = {
                str(server.get("name")) for server in servers if server.get("name")
            }
        rows = catalog_view(
            category=category, priority=priority, registered=registered
        )
        return {
            "connectors": rows,
            "total": len(rows),
            "registered_servers": sorted(registered),
        }

    async def list(self, *, principal: Principal) -> list[UserConnectorConfig]:
        return await self._require_store().list_by_owner(principal.uid)

    async def get(
        self, *, principal: Principal, config_id: str
    ) -> UserConnectorConfig:
        return await self._owned(principal, config_id)

    # --- create / update / delete ------------------------------------------
    async def create(
        self,
        *,
        principal: Principal,
        connector_id: str,
        credential_id: str | None = None,
        allowed_tools: Iterable[str] | None = None,
        defaults: dict[str, Any] | None = None,
        request_id: str = "",
    ) -> UserConnectorConfig:
        store = self._require_store()
        connector = get_connector(connector_id)
        if connector is None:
            raise NotFound(f"connector {connector_id!r} not found")
        tools = self._validate_tools(connector_id, allowed_tools)
        await self._validate_credential(principal, credential_id)
        existing = await store.get_by_connector(principal.uid, connector_id)
        if existing is not None:
            raise Conflict(
                f"connector {connector_id!r} is already configured; update it instead"
            )
        owned = await store.list_by_owner(principal.uid)
        if len(owned) >= self._settings.mcp_config_max_per_user:
            raise Conflict(
                f"at most {self._settings.mcp_config_max_per_user} connector "
                "configs are allowed"
            )
        now = self._now()
        config = UserConnectorConfig(
            id=uuid.uuid4().hex,
            owner_uid=principal.uid,
            connector_id=connector_id,
            credential_id=credential_id,
            allowed_tools=tools,
            defaults=dict(defaults or {}),
            created_at=now,
            updated_at=now,
        )
        await store.save(config)
        await self._audit_event(
            principal,
            action="mcp.connector_configured",
            resource_id=config.id,
            payload={
                "connector_id": connector_id,
                "credential_bound": credential_id is not None,
                "allowed_tools": list(tools),
            },
            request_id=request_id,
        )
        return config

    async def update(
        self,
        *,
        principal: Principal,
        config_id: str,
        credential_id: str | None = None,
        allowed_tools: Iterable[str] | None = None,
        defaults: dict[str, Any] | None = None,
        request_id: str = "",
    ) -> UserConnectorConfig:
        current = await self._owned(principal, config_id)
        tools = (
            self._validate_tools(current.connector_id, allowed_tools)
            if allowed_tools is not None
            else current.allowed_tools
        )
        credential = (
            credential_id if credential_id is not None else current.credential_id
        )
        await self._validate_credential(principal, credential)
        updated = current.updated_with(
            now=self._now(),
            credential_id=credential,
            allowed_tools=tools,
            defaults=defaults if defaults is not None else current.defaults,
        )
        await self._require_store().save(updated)
        await self._audit_event(
            principal,
            action="mcp.connector_updated",
            resource_id=updated.id,
            payload={
                "connector_id": updated.connector_id,
                "credential_bound": updated.credential_id is not None,
                "allowed_tools": list(updated.allowed_tools),
            },
            request_id=request_id,
        )
        return updated

    async def delete(
        self, *, principal: Principal, config_id: str, request_id: str = ""
    ) -> UserConnectorConfig:
        current = await self._owned(principal, config_id)
        await self._require_store().delete(config_id)
        await self._audit_event(
            principal,
            action="mcp.connector_deleted",
            resource_id=config_id,
            payload={"connector_id": current.connector_id},
            request_id=request_id,
        )
        return current

    # --- tool discovery -----------------------------------------------------
    async def tools(
        self, *, principal: Principal, config_id: str
    ) -> dict[str, Any]:
        config = await self._owned(principal, config_id)
        connector = get_connector(config.connector_id)
        if connector is None:
            raise NotFound(f"connector {config.connector_id!r} not found")
        if self._discovery is None:
            raise UpstreamError("mcp tool discovery is not configured")
        raw_tools = await self._discovery.list_tools(
            connector_id=config.connector_id,
            server_name=connector.server_name,
            principal=principal,
        )
        tools = [
            self._pin_tool(connector.server_name, tool, config)
            for tool in raw_tools
            if isinstance(tool, dict) and tool.get("name")
        ]
        return {
            "config_id": config.id,
            "connector_id": config.connector_id,
            "server_name": connector.server_name,
            "discovered_at": self._now().isoformat(),
            "tools": tools,
            "tool_count": len(tools),
        }

    @staticmethod
    def _pin_tool(
        server_name: str, tool: dict[str, Any], config: UserConnectorConfig
    ) -> dict[str, Any]:
        name = str(tool["name"])
        schema_hash = tool.get("schema_hash")
        if not isinstance(schema_hash, str) or not schema_hash:
            schema_hash = tool_schema_hash(tool)
        tool_uid = tool.get("tool_uid")
        if not isinstance(tool_uid, str) or not tool_uid:
            tool_uid = make_tool_uid(server_name, name, schema_hash)
        schema_doc = tool.get("schema_doc")
        if not isinstance(schema_doc, dict):
            schema_doc = {}
        state = str(tool.get("state") or "ACTIVE").upper()
        pinned_status = (
            state if state in {"ACTIVE", "PENDING", "CHANGED"} else "ACTIVE"
        )
        level = str(tool.get("level") or "")
        if level not in {"L1", "L2", "L3"}:
            level = tool_level(name)
        description = tool.get("description") or schema_doc.get("description") or ""
        return {
            "name": name,
            "description": str(description),
            "input_schema": (
                tool.get("inputSchema")
                or tool.get("input_schema")
                or schema_doc.get("inputSchema")
                or {}
            ),
            "schema_hash": schema_hash,
            "tool_uid": tool_uid,
            "level": level,
            "state": state,
            "pinned_status": pinned_status,
            "allowed": name in config.allowed_tools,
        }

    # --- task submission guard ---------------------------------------------
    def _validate_tools(
        self, connector_id: str, allowed_tools: Iterable[str] | None
    ) -> tuple[str, ...]:
        connector = get_connector(connector_id)
        if connector is None:
            raise NotFound(f"connector {connector_id!r} not found")
        requested = tuple(dict.fromkeys(str(tool) for tool in (allowed_tools or ())))
        if not requested:
            raise ValidationError("at least one tool must be allowed")
        if len(requested) > self._settings.mcp_config_max_tools:
            raise ValidationError(
                f"at most {self._settings.mcp_config_max_tools} tools may be allowed"
            )
        unknown = [tool for tool in requested if tool not in connector.tools]
        if unknown:
            raise ValidationError(
                f"tools are not part of connector {connector_id!r}: {unknown}"
            )
        return requested

    async def _validate_credential(
        self, principal: Principal, credential_id: str | None
    ) -> None:
        if credential_id is None:
            return
        if self._credentials is None:
            raise UpstreamError("credential vault is not configured")
        credentials = await self._credentials.list(principal=principal)
        match = next(
            (item for item in credentials if item.id == credential_id), None
        )
        if match is None:
            raise ForbiddenError(
                "credential does not belong to the user", code="credential_forbidden"
            )
        if match.purpose is not CredentialPurpose.MCP:
            raise ValidationError("connector credentials must use purpose 'mcp'")
        if match.status != "active":
            raise ValidationError("credential is not active")

    async def _owned(
        self, principal: Principal, config_id: str
    ) -> UserConnectorConfig:
        store = self._require_store()
        config = await store.get(config_id)
        if config is None:
            raise NotFound("connector configuration not found")
        if config.owner_uid != principal.uid:
            raise ForbiddenError(
                "connector configuration belongs to another user",
                code="connector_forbidden",
            )
        return config

    def _require_store(self) -> McpConfigStore:
        if self._store is None:
            raise UpstreamError("user MCP configuration store is not configured")
        return self._store

    def _now(self) -> datetime:
        if self._clock is not None:
            return self._clock()
        return datetime.now().astimezone()

    async def _audit_event(
        self,
        principal: Principal,
        *,
        action: str,
        resource_id: str,
        payload: dict[str, Any],
        request_id: str,
    ) -> None:
        if self._audit is None:
            return
        await self._audit.append(
            tenant_id=principal.tenant_id,
            actor=principal.uid,
            action=action,
            resource_type="mcp_connector",
            resource_id=resource_id,
            payload=payload,
            request_id=request_id,
        )


class McpToolGuard:
    """Validate ``Task.params.mcp_tools`` before the task row is written."""

    def __init__(
        self,
        store: McpConfigStore | None,
        *,
        policy_client: PolicyClient | None = None,
        audit: AuditService | None = None,
    ) -> None:
        self._store = store
        self._policy_client = policy_client
        self._audit = audit

    async def validate_submission(
        self,
        *,
        principal: Principal,
        params: dict[str, Any],
        now: datetime,
        request_id: str = "",
    ) -> None:
        raw_selections = params.get("mcp_tools") or []
        if not isinstance(raw_selections, list):
            raise ValidationError("mcp_tools must be a list")
        if not raw_selections:
            return
        if self._store is None:
            raise UpstreamError("user MCP configuration store is not configured")
        selections: list[McpToolSelection] = []
        for raw in raw_selections:
            try:
                selections.append(McpToolSelection.model_validate(raw))
            except PydanticValidationError as exc:
                raise ValidationError(f"invalid mcp_tools entry: {exc}") from exc
        configs = await self._store.list_by_owner(principal.uid)
        by_connector: dict[str, list[UserConnectorConfig]] = {}
        for config in configs:
            by_connector.setdefault(config.connector_id, []).append(config)
        for selection in selections:
            owned = by_connector.get(selection.connector_id)
            if not owned:
                raise ForbiddenError(
                    f"connector {selection.connector_id!r} is not configured "
                    "for this user",
                    code="connector_forbidden",
                )
            if not any(
                selection.tool in config.allowed_tools for config in owned
            ):
                raise ForbiddenError(
                    f"tool {selection.tool!r} is not in the connector allowlist",
                    code="tool_not_allowed",
                )
            if self._policy_client is not None:
                subject = build_principal(
                    uid=principal.uid, now=now, role=principal.role
                )
                decision = await decide_tool_call(
                    self._policy_client,
                    subject=subject,
                    tool=f"{selection.connector_id}:{selection.tool}",
                    now=now,
                )
                if not decision.allowed:
                    await self._audit_denial(
                        principal, decision, selection, request_id
                    )
                    raise PolicyDeniedError(decision)
        if self._audit is not None:
            await self._audit.append(
                tenant_id=principal.tenant_id,
                actor=principal.uid,
                action="mcp.tools_selected",
                resource_type="task",
                resource_id=None,
                payload={
                    "selections": [
                        {
                            "connector_id": item.connector_id,
                            "tool": item.tool,
                        }
                        for item in selections
                    ]
                },
                request_id=request_id,
            )

    async def _audit_denial(
        self,
        principal: Principal,
        decision,
        selection: McpToolSelection,
        request_id: str,
    ) -> None:
        if self._audit is None:
            return
        await self._audit.append(
            tenant_id=principal.tenant_id,
            actor=principal.uid,
            action="policy.denied",
            resource_type="tool",
            resource_id=f"{selection.connector_id}:{selection.tool}",
            payload={
                "operation": "tool.call",
                "policy_id": decision.policy_id,
                "policy_version": decision.policy_version,
                "reason": decision.reason,
                "hard_deny": decision.hard_deny,
            },
            request_id=request_id,
        )