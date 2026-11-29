"""Synchronous audit writer with fail-closed semantics (spec 2.6).

Only hashes and summaries are stored: raw tool arguments and results must
never reach the audit store.  Chain hashing is owned by ``AuditRepo``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from services.mcpgateway.errors import AuditUnavailable
from tidal.models import AuditEntry

CALL_ACTION = "mcp.tools.call"
LIST_ACTION = "mcp.tools.list"
DISCOVERY_ACTION = "mcp.tools.discovery"


class AuditWriter:
    def __init__(self, repo, *, fail_mode: str = "closed", clock=None, metrics=None) -> None:  # noqa: ANN001
        self._repo = repo
        self._fail_mode = fail_mode
        self._clock = clock or (lambda: datetime.now(UTC))
        self._metrics = metrics

    async def record_call(
        self,
        *,
        trace_id: str,
        principal,
        server_name: str,
        tool_name: str,
        tool_uid: str,
        args_hash: str,
        decision: str,
        deny_reason: str | None = None,
        policy_version: str = "",
        upstream_status: int | None = None,
        latency_ms: int = 0,
        result_bytes: int = 0,
        redactions: int = 0,
        truncated: bool = False,
        estimated: bool = False,
        phase: str = "",
    ) -> None:
        payload = {
            "trace_id": trace_id,
            "tenant_id": principal.tenant_id,
            "user_id": principal.uid,
            "task_id": getattr(principal, "task_id", None),
            "server_name": server_name,
            "tool_name": tool_name,
            "tool_uid": tool_uid,
            "args_hash": args_hash,
            "decision": decision,
            "deny_reason": deny_reason,
            "policy_version": policy_version,
            "upstream_status": upstream_status,
            "latency_ms": latency_ms,
            "result_bytes": result_bytes,
            "redactions": redactions,
            "truncated": truncated,
            "estimated": estimated,
        }
        if phase:
            payload["phase"] = phase
        entry = self._entry(principal, CALL_ACTION, f"{server_name}:{tool_name}", payload)
        await self._append(entry, server_name, required=True)

    async def record_list(
        self,
        *,
        trace_id: str,
        principal,
        server_name: str,
        tool_count: int,
    ) -> bool:
        payload = {
            "trace_id": trace_id,
            "tenant_id": principal.tenant_id,
            "user_id": principal.uid,
            "server_name": server_name,
            "tool_count": tool_count,
            "decision": "allowed",
        }
        entry = self._entry(principal, LIST_ACTION, server_name, payload)
        return await self._append(entry, server_name, required=False)

    async def record_discovery(
        self,
        *,
        trace_id: str,
        principal,
        server_name: str,
        discovered: list[str],
        frozen: list[str],
    ) -> bool:
        payload = {
            "trace_id": trace_id,
            "tenant_id": principal.tenant_id,
            "user_id": principal.uid,
            "server_name": server_name,
            "discovered": sorted(discovered),
            "frozen": sorted(frozen),
            "decision": "allowed",
        }
        entry = self._entry(principal, DISCOVERY_ACTION, server_name, payload)
        return await self._append(entry, server_name, required=False)

    def _entry(self, principal, action: str, target: str, payload: dict[str, Any]) -> AuditEntry:
        return AuditEntry(
            entry_id=uuid.uuid4().hex,
            tenant_id=principal.tenant_id,
            actor=principal.uid,
            action=action,
            target=target,
            payload=payload,
            ts=self._clock(),
        )

    async def _append(self, entry: AuditEntry, server_name: str, *, required: bool) -> bool:
        try:
            await self._repo.append(entry)
            return True
        except Exception as exc:  # noqa: BLE001 - policy decides the outcome
            if self._metrics is not None:
                self._metrics.audit_failure(server_name)
            if required and self._fail_mode == "closed":
                raise AuditUnavailable("audit store unavailable") from exc
            return False