"""Prometheus metrics exposed by the runner."""

from __future__ import annotations

from collections.abc import Mapping

from prometheus_client import Counter, Gauge, Histogram, generate_latest

JOBS_LAUNCHED = Counter(
    "runner_jobs_launched_total", "Jobs created or reused", ["task_type"]
)
JOB_TERMINAL = Counter(
    "runner_job_terminal_total", "Terminal Job observations", ["exit_code"]
)
RETRY_TOTAL = Counter("runner_retry_total", "Retryable failures requeued")
PREEMPTION_TOTAL = Counter("runner_preemption_total", "Preemptions observed")
SANDBOX_UNAVAILABLE = Counter(
    "runner_sandbox_unavailable_total",
    "Admissions rejected for missing sandbox capacity",
    ["reason"],
)
ARTIFACT_INVALID = Counter(
    "runner_artifact_invalid_total", "Invalid artifact manifests"
)
HEARTBEAT_AGE = Histogram(
    "runner_heartbeat_age_seconds", "Age of the last heartbeat", ["task_type"]
)
INFORMER_EVENT_FAILURES = Counter(
    "runner_informer_event_failures_total",
    "Job watch events that failed reconciliation",
    ["outcome"],
)
READY_DEPENDENCIES = Gauge(
    "runner_ready_dependencies",
    "Configured readiness of each runner dependency (1=ready)",
    ["name"],
)
LAUNCH_TOTAL = Counter(
    "runner_launch_total",
    "Job launch outcomes",
    ["result"],
)


def set_ready_dependencies(dependencies: Mapping[str, bool]) -> None:
    for name, ready in dependencies.items():
        READY_DEPENDENCIES.labels(name=name).set(1 if ready else 0)


def render_metrics() -> bytes:
    return generate_latest()