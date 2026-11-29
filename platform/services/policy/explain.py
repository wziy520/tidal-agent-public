"""Explainable policy decisions without leaking other subjects' attributes."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from tidal.authz import Decision, DecisionRequest

_MISSING_BY_REASON: dict[str, tuple[str, ...]] = {
    "clearance_insufficient": ("clearance",),
    "project_not_granted": ("project_grant",),
    "need_to_know_missing": ("need_to_know",),
    "export_control_denied": ("export_license",),
    "zone_mismatch": ("zone",),
    "role_required": ("rbac_role",),
    "account_disabled": ("active_account",),
    "account_suspended": ("active_account",),
    "tool_not_allowed": ("tool_allowlist",),
    "destination_required": ("destination",),
    "tool_required": ("tool",),
    "policy_unavailable": ("policy_engine",),
}


class PolicyExplanation(BaseModel):
    model_config = ConfigDict(frozen=True)

    allowed: bool
    decision_id: str
    policy_id: str
    policy_version: str
    reason: str
    hard_deny: bool = False
    obligations: tuple[str, ...] = ()
    missing_attributes: tuple[str, ...] = ()
    shadow: bool = False


def build_explanation(
    req: DecisionRequest, decision: Decision, *, shadow: bool = False
) -> PolicyExplanation:
    return PolicyExplanation(
        allowed=decision.allowed or shadow,
        decision_id=decision.decision_id,
        policy_id=decision.policy_id,
        policy_version=decision.policy_version,
        reason=decision.reason,
        hard_deny=decision.hard_deny,
        obligations=decision.obligations,
        missing_attributes=_MISSING_BY_REASON.get(decision.reason, ()),
        shadow=shadow,
    )