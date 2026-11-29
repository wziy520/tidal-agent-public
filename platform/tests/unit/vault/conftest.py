"""Shared fixtures for vault unit tests (fixed clock, task window lookups)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now_value = now

    def now(self) -> datetime:
        return self.now_value

    def advance(self, **kwargs: float) -> datetime:
        self.now_value = self.now_value + timedelta(**kwargs)
        return self.now_value


class RecordingMetrics:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    def record(self, event: str, outcome: str) -> None:
        self.events.append((event, outcome))


class RecordingAlerts:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def __call__(self, kind: str, detail: dict) -> None:
        self.events.append((kind, dict(detail)))


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def metrics() -> RecordingMetrics:
    return RecordingMetrics()


@pytest.fixture
def alerts() -> RecordingAlerts:
    return RecordingAlerts()