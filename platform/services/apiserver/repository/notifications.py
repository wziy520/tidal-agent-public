"""Notification preference storage keyed by uid (Q-013)."""

from __future__ import annotations

import asyncio
from typing import Protocol, runtime_checkable

from tidal.distribution import NotificationPreference


@runtime_checkable
class NotificationPreferenceStore(Protocol):
    async def get(self, uid: str) -> NotificationPreference | None: ...

    async def save(self, preference: NotificationPreference) -> None: ...


class MemoryNotificationPreferenceRepo:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._items: dict[str, NotificationPreference] = {}

    async def get(self, uid: str) -> NotificationPreference | None:
        async with self._lock:
            return self._items.get(uid)

    async def save(self, preference: NotificationPreference) -> None:
        async with self._lock:
            self._items[preference.uid] = preference