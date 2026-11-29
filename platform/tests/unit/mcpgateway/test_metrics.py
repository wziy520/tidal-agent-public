"""Coverage for MCP Prometheus metrics."""

from __future__ import annotations

from services.mcpgateway.metrics import GatewayMetrics, NullMetrics


def test_metrics_cover_all_instruments():
    metrics = GatewayMetrics()
    metrics.request("github", "tools/call", 200)
    metrics.error("github", "x")
    metrics.observe_latency("github", "tools/call", 0.01)
    metrics.ratelimit_denied("tenant-1", "github")
    metrics.ratelimit_degraded()
    metrics.audit_failure("github")
    metrics.credential_failure("github")
    metrics.auth_failure()
    metrics.upstream_error("github")
    metrics.schema_frozen("github")
    metrics.result_truncated("github")
    body = metrics.render()
    for name in (
        b"mcp_requests_total",
        b"mcp_request_duration_seconds",
        b"mcp_ratelimit_denied_total",
        b"mcp_ratelimit_degraded_total",
        b"mcp_audit_failures_total",
        b"mcp_credential_failures_total",
        b"mcp_auth_failures_total",
        b"mcp_upstream_errors_total",
        b"mcp_schema_frozen_total",
        b"mcp_result_truncated_total",
    ):
        assert name in body


def test_null_metrics_swallow_everything():
    metrics = NullMetrics()
    assert metrics.anything(1, two=2) is None