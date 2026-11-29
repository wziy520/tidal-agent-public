"""Per-app Prometheus metrics (isolated registry, safe across create_app calls)."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest


class ApiMetrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.requests = Counter(
            "tidal_api_requests_total",
            "API requests by method, route and status",
            ["method", "route", "status", "code"],
            registry=self.registry,
        )
        self.duration = Histogram(
            "tidal_api_request_duration_seconds",
            "Request latency by method and route",
            ["method", "route"],
            registry=self.registry,
        )
        self.errors = Counter(
            "tidal_api_errors_total",
            "Error responses by stable code",
            ["code"],
            registry=self.registry,
        )
        self.submits = Counter(
            "tidal_submit_total",
            "Task submissions by result",
            ["result"],
            registry=self.registry,
        )
        self.ratelimit_degraded = Counter(
            "tidal_ratelimit_degraded_total",
            "Submissions allowed while the rate limiter was unavailable",
            registry=self.registry,
        )

    def observe(
        self,
        *,
        method: str,
        route: str,
        status: int,
        code: str,
        seconds: float,
    ) -> None:
        self.requests.labels(method=method, route=route, status=str(status), code=code).inc()
        self.duration.labels(method=method, route=route).observe(seconds)
        if status >= 400:
            self.errors.labels(code=code).inc()

    def render(self) -> bytes:
        return generate_latest(self.registry)