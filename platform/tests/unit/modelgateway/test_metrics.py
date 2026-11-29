"""Coverage for Prometheus metric sinks."""

from __future__ import annotations

from services.modelgateway.metrics import GatewayMetrics, NullMetrics


def test_gateway_metrics_expose_all_instruments():
    metrics = GatewayMetrics()
    metrics.request("ep", "m1", 200)
    metrics.error("ep", "boom")
    metrics.observe_latency("ep", "m1", 0.01)
    metrics.observe_first_token("ep", 0.005)
    metrics.add_tokens("tenant-1", "m1", "prompt", 3)
    metrics.add_tokens("tenant-1", "m1", "completion", 0)
    metrics.ratelimit_denied("tenant-1")
    metrics.ratelimit_degraded()
    metrics.retry("ep")
    metrics.stream_interrupted("ep")
    metrics.breaker_changed("ep", True)
    metrics.collector_error()
    body = metrics.render()
    for name in (
        b"mgw_requests_total",
        b"mgw_request_duration_seconds",
        b"mgw_first_token_seconds",
        b"mgw_tokens_total",
        b"mgw_ratelimit_denied_total",
        b"mgw_ratelimit_degraded_total",
        b"mgw_upstream_retries_total",
        b"mgw_stream_interrupted_total",
        b"mgw_breaker_open",
        b"mgw_collector_errors_total",
    ):
        assert name in body


def test_null_metrics_are_noops():
    metrics = NullMetrics()
    metrics.request("ep", "m", 200)
    metrics.error("ep", "x")
    metrics.observe_latency("ep", "m", 0.1)
    metrics.observe_first_token("ep", 0.1)
    metrics.add_tokens("t", "m", "prompt", 1)
    metrics.ratelimit_denied("t")
    metrics.ratelimit_degraded()
    metrics.retry("ep")
    metrics.stream_interrupted("ep")
    metrics.breaker_changed("ep", False)
    metrics.collector_error()
    assert metrics is not None