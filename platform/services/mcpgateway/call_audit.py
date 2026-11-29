"""Audit helpers for tool calls.

Denials are best-effort (the call is already rejected).  Allowed calls are
strict: if the audit append fails in ``closed`` mode the result is discarded
and the caller receives an internal error.
"""

from __future__ import annotations

from services.mcpgateway.errors import INTERNAL_ERROR, AuditUnavailable, JsonRpcError


class CallAuditor:
    def __init__(self, audit, metrics=None) -> None:  # noqa: ANN001
        self._audit = audit
        self._metrics = metrics

    async def deny(
        self,
        *,
        principal,
        server_name: str,
        tool_name: str,
        tool_uid: str,
        args_hash: str,
        reason: str,
        trace_id: str,
    ) -> None:
        try:
            await self._audit.record_call(
                trace_id=trace_id,
                principal=principal,
                server_name=server_name,
                tool_name=tool_name,
                tool_uid=tool_uid,
                args_hash=args_hash,
                decision="denied",
                deny_reason=reason,
            )
        except AuditUnavailable:
            return

    async def record_list(
        self,
        *,
        principal,
        server_name: str,
        tool_count: int,
        trace_id: str,
    ) -> bool:
        return await self._audit.record_list(
            trace_id=trace_id,
            principal=principal,
            server_name=server_name,
            tool_count=tool_count,
        )

    async def allowed(
        self,
        *,
        principal,
        server_name: str,
        tool_name: str,
        tool_uid: str,
        args_hash: str,
        trace_id: str,
        policy_version: str,
        upstream_status: int,
        latency_ms: int,
        result_bytes: int,
        meta: dict,
        phase: str = "",
    ) -> None:
        try:
            await self._audit.record_call(
                trace_id=trace_id,
                principal=principal,
                server_name=server_name,
                tool_name=tool_name,
                tool_uid=tool_uid,
                args_hash=args_hash,
                decision="allowed",
                policy_version=policy_version,
                upstream_status=upstream_status,
                latency_ms=latency_ms,
                result_bytes=result_bytes,
                redactions=int(meta.get("redactions", 0)),
                truncated=bool(meta.get("truncated", False)),
                estimated=False,
                phase=phase,
            )
        except AuditUnavailable as exc:
            raise JsonRpcError(
                INTERNAL_ERROR,
                "audit unavailable",
                data={"code": "AUDIT_UNAVAILABLE"},
            ) from exc