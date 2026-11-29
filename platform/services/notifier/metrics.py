"""Prometheus metrics for the notifier."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, generate_latest

NOTIFICATIONS = "notifications_total"
DEADLETTER = "notification_deadletter_total"
RETRIES = "notification_retries_total"


class NotifierMetrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.notifications = Counter(
            NOTIFICATIONS,
            "Notification delivery outcomes",
            ["channel", "outcome"],
            registry=self.registry,
        )
        self.deadletters = Counter(
            DEADLETTER, "Dead-lettered notifications", ["channel"], registry=self.registry
        )
        self.retries = Counter(
            RETRIES, "Notification retries", ["channel"], registry=self.registry
        )

    def notification(self, channel: str, outcome: str) -> None:
        self.notifications.labels(channel=channel, outcome=outcome).inc()

    def deadletter(self, channel: str) -> None:
        self.deadletters.labels(channel=channel).inc()

    def retry(self, channel: str) -> None:
        self.retries.labels(channel=channel).inc()

    def render(self) -> bytes:
        return generate_latest(self.registry)