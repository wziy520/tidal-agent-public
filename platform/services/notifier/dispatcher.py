"""Preference-driven notification dispatcher with retry and dead-letter."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Protocol

from services.notifier.channels import Channel
from services.notifier.deadletter import DeadLetterQueue
from services.notifier.models import DeadLetterEntry
from services.notifier.preferences import PreferenceStore
from tidal.distribution import NotificationPreference

logger = logging.getLogger(__name__)

# Dead letters are durable evidence; only these projected fields survive.
DEAD_LETTER_FIELDS = frozenset(
    {
        "task_id",
        "distribution_id",
        "plan_id",
        "changeset_id",
        "kind",
        "state",
        "result_ref",
        "result_uri",
        "repo",
        "title",
        "error",
    }
)
_MAX_VALUE_CHARS = 512


def safe_dead_letter_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Project arbitrary notify() payloads onto safe, bounded fields."""

    safe: dict[str, Any] = {}
    for key in DEAD_LETTER_FIELDS:
        if key not in payload:
            continue
        value = payload[key]
        if isinstance(value, str):
            safe[key] = value[:_MAX_VALUE_CHARS]
        elif value is None or isinstance(value, (int, float, bool)):
            safe[key] = value
    return safe


class NotificationMetrics(Protocol):
    def notification(self, channel: str, outcome: str) -> None: ...
    def deadletter(self, channel: str) -> None: ...
    def retry(self, channel: str) -> None: ...


class NullNotificationMetrics:
    def notification(self, channel: str, outcome: str) -> None:  # noqa: ARG002
        return None

    def deadletter(self, channel: str) -> None:  # noqa: ARG002
        return None

    def retry(self, channel: str) -> None:  # noqa: ARG002
        return None


class NotificationDispatcher:
    def __init__(
        self,
        preferences: PreferenceStore,
        channels: Mapping[str, Channel],
        deadletter: DeadLetterQueue,
        *,
        max_attempts: int = 3,
        retry_backoff_s: float = 0.2,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        metrics: NotificationMetrics | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        self._preferences = preferences
        self._channels = dict(channels)
        self._deadletter = deadletter
        self._max_attempts = max_attempts
        self._backoff = retry_backoff_s
        self._sleep = sleep
        self._metrics = metrics or NullNotificationMetrics()
        self._clock = clock or (lambda: datetime.now(UTC))

    async def notify(self, uid: str, event: str, payload: dict[str, Any]) -> bool:
        preference = await self._preferences.get(uid) or NotificationPreference(uid=uid)
        if not preference.wants(event):
            return True
        delivered_all = True
        for name in preference.channels:
            channel = self._channels.get(name)
            if channel is None:
                await self._dead_letter(uid, event, name, 0, payload)
                delivered_all = False
                continue
            if not await self._deliver(channel, uid, event, payload, preference):
                delivered_all = False
        return delivered_all

    async def _deliver(
        self,
        channel: Channel,
        uid: str,
        event: str,
        payload: dict[str, Any],
        preference: NotificationPreference,
    ) -> bool:
        error = ""
        for attempt in range(1, self._max_attempts + 1):
            try:
                await channel.send(uid, event, payload, preference)
                self._metrics.notification(channel.name, "delivered")
                return True
            except Exception as exc:  # noqa: BLE001 - channel isolation
                error = type(exc).__name__
                self._metrics.retry(channel.name)
                logger.warning(
                    "notification attempt failed",
                    extra={
                        "channel": channel.name,
                        "event": event,
                        "attempt": attempt,
                    },
                )
                if attempt < self._max_attempts and self._backoff > 0:
                    await self._sleep(self._backoff * (2 ** (attempt - 1)))
        await self._dead_letter(uid, event, channel.name, self._max_attempts, payload, error)
        return False

    async def _dead_letter(
        self,
        uid: str,
        event: str,
        channel: str,
        attempts: int,
        payload: dict[str, Any],
        error: str = "",
    ) -> None:
        await self._deadletter.append(
            DeadLetterEntry(
                uid=uid,
                event=event,
                channel=channel,
                attempts=attempts,
                error=error or "channel unavailable",
                payload=safe_dead_letter_payload(payload),
                created_at=self._clock(),
            )
        )
        self._metrics.notification(channel, "deadletter")
        self._metrics.deadletter(channel)