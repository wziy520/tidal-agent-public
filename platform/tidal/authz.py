"""Policy decision contract: attributes, decision and engine port (E1).

This module is the stable boundary consumed by E2/E3/E4 and the four PEPs.
It is pure domain (no I/O).  Implementations live in ``services/policy``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tidal.errors import ForbiddenError, UpstreamError
from tidal.org import DataLevel, PrincipalAttributes


class Operations:
    """Stable operation names for the four E1 decision points."""

    TASK_SUBMIT = "task.submit"
    TASK_SCHEDULE = "task.schedule"
    DISTRIBUTION_DISPATCH = "distribution.dispatch"
    TOOL_CALL = "tool.call"
    CREDENTIAL_USE = "credential.use"
    DATA_READ = "data.read"
    EGRESS_CONNECT = "egress.connect"
    ORG_MANAGE = "org.manage"

    ALL = frozenset(
        {
            TASK_SUBMIT,
            TASK_SCHEDULE,
            DISTRIBUTION_DISPATCH,
            TOOL_CALL,
            CREDENTIAL_USE,
            DATA_READ,
            EGRESS_CONNECT,
            ORG_MANAGE,
        }
    )


class ResourceAttributes(BaseModel):
    """The object being accessed; never contains payload contents."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["task", "tool", "credential", "data", "distribution"]
    owner_bu: str | None = None
    project: str | None = None
    data_level: DataLevel = DataLevel.L2
    zone: str | None = None
    export_controlled: bool = False
    eccn: str | None = None
    need_to_know: bool = False
    template_id: str | None = None
    trust_level: str | None = None


class ActionAttributes(BaseModel):
    model_config = ConfigDict(frozen=True)

    operation: str = Field(min_length=1, max_length=64)
    task_type: str | None = None
    tool: str | None = None
    write: bool = False
    destination: str | None = None


class ContextAttributes(BaseModel):
    model_config = ConfigDict(frozen=True)

    window_open: bool = False
    headroom: float = Field(default=0.0, ge=0.0, le=1.0)
    ip_zone: str | None = None
    device_posture: str | None = None
    risk_score: int = Field(default=0, ge=0, le=100)
    request_ts: datetime

    @model_validator(mode="after")
    def _validate_clock(self) -> ContextAttributes:
        if self.request_ts.tzinfo is None or self.request_ts.utcoffset() is None:
            raise ValueError("request_ts must be timezone-aware")
        return self


class DecisionRequest(BaseModel):
    """Complete, self-contained policy question."""

    model_config = ConfigDict(frozen=True)

    request_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    operation: str = Field(min_length=1, max_length=64)
    subject: PrincipalAttributes
    resource: ResourceAttributes
    action: ActionAttributes
    context: ContextAttributes


class Decision(BaseModel):
    """Policy answer; ``hard_deny`` cannot be overridden by tenant policy."""

    model_config = ConfigDict(frozen=True)

    allowed: bool
    decision_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    policy_version: str = "builtin"
    policy_id: str = "default.deny"
    reason: str = "default_deny"
    obligations: tuple[str, ...] = ()
    hard_deny: bool = False

    def with_allowed(self, allowed: bool, *, reason: str | None = None) -> Decision:
        return self.model_copy(
            update={"allowed": allowed, "reason": reason or self.reason}
        )


@runtime_checkable
class PolicyEngine(Protocol):
    async def decide(self, req: DecisionRequest) -> Decision: ...


_DENY_CODES = {
    "export_control_denied": "export_control_denied",
    "clearance_insufficient": "policy_denied",
    "zone_mismatch": "policy_denied",
    "l4_no_egress": "sovereignty_violation",
    "egress_denied": "sovereignty_violation",
    "account_disabled": "policy_denied",
    "policy_unavailable": "policy_unavailable",
}


class PolicyDeniedError(ForbiddenError):
    """Raised by PEP guards when the decision does not allow the action."""

    def __init__(self, decision: Decision) -> None:
        self.decision = decision
        super().__init__(
            decision.reason,
            code=_DENY_CODES.get(decision.reason, "policy_denied"),
        )


class PolicyUnavailableError(UpstreamError):
    """Policy engine unreachable/undecryptable: fail closed."""

    code = "policy_unavailable"
    http_status = 503

    def __init__(self, message: str = "policy engine unavailable") -> None:
        super().__init__(message)