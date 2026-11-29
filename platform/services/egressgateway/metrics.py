"""Prometheus metrics for the egress gateway (per-instance registry)."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, generate_latest

__all__ = ["EgressMetrics"]


class EgressMetrics:
    def __init__(self, registry: CollectorRegistry | None = None) -> None:
        self.registry = registry or CollectorRegistry()
        self.denied = Counter(
            "egress_denied_total",
            "Egress requests denied by layer and reason.",
            ("layer", "reason"),
            registry=self.registry,
        )
        self.dns_external_resolution = Counter(
            "dns_external_resolution_total",
            "External DNS resolutions attempted by the egress path.",
            registry=self.registry,
        )
        self.allowed = Counter(
            "egress_allowed_total",
            "Egress requests allowed by the gateway.",
            registry=self.registry,
        )

    def record(self, decision) -> None:  # noqa: ANN001 - avoids import cycle
        if decision.allowed:
            self.allowed.inc()
        else:
            self.denied.labels(layer=decision.layer, reason=decision.reason).inc()

    def render(self) -> bytes:
        return generate_latest(self.registry)