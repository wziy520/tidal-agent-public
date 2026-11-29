"""Prometheus metrics for the MCP gateway (bounded label cardinality)."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest

REQUESTS = "mcp_requests_total"
LATENCY = "mcp_request_duration_seconds"
RATELIMIT_DENIED = "mcp_ratelimit_denied_total"
RATELIMIT_DEGRADED = "mcp_ratelimit_degraded_total"
AUDIT_FAILURES = "mcp_audit_failures_total"
CREDENTIAL_FAILURES = "mcp_credential_failures_total"
AUTH_FAILURES = "mcp_auth_failures_total"
UPSTREAM_ERRORS = "mcp_upstream_errors_total"
SCHEMA_FROZEN = "mcp_schema_frozen_total"
RESULT_TRUNCATED = "mcp_result_truncated_total"


class GatewayMetrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.requests = Counter(
            REQUESTS, "MCP requests", ["server", "method", "status"], registry=self.registry
        )
        self.latency = Histogram(
            LATENCY,
            "MCP request latency",
            ["server", "method"],
            registry=self.registry,
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
        )
        self.ratelimit_denied_total = Counter(
            RATELIMIT_DENIED, "Rate limit denials", ["tenant", "server"],
            registry=self.registry,
        )
        self.ratelimit_degraded_total = Counter(
            RATELIMIT_DEGRADED, "Rate limit Redis failures", registry=self.registry
        )
        self.audit_failures_total = Counter(
            AUDIT_FAILURES, "Audit append failures", ["server"], registry=self.registry
        )
        self.credential_failures_total = Counter(
            CREDENTIAL_FAILURES, "Credential failures", ["server"], registry=self.registry
        )
        self.auth_failures_total = Counter(
            AUTH_FAILURES, "Authentication failures", registry=self.registry
        )
        self.upstream_errors_total = Counter(
            UPSTREAM_ERRORS, "Upstream errors", ["server"], registry=self.registry
        )
        self.schema_frozen_total = Counter(
            SCHEMA_FROZEN, "Schema drift freezes", ["server"], registry=self.registry
        )
        self.result_truncated_total = Counter(
            RESULT_TRUNCATED, "Truncated results", ["server"], registry=self.registry
        )

    def request(self, server: str, method: str, status: int) -> None:
        self.requests.labels(server=server, method=method, status=str(status)).inc()

    def error(self, server: str, code: str) -> None:  # noqa: ARG002 - uniform sink API
        self.upstream_errors_total.labels(server=server).inc()

    def observe_latency(self, server: str, method: str, seconds: float) -> None:
        self.latency.labels(server=server, method=method).observe(seconds)

    def ratelimit_denied(self, tenant: str, server: str) -> None:
        self.ratelimit_denied_total.labels(tenant=tenant, server=server).inc()

    def ratelimit_degraded(self) -> None:
        self.ratelimit_degraded_total.inc()

    def audit_failure(self, server: str) -> None:
        self.audit_failures_total.labels(server=server).inc()

    def credential_failure(self, server: str) -> None:
        self.credential_failures_total.labels(server=server).inc()

    def auth_failure(self) -> None:
        self.auth_failures_total.inc()

    def upstream_error(self, server: str) -> None:
        self.upstream_errors_total.labels(server=server).inc()

    def schema_frozen(self, server: str) -> None:
        self.schema_frozen_total.labels(server=server).inc()

    def result_truncated(self, server: str) -> None:
        self.result_truncated_total.labels(server=server).inc()

    def render(self) -> bytes:
        return generate_latest(self.registry)


class NullMetrics:
    def __getattr__(self, _name: str):
        def _noop(*args, **kwargs):  # noqa: ANN002, ANN003
            return None

        return _noop