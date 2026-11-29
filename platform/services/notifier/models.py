"""Notification data transfer objects."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class InAppNotification:
    id: str
    uid: str
    event: str
    payload: dict[str, Any] = field(default_factory=dict)
    created_at: datetime | None = None


@dataclass(frozen=True)
class DeadLetterEntry:
    uid: str
    event: str
    channel: str
    attempts: int
    error: str
    payload: dict[str, Any] = field(default_factory=dict)
    created_at: datetime | None = None