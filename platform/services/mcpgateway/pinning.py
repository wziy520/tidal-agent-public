"""Tool discovery, ``tool_uid`` pinning and schema-change freezing (spec 2.5).

First discovery produces PENDING snapshots.  Only an explicit admin approval
makes a tool ACTIVE; any upstream schema drift freezes the old snapshot and
fails calls closed until a new hash is approved.  This is the anti-rug-pull
control.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from services.mcpgateway.errors import (
    FORBIDDEN,
    TOOL_NOT_APPROVED,
    TOOL_SCHEMA_CHANGED,
    UPSTREAM_UNAVAILABLE,
    JsonRpcError,
)
from services.mcpgateway.hashing import canonical_json, schema_hash, tool_uid
from services.mcpgateway.repo import McpServerRepo, ToolVersionRepo
from services.mcpgateway.schemas import (
    TOOL_NAME_PATTERN,
    McpServer,
    ToolState,
    ToolVersion,
)
from tidal.errors import Conflict

_TOOL_NAME_RE = re.compile(TOOL_NAME_PATTERN)
ToolListFn = Callable[[McpServer], Awaitable[list[dict]]]


@dataclass(frozen=True)
class DiscoverResult:
    versions: tuple[ToolVersion, ...] = ()
    pending: tuple[str, ...] = ()
    frozen: tuple[str, ...] = ()


@dataclass(frozen=True)
class _ToolOutcome:
    version: ToolVersion
    pending: bool = False
    frozen: bool = False


class PinningService:
    def __init__(
        self,
        servers: McpServerRepo,
        versions: ToolVersionRepo,
        *,
        clock=None,  # noqa: ANN001
        auto_approve: bool = False,
        max_schema_bytes: int = 65_536,
        max_description_bytes: int = 8192,
        rediscover_s: int = 300,
        rediscover_timeout_s: float = 5.0,
    ) -> None:
        self._servers = servers
        self._versions = versions
        self._clock = clock or (lambda: datetime.now(UTC))
        self._auto_approve = auto_approve
        self._max_schema_bytes = max_schema_bytes
        self._max_description_bytes = max_description_bytes
        self._rediscover_s = rediscover_s
        self._rediscover_timeout_s = rediscover_timeout_s

    async def discover(self, server: McpServer, tools: list[dict]) -> DiscoverResult:
        now = self._clock()
        seen: set[str] = set()
        pending: list[str] = []
        frozen: list[str] = []
        versions: list[ToolVersion] = []
        for raw in tools:
            tool = self._valid_tool(raw, seen)
            if tool is None:
                continue
            seen.add(tool["name"])
            outcome = await self._apply_tool(server, tool, now)
            versions.append(outcome.version)
            if outcome.pending:
                pending.append(tool["name"])
            if outcome.frozen:
                frozen.append(tool["name"])
        # Defect 9: invalid, oversized or delisted tools must freeze the old
        # ACTIVE pin instead of being silently dropped (anti rug-pull).
        processed = {version.tool_name for version in versions}
        for name in await self._freeze_unlisted_active(server.name, processed):
            if name not in frozen:
                frozen.append(name)
        return DiscoverResult(tuple(versions), tuple(pending), tuple(frozen))

    async def _freeze_unlisted_active(
        self, server_name: str, keep: set[str]
    ) -> list[str]:
        """Block every ACTIVE pin absent from the current discovery result."""

        frozen: list[str] = []
        for version in await self._versions.list(server_name, ToolState.ACTIVE):
            if version.tool_name in keep:
                continue
            await self._versions.save(
                version.model_copy(update={"state": ToolState.BLOCKED})
            )
            frozen.append(version.tool_name)
        return frozen

    async def _apply_tool(
        self, server: McpServer, tool: dict, now: datetime
    ) -> _ToolOutcome:
        name = tool["name"]
        s_hash = schema_hash(tool)
        uid = tool_uid(server.name, name, s_hash)
        active = await self._versions.get_active(server.name, name)
        if active is not None and active.tool_uid == uid:
            return _ToolOutcome(await self._refresh(active, now), pending=False, frozen=False)
        existing = await self._versions.get(server.name, name, uid)
        if existing is not None:
            if existing.state is ToolState.PENDING:
                refreshed = await self._refresh(existing, now)
                return _ToolOutcome(refreshed, pending=True, frozen=False)
            return _ToolOutcome(existing, pending=False, frozen=False)
        frozen = active is not None
        if active is not None:
            await self._versions.save(
                active.model_copy(update={"state": ToolState.BLOCKED})
            )
        state = ToolState.ACTIVE if self._auto_approve and active is None else ToolState.PENDING
        version = await self._create_version(server, tool, uid, s_hash, state, now)
        if state is ToolState.ACTIVE:
            await self._snapshot(server.name, name, uid, now)
        return _ToolOutcome(version, pending=state is ToolState.PENDING, frozen=frozen)

    async def _refresh(self, version: ToolVersion, now: datetime) -> ToolVersion:
        refreshed = version.model_copy(update={"discovered_at": now})
        await self._versions.save(refreshed)
        return refreshed

    async def _create_version(
        self,
        server: McpServer,
        tool: dict,
        uid: str,
        s_hash: str,
        state: ToolState,
        now: datetime,
    ) -> ToolVersion:
        version = ToolVersion(
            server_name=server.name,
            tool_name=tool["name"],
            tool_uid=uid,
            schema_hash=s_hash,
            schema_doc=tool,
            state=state,
            approved_by="auto" if state is ToolState.ACTIVE else None,
            approved_at=now if state is ToolState.ACTIVE else None,
            discovered_at=now,
        )
        await self._versions.save(version)
        return version

    def _valid_tool(self, raw: object, seen: set[str]) -> dict | None:
        if not isinstance(raw, dict):
            return None
        name = raw.get("name")
        if not isinstance(name, str) or not _TOOL_NAME_RE.match(name) or name in seen:
            return None
        description = raw.get("description")
        if isinstance(description, str) and len(description.encode()) > self._max_description_bytes:
            return None
        try:
            doc = json.loads(json.dumps(raw, ensure_ascii=False))
        except (TypeError, ValueError):
            return None
        if len(canonical_json(doc)) > self._max_schema_bytes:
            return None
        return doc

    async def approve(
        self,
        server: McpServer,
        tool_name: str,
        uid: str,
        *,
        approved_by: str,
    ) -> ToolVersion:
        candidate = await self._versions.get(server.name, tool_name, uid)
        latest = await self._versions.latest(server.name, tool_name)
        if (
            candidate is None
            or latest is None
            or latest.tool_uid != uid
            or candidate.state is not ToolState.PENDING
        ):
            raise Conflict(f"approval target {uid!r} is stale or unknown")
        now = self._clock()
        for other in await self._versions.list(server.name):
            if (
                other.tool_name == tool_name
                and other.tool_uid != uid
                and other.state is not ToolState.REVOKED
            ):
                await self._versions.save(
                    other.model_copy(update={"state": ToolState.REVOKED})
                )
        activated = candidate.model_copy(
            update={"state": ToolState.ACTIVE, "approved_by": approved_by, "approved_at": now}
        )
        await self._versions.save(activated)
        await self._snapshot(server.name, tool_name, uid, now)
        return activated

    async def revoke(
        self, server: McpServer, tool_name: str, uid: str | None, *, actor: str
    ) -> ToolVersion:
        active = await self._versions.get_active(server.name, tool_name)
        if active is None or (uid is not None and active.tool_uid != uid):
            raise Conflict(f"tool {tool_name!r} has no matching active version")
        revoked = active.model_copy(update={"state": ToolState.REVOKED})
        await self._versions.save(revoked)
        fresh = await self._servers.get(server.name)
        if fresh is not None:
            hashes = {k: v for k, v in fresh.tool_hashes.items() if k != tool_name}
            await self._servers.save(
                fresh.model_copy(
                    update={
                        "tool_hashes": hashes,
                        "version": fresh.version + 1,
                        "updated_at": self._clock(),
                    }
                )
            )
        return revoked

    async def active_tools(self, server_name: str) -> list[ToolVersion]:
        return await self._versions.list(server_name, ToolState.ACTIVE)

    async def verify_call(self, server: McpServer, tool_name: str) -> ToolVersion:
        active = await self._versions.get_active(server.name, tool_name)
        if active is not None:
            pinned = server.tool_hashes.get(tool_name)
            # A missing snapshot is a deny, not a bypass: historical or
            # hand-inserted ACTIVE rows must not silently skip pinning.
            if active.state is not ToolState.ACTIVE or pinned != active.tool_uid:
                raise JsonRpcError(
                    TOOL_SCHEMA_CHANGED, f"tool {tool_name!r} pin is not valid"
                )
            return active
        blocked = [
            version
            for version in await self._versions.list(server.name, ToolState.BLOCKED)
            if version.tool_name == tool_name
        ]
        if blocked:
            raise JsonRpcError(TOOL_SCHEMA_CHANGED, f"tool {tool_name!r} is frozen")
        latest = await self._versions.latest(server.name, tool_name)
        if latest is not None:
            raise JsonRpcError(TOOL_NOT_APPROVED, f"tool {tool_name!r} is not approved")
        raise JsonRpcError(FORBIDDEN, f"tool {tool_name!r} is not allowed")

    async def discovery_due(self, server: McpServer) -> bool:
        """True when the next ``ensure_fresh`` will call the upstream."""

        last = await self._versions.last_discovered_at(server.name)
        now = self._clock()
        return last is None or (now - last).total_seconds() >= self._rediscover_s

    async def ensure_fresh(self, server: McpServer, list_fn: ToolListFn) -> list[ToolVersion]:
        last = await self._versions.last_discovered_at(server.name)
        now = self._clock()
        if last is None or (now - last).total_seconds() >= self._rediscover_s:
            try:
                tools = await asyncio.wait_for(
                    list_fn(server), timeout=self._rediscover_timeout_s
                )
            except Exception as exc:  # noqa: BLE001 - fail closed on any discovery error
                raise JsonRpcError(
                    UPSTREAM_UNAVAILABLE, "upstream tool discovery failed"
                ) from exc
            result = await self.discover(server, tools)
            if result.frozen:
                raise JsonRpcError(
                    TOOL_SCHEMA_CHANGED, "upstream tool definitions changed"
                )
        return await self.active_tools(server.name)

    async def _snapshot(self, server_name: str, tool_name: str, uid: str, now: datetime) -> None:
        server = await self._servers.get(server_name)
        if server is None:
            return
        hashes = {**server.tool_hashes, tool_name: uid}
        await self._servers.save(
            server.model_copy(
                update={
                    "tool_hashes": hashes,
                    "version": server.version + 1,
                    "updated_at": now,
                }
            )
        )