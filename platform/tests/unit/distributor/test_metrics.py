"""Metrics adapters for distributor and notifier."""

from __future__ import annotations

from services.distributor.metrics import DistributorMetrics, NullDistributorMetrics
from services.notifier.metrics import NotifierMetrics


def test_distributor_metrics_render_and_null_sink():
    metrics = DistributorMetrics()
    metrics.distribution("git_push", "delivered")
    metrics.attempt("git_push")
    metrics.notifier_failure()
    metrics.credential_event("use", "allowed")
    metrics.record("use", "denied")
    text = metrics.render().decode()
    assert "distributions_total" in text
    assert "distribution_attempts_total" in text
    assert "tidal_vault_events_total" in text
    null = NullDistributorMetrics()
    null.distribution("x", "y")
    null.attempt("x")
    null.notifier_failure()
    null.record("x", "y")
    assert null.render().startswith(b"#")


def test_notifier_metrics_render():
    metrics = NotifierMetrics()
    metrics.notification("inapp", "delivered")
    metrics.deadletter("im")
    metrics.retry("email")
    text = metrics.render().decode()
    assert "notifications_total" in text
    assert "notification_deadletter_total" in text
    assert "notification_retries_total" in text