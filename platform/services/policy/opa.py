"""OPA adapter: stable input/result mapping and the reference Rego policy.

The Python PDP is the default engine (no external binary required); this
module lets deployments swap in a real OPA sidecar without changing callers.
Any transport/parse failure raises :class:`PolicyUnavailableError` so callers
fail closed (Spec 10 §2.2.4).
"""

from __future__ import annotations

from typing import Any

import httpx

from tidal.authz import Decision, DecisionRequest, PolicyUnavailableError

DEFAULT_DECISION_PATH = "/v1/data/tidal/authz/decision"


def to_opa_input(req: DecisionRequest) -> dict[str, Any]:
    """Serialise a decision request to OPA's ``input`` document."""

    payload = req.model_dump(mode="json")
    payload.pop("request_id", None)
    return payload


def from_opa_result(
    payload: dict[str, Any], *, policy_version: str = "opa"
) -> Decision:
    result = payload.get("result")
    if not isinstance(result, dict):
        return Decision(
            allowed=False,
            policy_version=policy_version,
            policy_id="opa.empty",
            reason="default_deny",
        )
    allowed = bool(result.get("allow", result.get("allowed", False)))
    obligations = result.get("obligations") or ()
    return Decision(
        allowed=allowed,
        policy_version=policy_version,
        policy_id=str(result.get("policy_id", "opa.decision")),
        reason=str(result.get("reason", "allowed" if allowed else "default_deny")),
        obligations=tuple(str(item) for item in obligations),
        hard_deny=bool(result.get("hard_deny", False)),
    )


class OpaHttpEngine:
    """Minimal OPA data-API client (sidecar at ``base_url``)."""

    def __init__(
        self,
        base_url: str,
        *,
        http: httpx.AsyncClient | None = None,
        timeout_s: float = 1.0,
        decision_path: str = DEFAULT_DECISION_PATH,
        policy_version: str = "opa",
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._http = http
        self._timeout_s = timeout_s
        self._decision_path = decision_path
        self._policy_version = policy_version

    async def decide(self, req: DecisionRequest) -> Decision:
        url = f"{self._base_url}{self._decision_path}"
        body = {"input": to_opa_input(req)}
        try:
            if self._http is not None:
                response = await self._http.post(
                    url, json=body, timeout=self._timeout_s
                )
            else:
                async with httpx.AsyncClient(timeout=self._timeout_s) as client:
                    response = await client.post(url, json=body)
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:
            raise PolicyUnavailableError("OPA decision request failed") from exc
        return from_opa_result(payload, policy_version=self._policy_version)


REGO_SOURCE = """
package tidal.authz

default allow := false
default hard_deny := false

allow if {
  not hard_blocked
  rbac_ok
  clearance_ok
  project_ok
  not need_to_know_missing
  action_ok
}

hard_blocked if { input.subject.status != "active" }
hard_blocked if { clearance_ok == false }
hard_blocked if {
  input.resource.export_controlled
  count(input.subject.export_license_ids) == 0
}
hard_blocked if {
  input.resource.zone in {"Z3", "Z4"}
  input.context.ip_zone != input.resource.zone
}
hard_blocked if {
  input.resource.data_level == "L4"
  input.operation in {"distribution.dispatch", "egress.connect"}
}

clearance_ok if {
  level_rank(input.subject.clearance) >= level_rank(input.resource.data_level)
}

project_ok if {
  not input.resource.project
}

project_ok if {
  input.resource.project in input.subject.projects
}

project_ok if {
  input.resource.owner_bu == input.subject.bu
  not input.resource.need_to_know
}

need_to_know_missing if {
  input.resource.need_to_know
  not input.resource.project in input.subject.need_to_know
}

action_ok if {
  input.operation != "task.schedule"
}

action_ok if {
  input.operation == "task.schedule"
  input.context.window_open
}

rbac_ok if {
  count(input.subject.roles & operation_roles[input.operation]) > 0
}

operation_roles := {
  "task.submit": {"employee", "tenant-admin", "platform-admin"},
  "task.schedule": {"employee", "tenant-admin", "platform-admin"},
  "distribution.dispatch": {"employee", "tenant-admin", "platform-admin"},
  "tool.call": {"employee", "tenant-admin", "platform-admin"},
  "credential.use": {"employee", "tenant-admin", "platform-admin"},
  "data.read": {"employee", "tenant-admin", "platform-admin", "auditor"},
  "egress.connect": {"employee", "tenant-admin", "platform-admin"},
  "org.manage": {"tenant-admin", "platform-admin"},
}

level_rank(level) := 1 if level == "L1"
level_rank(level) := 2 if level == "L2"
level_rank(level) := 3 if level == "L3"
level_rank(level) := 4 if level == "L4"
"""