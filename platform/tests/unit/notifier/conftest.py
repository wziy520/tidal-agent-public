"""Shared fixtures for notifier tests."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now_value = now

    def now(self) -> datetime:
        return self.now_value


class RecordingMetrics:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    def record(self, event: str, outcome: str) -> None:
        self.events.append((event, outcome))

    def notification(self, channel: str, outcome: str) -> None:
        self.events.append((f"notification:{channel}", outcome))

    def deadletter(self, channel: str) -> None:
        self.events.append(("deadletter", channel))

    def retry(self, channel: str) -> None:
        self.events.append(("retry", channel))

    def render(self) -> bytes:
        return b"notifier_metrics"


class RecordingChannel:
    def __init__(self, name: str, *, failures: int = 0, error: Exception | None = None):
        self.name = name
        self.failures = failures
        self.error = error
        self.calls: list[tuple[str, str, dict, Any]] = []

    async def send(self, uid, event, payload, pref):  # noqa: ANN001
        self.calls.append((uid, event, dict(payload), pref))
        if self.failures:
            self.failures -= 1
            raise self.error or RuntimeError("channel down")


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def metrics() -> RecordingMetrics:
    return RecordingMetrics()