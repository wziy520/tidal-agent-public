"""Isolated Prometheus metrics for the policy service."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

from tidal.authz import Decision, Operations

PEP_BY_OPERATION = {
    Operations.TASK_SUBMIT: "pep-1",
    Operations.TASK_SCHEDULE: "pep-2",
    Operations.DISTRIBUTION_DISPATCH: "pep-distribution",
    Operations.TOOL_CALL: "pep-3",
    Operations.CREDENTIAL_USE: "pep-3",
    Operations.DATA_READ: "pep-4",
    Operations.EGRESS_CONNECT: "pep-4",
    Operations.ORG_MANAGE: "pep-admin",
}


def pep_for(operation: str) -> str:
    return PEP_BY_OPERATION.get(operation, "unknown")


class PolicyMetrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.decisions = Counter(
            "policy_decisions_total",
            "Policy decisions by PEP, result and hard-deny flag",
            ["pep", "result", "hard_deny"],
            registry=self.registry,
        )
        self.latency = Histogram(
            "policy_decision_latency_seconds",
            "Policy decision latency by PEP",
            ["pep"],
            registry=self.registry,
        )
        self.bundle_age = Gauge(
            "policy_bundle_age_seconds",
            "Age of the active policy bundle",
            registry=self.registry,
        )

    def observe(
        self,
        *,
        pep: str,
        decision: Decision,
        seconds: float,
        mode: str = "enforce",
    ) -> None:
        result = "allow" if decision.allowed else "deny"
        if mode == "shadow" and not decision.allowed:
            result = "would_deny"
        self.decisions.labels(
            pep=pep, result=result, hard_deny=str(decision.hard_deny).lower()
        ).inc()
        self.latency.labels(pep=pep).observe(max(0.0, seconds))

    def set_bundle_age(self, seconds: float | None) -> None:
        if seconds is not None:
            self.bundle_age.set(max(0.0, seconds))

    def render(self) -> bytes:
        return generate_latest(self.registry)