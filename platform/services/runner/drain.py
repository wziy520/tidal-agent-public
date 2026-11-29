"""Drain orchestration: flag + Pod SIGTERM, never Job/node deletion."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from services.runner.heartbeat import DRAIN_KEY
from tidal.models import Task


class LauncherLike(Protocol):
    async def signal_drain(self, job_name: str) -> None: ...


class RepoLike(Protocol):
    async def get(self, task_id: str): ...

    async def mark_drain(
        self, task_id: str, reason: str, deadline_at: datetime, now: datetime
    ): ...

    async def list_all(self) -> list: ...


class RedisLike(Protocol):
    async def setex(self, key: str, ttl: int, value: str) -> None: ...


@dataclass(frozen=True)
class DrainRequest:
    task_id: str
    job_name: str
    reason: str
    deadline_at: datetime


class DrainController:
    def __init__(
        self,
        launcher: LauncherLike,
        repo: RepoLike,
        redis: RedisLike,
        *,
        clock: Callable[[], datetime] | None = None,
        ttl_extra_s: int = 60,
    ) -> None:
        self._launcher = launcher
        self._repo = repo
        self._redis = redis
        self._clock = clock or (lambda: datetime.now(UTC))
        self._ttl_extra_s = ttl_extra_s

    async def request_drain(
        self, task: Task, reason: str, deadline_s: int
    ) -> DrainRequest | None:
        meta = await self._repo.get(task.id)
        if meta is None or meta.job_name is None:
            return None
        now = self._clock()
        deadline_at = now + timedelta(seconds=deadline_s)
        await self._redis.setex(
            DRAIN_KEY.format(task_id=task.id),
            deadline_s + self._ttl_extra_s,
            reason,
        )
        await self._launcher.signal_drain(meta.job_name)
        await self._repo.mark_drain(task.id, reason, deadline_at, now)
        return DrainRequest(
            task_id=task.id,
            job_name=meta.job_name,
            reason=reason,
            deadline_at=deadline_at,
        )

    async def sweep(self) -> list[str]:
        """Return tasks whose drain deadline passed (K8s SIGKILL is the backstop)."""

        now = self._clock()
        overdue: list[str] = []
        for meta in await self._repo.list_all():
            if meta.drain_deadline_at is not None and meta.drain_deadline_at <= now:
                overdue.append(meta.task_id)
        return overdue