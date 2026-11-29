"""Prometheus metrics for the distributor (bounded label cardinality)."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest

DISTRIBUTIONS = "distributions_total"
ATTEMPTS = "distribution_attempts_total"
NOTIFIER_FAILURES = "distribution_notifier_failures_total"
VAULT_EVENTS = "tidal_vault_events_total"
PLAN_STATES = "distribution_plan_state_total"
CHANGESET_STATES = "changeset_state_total"
CHANGESET_RETRIES = "changeset_retry_total"
PREVIEW_DURATION = "changeset_preview_duration_seconds"


class DistributorMetrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.distributions = Counter(
            DISTRIBUTIONS,
            "Distribution outcomes",
            ["kind", "state"],
            registry=self.registry,
        )
        self.attempts = Counter(
            ATTEMPTS,
            "Distribution attempts",
            ["kind"],
            registry=self.registry,
        )
        self.notifier_failures = Counter(
            NOTIFIER_FAILURES,
            "Notification delivery failures",
            registry=self.registry,
        )
        self.vault_events = Counter(
            VAULT_EVENTS,
            "Credential vault events",
            ["event", "outcome"],
            registry=self.registry,
        )
        self.plan_states = Counter(
            PLAN_STATES,
            "Distribution plan states",
            ["state"],
            registry=self.registry,
        )
        self.changeset_states = Counter(
            CHANGESET_STATES,
            "Changeset states",
            ["state"],
            registry=self.registry,
        )
        self.changeset_retries = Counter(
            CHANGESET_RETRIES,
            "Per-repo changeset retries",
            ["repo"],
            registry=self.registry,
        )
        self.preview_duration = Histogram(
            PREVIEW_DURATION,
            "Distribution plan preview duration",
            registry=self.registry,
        )

    def distribution(self, kind: str, state: str) -> None:
        self.distributions.labels(kind=kind, state=state).inc()

    def attempt(self, kind: str) -> None:
        self.attempts.labels(kind=kind).inc()

    def notifier_failure(self) -> None:
        self.notifier_failures.inc()

    def credential_event(self, event: str, outcome: str) -> None:
        self.vault_events.labels(event=event, outcome=outcome).inc()

    def record(self, event: str, outcome: str) -> None:
        """Satisfy the vault metrics protocol."""
        self.credential_event(event, outcome)

    def plan_state(self, state: str) -> None:
        self.plan_states.labels(state=state).inc()

    def changeset_state(self, state: str) -> None:
        self.changeset_states.labels(state=state).inc()

    def retry(self, repo: str) -> None:
        # Bounded cardinality: repo is already the idempotency dimension.
        self.changeset_retries.labels(repo=repo).inc()

    def preview_duration(self, seconds: float) -> None:
        self.preview_duration.observe(seconds)

    def render(self) -> bytes:
        return generate_latest(self.registry)


class NullDistributorMetrics:
    def distribution(self, kind: str, state: str) -> None:  # noqa: ARG002
        return None

    def attempt(self, kind: str) -> None:  # noqa: ARG002
        return None

    def notifier_failure(self) -> None:
        return None

    def record(self, event: str, outcome: str) -> None:  # noqa: ARG002
        return None

    def plan_state(self, state: str) -> None:  # noqa: ARG002
        return None

    def changeset_state(self, state: str) -> None:  # noqa: ARG002
        return None

    def retry(self, repo: str) -> None:  # noqa: ARG002
        return None

    def preview_duration(self, seconds: float) -> None:  # noqa: ARG002
        return None

    def render(self) -> bytes:
        return b"# no metrics\n"