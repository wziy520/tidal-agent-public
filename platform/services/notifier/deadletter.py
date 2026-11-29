"""Dead-letter queue for notification channels that exhausted retries."""

from __future__ import annotations

import asyncio
from typing import Protocol

from services.notifier.models import DeadLetterEntry


class DeadLetterQueue(Protocol):
    async def append(self, entry: DeadLetterEntry) -> None: ...
    async def list(self, uid: str | None = None) -> list[DeadLetterEntry]: ...


class MemoryDeadLetterQueue:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._entries: list[DeadLetterEntry] = []

    async def append(self, entry: DeadLetterEntry) -> None:
        async with self._lock:
            self._entries.append(entry)

    async def list(self, uid: str | None = None) -> list[DeadLetterEntry]:
        async with self._lock:
            return [
                entry for entry in self._entries if uid is None or entry.uid == uid
            ]