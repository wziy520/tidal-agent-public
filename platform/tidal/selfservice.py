"""User self-service models: personal access tokens and MCP connector configs.

Pure domain layer (no I/O, frozen models).  Both records are owned by exactly
one user; the API layer enforces ``owner_uid`` binding on every operation.
Tokens are persisted as SHA-256 hashes only -- the plaintext exists once, in
the creation response.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PAT_PREFIX = "pat_"
TOOL_NAME_PATTERN = r"^[A-Za-z0-9_.-]{1,128}$"

# Minimal scopes a PAT may carry.  The REST and MCP guards map operations onto
# exactly these names (Spec 11 section 2).
SCOPE_TASKS_READ = "tasks:read"
SCOPE_TASKS_WRITE = "tasks:write"
SCOPE_CREDENTIALS_READ = "credentials:read"
SCOPE_CREDENTIALS_WRITE = "credentials:write"
SCOPE_MCP_CONFIGURE = "mcp:configure"
SCOPE_SETTLEMENTS_READ = "settlements:read"
SCOPE_PATS_MANAGE = "pats:manage"

PAT_SCOPES = frozenset(
    {
        SCOPE_TASKS_READ,
        SCOPE_TASKS_WRITE,
        SCOPE_CREDENTIALS_READ,
        SCOPE_CREDENTIALS_WRITE,
        SCOPE_MCP_CONFIGURE,
        SCOPE_SETTLEMENTS_READ,
        SCOPE_PATS_MANAGE,
    }
)
DEFAULT_PAT_SCOPES: tuple[str, ...] = (SCOPE_TASKS_READ, SCOPE_TASKS_WRITE)

PAT_NAME_PATTERN = r"^[\w .:@/-]{1,100}$"
MAX_PAT_SCOPES = 20
MAX_MCP_TOOLS = 50

_TOOL_RE = re.compile(TOOL_NAME_PATTERN)


class PersonalAccessToken(BaseModel):
    """Hashed PAT record; ``token_hash`` never leaves the server."""

    model_config = ConfigDict(frozen=True)

    id: str
    owner_uid: str
    name: str
    token_hash: str
    scopes: tuple[str, ...] = ()
    tenant_id: str = ""
    role: str = "employee"
    expires_at: datetime | None = None
    last_used_at: datetime | None = None
    revoked: bool = False
    revoked_at: datetime | None = None
    created_at: datetime

    @field_validator("scopes")
    @classmethod
    def _validate_scopes(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        unknown = set(value) - PAT_SCOPES
        if unknown:
            raise ValueError(f"unknown PAT scopes: {sorted(unknown)}")
        return value

    @model_validator(mode="after")
    def _validate_timestamps(self) -> PersonalAccessToken:
        for name in ("expires_at", "last_used_at", "revoked_at", "created_at"):
            value = getattr(self, name)
            if value is not None and (
                value.tzinfo is None or value.utcoffset() is None
            ):
                raise ValueError(f"{name} must be timezone-aware")
        return self

    def is_active(self, now: datetime) -> bool:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        if self.revoked:
            return False
        return self.expires_at is None or self.expires_at > now

    def used(self, now: datetime) -> PersonalAccessToken:
        return self.model_copy(update={"last_used_at": now})

    def revoked_now(self, now: datetime) -> PersonalAccessToken:
        return self.model_copy(update={"revoked": True, "revoked_at": now})


class UserConnectorConfig(BaseModel):
    """One user's private binding of a connector + credential + tool allowlist."""

    model_config = ConfigDict(frozen=True)

    id: str
    owner_uid: str
    connector_id: str = Field(min_length=1, max_length=64)
    credential_id: str | None = None
    allowed_tools: tuple[str, ...] = ()
    defaults: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime | None = None

    @field_validator("allowed_tools")
    @classmethod
    def _validate_tools(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) > MAX_MCP_TOOLS:
            raise ValueError(f"at most {MAX_MCP_TOOLS} tools may be allowed")
        for tool in value:
            if not _TOOL_RE.fullmatch(tool):
                raise ValueError(f"invalid tool name: {tool!r}")
        return value

    def updated_with(
        self,
        *,
        now: datetime,
        credential_id: str | None,
        allowed_tools: tuple[str, ...],
        defaults: dict[str, Any],
    ) -> UserConnectorConfig:
        return self.model_copy(
            update={
                "credential_id": credential_id,
                "allowed_tools": allowed_tools,
                "defaults": dict(defaults),
                "updated_at": now,
            }
        )


class McpToolSelection(BaseModel):
    """Task parameter selecting one pinned connector tool (Spec 11 section 1)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    connector_id: str = Field(min_length=1, max_length=64)
    tool: str = Field(pattern=TOOL_NAME_PATTERN)
    args: dict[str, Any] = Field(default_factory=dict)


@runtime_checkable
class PatStore(Protocol):
    async def create(self, record: PersonalAccessToken) -> None: ...

    async def get(self, pat_id: str) -> PersonalAccessToken | None: ...

    async def get_by_hash(self, token_hash: str) -> PersonalAccessToken | None: ...

    async def list_by_owner(self, owner_uid: str) -> list[PersonalAccessToken]: ...

    async def save(self, record: PersonalAccessToken) -> None: ...

    async def revoke(
        self, pat_id: str, *, owner_uid: str | None, now: datetime
    ) -> PersonalAccessToken | None: ...

    async def revoke_prefix(
        self, owner_uid: str, *, reason: str, now: datetime
    ) -> int: ...


@runtime_checkable
class McpConfigStore(Protocol):
    async def save(self, config: UserConnectorConfig) -> None: ...

    async def get(self, config_id: str) -> UserConnectorConfig | None: ...

    async def get_by_connector(
        self, owner_uid: str, connector_id: str
    ) -> UserConnectorConfig | None: ...

    async def list_by_owner(self, owner_uid: str) -> list[UserConnectorConfig]: ...

    async def delete(self, config_id: str) -> None: ...