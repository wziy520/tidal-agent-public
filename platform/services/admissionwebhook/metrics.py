"""Prometheus metrics for the admission webhook (bounded label cardinality)."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest

REVIEWS = "tidal_admission_reviews_total"
IMAGES = "tidal_admission_images_total"
LATENCY = "tidal_admission_review_seconds"
SCAN_ERRORS = "tidal_admission_scan_errors_total"
SIGNATURE_FAILURES = "tidal_admission_signature_failures_total"


class AdmissionMetrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.reviews = Counter(
            REVIEWS,
            "AdmissionReview decisions",
            ["decision", "checked"],
            registry=self.registry,
        )
        self.images = Counter(
            IMAGES,
            "Container image verdicts",
            ["decision", "reason"],
            registry=self.registry,
        )
        self.latency = Histogram(
            LATENCY,
            "AdmissionReview evaluation latency",
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
            registry=self.registry,
        )
        self.scan_errors = Counter(
            SCAN_ERRORS,
            "Harbor scan lookups that failed closed",
            registry=self.registry,
        )
        self.signature_failures = Counter(
            SIGNATURE_FAILURES,
            "Signature checks that failed closed",
            registry=self.registry,
        )

    def review(self, *, allowed: bool, checked: bool, seconds: float) -> None:
        self.reviews.labels(
            decision="allow" if allowed else "deny",
            checked="true" if checked else "false",
        ).inc()
        self.latency.observe(max(0.0, seconds))

    def image(self, *, allowed: bool, reason: str = "") -> None:
        label = "allow" if allowed else (reason or "denied")
        self.images.labels(decision="allow" if allowed else "deny", reason=label).inc()

    def scan_error(self) -> None:
        self.scan_errors.inc()

    def signature_failure(self) -> None:
        self.signature_failures.inc()

    def render(self) -> bytes:
        return generate_latest(self.registry)