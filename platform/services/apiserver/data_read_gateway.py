"""PEP-4 data read gateway: row limits, column masking and fail-closed audit.

Every read/export is authorized against clearance, BU membership and project
grants, constrained to the caller's object-store prefix, and audited *before*
data is returned.  A denied request returns no rows; an audit outage turns an
otherwise allowed read into a failure (never an unaudited success).
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from tidal.errors import TidalError
from tidal.sovereignty import DataLevel, FlowSubject, level_rank

__all__ = [
    "DataReadAuditError",
    "DataReadGateway",
    "DataReadPolicy",
    "DataReadRequest",
    "DataReadResult",
    "ReadOperation",
    "ReadAuditSink",
]


class ReadOperation(str, Enum):  # noqa: UP042 - contract mandates str, Enum
    READ = "read"
    EXPORT = "export"


class DataReadAuditError(TidalError):
    """Audit write failed; the read must not be served."""

    code = "audit_unavailable"
    http_status = 503


class ReadAuditSink(Protocol):
    async def append(self, event: Mapping[str, Any]) -> None: ...


class DataReadRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    tenant_id: str = Field(min_length=1)
    level: DataLevel
    owner_bu: str = Field(min_length=1)
    project: str | None = None
    requested_prefix: str = ""
    columns: tuple[str, ...] = ()
    rows: tuple[dict[str, Any], ...] = ()
    max_rows: int = Field(default=1000, gt=0)
    operation: ReadOperation = ReadOperation.READ
    approval_id: str | None = None


class DataReadResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    allowed: bool
    reason: str
    rows: tuple[dict[str, Any], ...] = ()
    masked_columns: tuple[str, ...] = ()
    truncated: bool = False
    hard_deny: bool = False


class DataReadPolicy(BaseModel):
    model_config = ConfigDict(frozen=True)

    pii_columns: tuple[str, ...] = ("email", "phone", "id_number", "salary")
    mask_token: str = "***"
    max_rows_default: int = Field(default=1000, gt=0)
    export_requires_approval_levels: tuple[str, ...] = ("L3",)
    prefix_template: str = "tenants/{tenant_id}/"

    def required_prefix(self, tenant_id: str) -> str:
        return self.prefix_template.format(tenant_id=tenant_id)


def _denied(reason: str, *, hard: bool = False) -> DataReadResult:
    return DataReadResult(allowed=False, reason=reason, hard_deny=hard)


class DataReadGateway:
    def __init__(self, policy: DataReadPolicy, *, audit_sink: ReadAuditSink) -> None:
        self.policy = policy
        self.audit_sink = audit_sink

    async def read(
        self, subject: FlowSubject, request: DataReadRequest
    ) -> DataReadResult:
        result = self._decide(subject, request)
        event = self._event(subject, request, result)
        try:
            await self.audit_sink.append(event)
        except Exception as exc:  # noqa: BLE001 - audit outage must fail closed
            if result.allowed:
                raise DataReadAuditError(
                    "audit write failed; data read denied"
                ) from exc
            return result.model_copy(update={"reason": "audit_unavailable"})
        return result

    def _decide(
        self, subject: FlowSubject, request: DataReadRequest
    ) -> DataReadResult:
        if str(getattr(subject, "status", "active")).lower() != "active":
            return _denied("subject_inactive", hard=True)

        if level_rank(getattr(subject, "clearance", DataLevel.L1)) < level_rank(
            request.level
        ):
            return _denied("clearance_insufficient", hard=True)

        owner_bu = request.owner_bu
        subject_bu = getattr(subject, "bu", "")
        projects = frozenset(getattr(subject, "projects", frozenset()))
        if owner_bu != subject_bu and (
            request.project is None or request.project not in projects
        ):
            return _denied("cross_bu_denied", hard=True)

        prefix_reason = self._prefix_reason(request)
        if prefix_reason is not None:
            return _denied(prefix_reason, hard=True)

        export_reason = self._export_reason(request)
        if export_reason is not None:
            return _denied(
                export_reason,
                hard=export_reason in {"export_denied"},
            )

        limit = min(request.max_rows, self.policy.max_rows_default)
        truncated = len(request.rows) > limit
        rows = tuple(dict(row) for row in request.rows[:limit])
        masked = self._mask(rows, request)
        return DataReadResult(
            allowed=True,
            reason="allowed",
            rows=rows,
            masked_columns=masked,
            truncated=truncated,
        )

    def _prefix_reason(self, request: DataReadRequest) -> str | None:
        prefix = request.requested_prefix.strip()
        if not prefix or "\\" in prefix or "\x00" in prefix:
            return "prefix_denied"
        segments = [segment for segment in prefix.split("/") if segment]
        if any(segment in {"..", "."} for segment in segments):
            return "prefix_denied"
        required = self.policy.required_prefix(request.tenant_id)
        normalized = "/".join(segments)
        if not (normalized + "/").startswith(required):
            return "prefix_denied"
        return None

    def _export_reason(self, request: DataReadRequest) -> str | None:
        if request.operation is not ReadOperation.EXPORT:
            return None
        level = getattr(request.level, "value", str(request.level))
        if level == "L4":
            return "export_denied"
        if (
            level in self.policy.export_requires_approval_levels
            and not request.approval_id
        ):
            return "approval_required"
        return None

    def _mask(
        self, rows: tuple[dict[str, Any], ...], request: DataReadRequest
    ) -> tuple[str, ...]:
        if level_rank(request.level) < 2:
            return ()
        requested = set(request.columns)
        masked = tuple(
            column
            for column in self.policy.pii_columns
            if not requested or column in requested
        )
        if not masked:
            return ()
        for row in rows:
            for column in masked:
                if column in row:
                    row[column] = self.policy.mask_token
        return masked

    def _event(
        self,
        subject: FlowSubject,
        request: DataReadRequest,
        result: DataReadResult,
    ) -> dict[str, Any]:
        return {
            "action": "data.read"
            if request.operation is ReadOperation.READ
            else "data.export",
            "actor": getattr(subject, "uid", ""),
            "tenant_id": request.tenant_id,
            "level": getattr(request.level, "value", str(request.level)),
            "owner_bu": request.owner_bu,
            "project": request.project,
            "prefix": request.requested_prefix,
            "decision": "allow" if result.allowed else "deny",
            "reason": result.reason,
            "row_count": len(result.rows),
            "masked_columns": list(result.masked_columns),
            "truncated": result.truncated,
        }
