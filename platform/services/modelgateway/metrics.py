"""Prometheus metrics for the model gateway.

A private collector registry is used so multiple app instances (tests) never
collide on the default registry.  Tenant/task identifiers are deliberately
kept out of most labels to bound cardinality.
"""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

REQUESTS = "mgw_requests_total"
ERRORS = "mgw_errors_total"
LATENCY = "mgw_request_duration_seconds"
TTFT = "mgw_first_token_seconds"
TOKENS = "mgw_tokens_total"
RATELIMIT_DENIED = "mgw_ratelimit_denied_total"
RATELIMIT_DEGRADED = "mgw_ratelimit_degraded_total"
UPSTREAM_RETRIES = "mgw_upstream_retries_total"
STREAM_INTERRUPTED = "mgw_stream_interrupted_total"
USAGE_MISSING = "mgw_stream_usage_missing_total"
BREAKER_OPEN = "mgw_breaker_open"
COLLECTOR = "mgw_collector_errors_total"
BUDGET_DECISIONS = "mgw_budget_decisions_total"
BUDGET_UNAVAILABLE = "mgw_budget_unavailable_total"
MODEL_DENIED = "mgw_model_denied_total"


class GatewayMetrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.requests = Counter(
            REQUESTS, "Chat requests", ["endpoint", "model", "status"], registry=self.registry
        )
        self.errors = Counter(ERRORS, "Errors", ["endpoint", "code"], registry=self.registry)
        self.latency = Histogram(
            LATENCY,
            "Request latency",
            ["endpoint", "model"],
            registry=self.registry,
            buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60),
        )
        self.ttft = Histogram(
            TTFT,
            "Time to first token",
            ["endpoint"],
            registry=self.registry,
            buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5),
        )
        self.tokens = Counter(
            TOKENS, "Tokens", ["tenant", "model", "kind"], registry=self.registry
        )
        self.ratelimit_denied_total = Counter(
            RATELIMIT_DENIED, "Rate limit denials", ["tenant"], registry=self.registry
        )
        self.ratelimit_degraded_total = Counter(
            RATELIMIT_DEGRADED, "Rate limit Redis failures", registry=self.registry
        )
        self.retries_total = Counter(
            UPSTREAM_RETRIES, "Upstream retries", ["endpoint"], registry=self.registry
        )
        self.stream_interrupted_total = Counter(
            STREAM_INTERRUPTED, "Interrupted streams", ["endpoint"], registry=self.registry
        )
        self.stream_usage_missing_total = Counter(
            USAGE_MISSING,
            "Streams that asked for usage but produced an estimate",
            ["endpoint"],
            registry=self.registry,
        )
        self.breaker_open = Gauge(
            BREAKER_OPEN, "Breaker state (1=open)", ["endpoint"], registry=self.registry
        )
        self.collector_errors_total = Counter(
            COLLECTOR, "Stream usage parse errors", registry=self.registry
        )
        self.budget_decisions_total = Counter(
            BUDGET_DECISIONS,
            "Budget decisions",
            ["result", "scope"],
            registry=self.registry,
        )
        self.budget_unavailable_total = Counter(
            BUDGET_UNAVAILABLE, "Budget backend failures", registry=self.registry
        )
        self.model_denied_total = Counter(
            MODEL_DENIED, "Model whitelist denials", ["reason"], registry=self.registry
        )

    # --- mutation helpers ---------------------------------------------------
    def request(self, endpoint: str, model: str, status: int) -> None:
        self.requests.labels(endpoint=endpoint, model=model, status=str(status)).inc()

    def error(self, endpoint: str, code: str) -> None:
        self.errors.labels(endpoint=endpoint, code=code).inc()

    def observe_latency(self, endpoint: str, model: str, seconds: float) -> None:
        self.latency.labels(endpoint=endpoint, model=model).observe(seconds)

    def observe_first_token(self, endpoint: str, seconds: float) -> None:
        self.ttft.labels(endpoint=endpoint).observe(seconds)

    def add_tokens(self, tenant: str, model: str, kind: str, amount: int) -> None:
        if amount > 0:
            self.tokens.labels(tenant=tenant, model=model, kind=kind).inc(amount)

    def ratelimit_denied(self, tenant: str) -> None:
        self.ratelimit_denied_total.labels(tenant=tenant).inc()

    def ratelimit_degraded(self) -> None:
        self.ratelimit_degraded_total.inc()

    def retry(self, endpoint: str) -> None:
        self.retries_total.labels(endpoint=endpoint).inc()

    def usage_missing(self, endpoint: str) -> None:
        self.stream_usage_missing_total.labels(endpoint=endpoint).inc()

    def stream_interrupted(self, endpoint: str) -> None:
        self.stream_interrupted_total.labels(endpoint=endpoint).inc()

    def breaker_changed(self, endpoint: str, is_open: bool) -> None:
        self.breaker_open.labels(endpoint=endpoint).set(1 if is_open else 0)

    def collector_error(self) -> None:
        self.collector_errors_total.inc()

    def budget_decision(self, result: str, scope: str) -> None:
        self.budget_decisions_total.labels(result=result, scope=scope).inc()

    def budget_unavailable(self) -> None:
        self.budget_unavailable_total.inc()

    def model_denied(self, reason: str) -> None:
        self.model_denied_total.labels(reason=reason).inc()

    def render(self) -> bytes:
        return generate_latest(self.registry)


class NullMetrics:
    """No-op metrics used by pure unit tests that do not assert telemetry."""

    def request(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        return None

    def error(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        return None

    def observe_latency(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        return None

    def observe_first_token(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        return None

    def add_tokens(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        return None

    def ratelimit_denied(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        return None

    def ratelimit_degraded(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        return None

    def retry(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        return None

    def stream_interrupted(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        return None

    def breaker_changed(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        return None

    def collector_error(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        return None

    def budget_decision(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        return None

    def budget_unavailable(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        return None

    def model_denied(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        return None