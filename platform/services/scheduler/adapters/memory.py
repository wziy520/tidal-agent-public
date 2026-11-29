"""Deterministic in-memory adapters for scheduler unit tests.

The queue mirrors the PG two-phase ``FOR UPDATE SKIP LOCKED`` sampling: a
claim makes an entry invisible to other consumers for ``claim_lease_s``
seconds, and ``complete`` closes the row after a successful dispatch.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from services.scheduler.adapters.redis_state import (
    RedisGateStateStore,
    RedisSnapshotStore,
)
from services.scheduler.ports import GateState
from services.scheduler.window_state import WindowPhase, WindowState
from tidal.adapters._const import DEFAULT_CLAIM_LEASE_S, GLOBAL_DEPTH_KEY
from tidal.errors import Conflict
from tidal.models import HeadroomSnapshot, QueueEntry, Task, TaskEvent
from tidal.statemachine import TaskState

__all__ = [
    "MemoryGateStateStore",
    "MemorySchedulerQueue",
    "MemorySchedulerTaskStore",
    "MemorySnapshotStore",
    "RedisGateStateStore",
    "RedisSnapshotStore",
]

QUEUED = "QUEUED"
ADMITTED = "ADMITTED"


def _utcnow() -> datetime:
    return datetime.now(UTC)


class _TaskRepoLike(Protocol):
    async def get(self, task_id: str) -> Task | None: ...

    async def save(self, task: Task) -> None: ...

    async def list(
        self, tenant_id: str | None, state: TaskState | None, page: int, limit: int
    ) -> tuple[list[Task], int]: ...

    async def count_running(self, tenant_id: str) -> int: ...


class MemorySchedulerTaskStore:
    """CAS wrapper around an in-memory task repository."""

    def __init__(self, repo: _TaskRepoLike | None = None) -> None:
        if repo is None:
            from tidal.adapters.memory import MemoryTaskRepo

            repo = MemoryTaskRepo()
        self._repo = repo
        self._lock = asyncio.Lock()
        self.lease_owners: dict[str, str] = {}

    async def get(self, task_id: str) -> Task | None:
        return await self._repo.get(task_id)

    async def save(self, task: Task) -> None:
        await self._repo.save(task)

    async def cas_transition(
        self,
        task_id: str,
        expected: TaskState,
        to: TaskState,
        now: datetime,
        *,
        reason: str = "",
        actor: str = "system:scheduler",
        lease_owner: str | None = None,
    ) -> tuple[Task, TaskEvent] | None:
        async with self._lock:
            task = await self._repo.get(task_id)
            if task is None or task.state is not expected:
                return None
            if lease_owner is not None and task.state is not TaskState.QUEUED:
                # A new leader may always admit from QUEUED (the DB lease
                # guard mirrors this via lease expiry); in-flight states stay
                # owned by the fence that admitted them.
                held = self.lease_owners.get(task_id)
                if held is not None and held != lease_owner:
                    return None
            updated, event = task.transition(to, now, reason, actor=actor)
            await self._repo.save(updated)
            if lease_owner is not None:
                self.lease_owners[task_id] = lease_owner
            return updated, event

    async def count_active(self, tenant_id: str) -> int:
        _running, running = await self._repo.list(
            tenant_id, TaskState.RUNNING, 1, 1
        )
        _admitted, admitted = await self._repo.list(
            tenant_id, TaskState.ADMITTED, 1, 1
        )
        return running + admitted

    async def list_expired(self, now: datetime, limit: int) -> list[Task]:
        collected: list[Task] = []
        page = 1
        while page <= 50:
            batch, total = await self._repo.list(None, TaskState.QUEUED, page, 200)
            collected.extend(
                task
                for task in batch
                if task.deadline is not None and task.deadline < now
            )
            if not batch or page * 200 >= total:
                break
            page += 1
        collected.sort(key=lambda task: (task.deadline, task.id))
        return collected[:limit]

    async def list(
        self,
        tenant_id: str | None,
        state: TaskState | None,
        page: int,
        limit: int,
    ) -> tuple[list[Task], int]:
        return await self._repo.list(tenant_id, state, page, limit)

    async def count_running(self, tenant_id: str) -> int:
        return await self._repo.count_running(tenant_id)

    async def count_active_by_tenant(
        self, tenant_ids: list[str] | set[str]
    ) -> dict[str, int]:
        return {
            tenant_id: await self.count_active(tenant_id)
            for tenant_id in sorted({str(value) for value in tenant_ids})
        }

    async def count_running_by_tenant(
        self, tenant_ids: list[str] | set[str]
    ) -> dict[str, int]:
        return {
            tenant_id: await self.count_running(tenant_id)
            for tenant_id in sorted({str(value) for value in tenant_ids})
        }

    async def get_many(self, task_ids: list[str] | set[str]) -> dict[str, Task]:
        found: dict[str, Task] = {}
        for task_id in {str(value) for value in task_ids}:
            task = await self._repo.get(task_id)
            if task is not None:
                found[task_id] = task
        return found

    async def usage_by_org_unit(
        self, now: datetime
    ) -> dict[str, Any]:
        """P1-7: aggregate usage per org unit (memory parity for PG)."""

        from tidal.quota_tree import Usage

        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        active = {
            TaskState.QUEUED,
            TaskState.ADMITTED,
            TaskState.RUNNING,
            TaskState.CHECKPOINTED,
        }
        collected: dict[str, Usage] = {}
        page = 1
        while page <= 100:
            batch, total = await self._repo.list(None, None, page, 500)
            for task in batch:
                unit = getattr(task, "org_unit_id", None)
                if not unit:
                    continue
                current = collected.get(unit, Usage())
                concurrent = current.concurrent + (1 if task.state in active else 0)
                cpu = current.cpu_hours
                tokens = current.tokens
                if task.updated_at >= day_start:
                    cpu += task.cpu_seconds / 3600.0
                    tokens += task.tokens_used
                collected[unit] = Usage(
                    concurrent=concurrent, cpu_hours=cpu, tokens=tokens
                )
            if not batch or len(batch) < 500 or page * 500 >= total:
                break
            page += 1
        return collected

    async def usage_today(
        self, tenant_ids: list[str] | set[str], day_start: datetime, now: datetime
    ) -> dict[str, Any]:
        del now
        from tidal.models import UsageRecord

        wanted = {str(value) for value in tenant_ids}
        records: dict[str, UsageRecord] = {}
        page = 1
        while page <= 50:
            batch, total = await self._repo.list(None, None, page, 500)
            for task in batch:
                if task.tenant_id not in wanted:
                    continue
                if task.updated_at < day_start:
                    continue
                current = records.get(task.tenant_id)
                records[task.tenant_id] = UsageRecord(
                    tenant_id=task.tenant_id,
                    task_id=task.id,
                    ts=task.updated_at,
                    tokens=(current.tokens if current else 0) + task.tokens_used,
                    cpu_seconds=(current.cpu_seconds if current else 0.0)
                    + task.cpu_seconds,
                )
            if not batch or len(batch) < 500 or page * 500 >= total:
                break
            page += 1
        return records


class MemorySchedulerQueue:
    """Two-phase sampling queue with expiring claims."""

    def __init__(
        self,
        clock: Callable[[], datetime] | None = None,
        claim_lease_s: int = DEFAULT_CLAIM_LEASE_S,
    ) -> None:
        self._lock = asyncio.Lock()
        self._entries: dict[str, QueueEntry] = {}
        self._states: dict[str, str] = {}
        self._claims: dict[str, datetime] = {}
        self._claim_owners: dict[str, str] = {}
        self._clock = clock or _utcnow
        self._claim_lease = timedelta(seconds=claim_lease_s)

    @staticmethod
    def _order_key(entry: QueueEntry) -> tuple[int, float, int, str]:
        return (-entry.priority, entry.queued_at.timestamp(), entry.enqueue_seq, entry.task_id)

    def _claimed(self, task_id: str, now: datetime) -> bool:
        expires_at = self._claims.get(task_id)
        if expires_at is None:
            return False
        if expires_at <= now:
            del self._claims[task_id]
            return False
        return True

    def _due(self, entry: QueueEntry, now: datetime) -> bool:
        return entry.run_after is None or entry.run_after <= now

    def _available(
        self, now: datetime, exclude_tenants: frozenset[str]
    ) -> list[QueueEntry]:
        result = []
        for task_id, entry in self._entries.items():
            if self._states.get(task_id) != QUEUED:
                continue
            if self._claimed(task_id, now):
                continue
            if entry.tenant_id in exclude_tenants or not self._due(entry, now):
                continue
            result.append(entry)
        return result

    async def enqueue(self, entry: QueueEntry) -> None:
        async with self._lock:
            if entry.task_id in self._entries:
                raise Conflict(f"task {entry.task_id} is already queued")
            self._entries[entry.task_id] = entry
            self._states[entry.task_id] = QUEUED

    async def dequeue_batch(
        self,
        limit: int,
        exclude_tenants: frozenset[str],
        *,
        lease_owner: str | None = None,
    ) -> list[QueueEntry]:
        if limit <= 0:
            return []
        async with self._lock:
            now = self._clock()
            ordered = sorted(
                self._available(now, exclude_tenants), key=self._order_key
            )
            heads: dict[str, QueueEntry] = {}
            for entry in ordered:
                heads.setdefault(entry.tenant_id, entry)
            selected = sorted(heads.values(), key=self._order_key)[:limit]
            selected_ids = {entry.task_id for entry in selected}
            for entry in ordered:
                if len(selected) >= limit:
                    break
                if entry.task_id not in selected_ids:
                    selected.append(entry)
                    selected_ids.add(entry.task_id)
            expires_at = now + self._claim_lease
            for entry in selected:
                self._claims[entry.task_id] = expires_at
                if lease_owner is not None:
                    self._claim_owners[entry.task_id] = lease_owner
            return selected

    async def position(self, task_id: str) -> int:
        async with self._lock:
            now = self._clock()
            entry = self._entries.get(task_id)
            if (
                entry is None
                or self._states.get(task_id) != QUEUED
                or self._claimed(task_id, now)
                or not self._due(entry, now)
            ):
                return 0
            ordered = sorted(
                self._available(now, frozenset()), key=self._order_key
            )
            for index, candidate in enumerate(ordered, start=1):
                if candidate.task_id == task_id:
                    return index
            return 0

    def _owner_ok(self, task_id: str, lease_owner: str | None) -> bool:
        if lease_owner is None:
            return True
        held = self._claim_owners.get(task_id)
        return held is None or held == lease_owner

    async def requeue(
        self, entry: QueueEntry, *, lease_owner: str | None = None
    ) -> None:
        async with self._lock:
            # A task already marked ADMITTED must never be pushed back to
            # QUEUED by an unselected-candidate sweep: that would let another
            # cycle launch a second Job for it.
            if self._states.get(entry.task_id) == ADMITTED:
                return
            if not self._owner_ok(entry.task_id, lease_owner):
                return
            self._entries[entry.task_id] = entry
            self._states[entry.task_id] = QUEUED
            self._claims.pop(entry.task_id, None)
            self._claim_owners.pop(entry.task_id, None)

    async def requeue_task(
        self,
        task_id: str,
        *,
        run_after: datetime | None = None,
        lease_owner: str | None = None,
    ) -> bool:
        async with self._lock:
            entry = self._entries.get(task_id)
            if entry is None:
                return False
            if not self._owner_ok(task_id, lease_owner):
                return False
            if run_after is not None:
                entry = entry.model_copy(update={"run_after": run_after})
            self._entries[task_id] = entry
            self._states[task_id] = QUEUED
            self._claims.pop(task_id, None)
            self._claim_owners.pop(task_id, None)
            return True

    async def complete(
        self, task_id: str, *, lease_owner: str | None = None
    ) -> None:
        async with self._lock:
            if not self._owner_ok(task_id, lease_owner):
                return
            if task_id in self._entries:
                self._states[task_id] = ADMITTED
            self._claims.pop(task_id, None)
            self._claim_owners.pop(task_id, None)

    async def reclaim_expired(self, now: datetime | None = None) -> int:
        async with self._lock:
            reference = now or self._clock()
            expired = [
                task_id
                for task_id, expires_at in self._claims.items()
                if expires_at <= reference
            ]
            for task_id in expired:
                del self._claims[task_id]
            return len(expired)

    async def depth(self) -> dict[str, int]:
        async with self._lock:
            now = self._clock()
            counts: dict[str, int] = {}
            for task_id, entry in self._entries.items():
                if self._states.get(task_id) != QUEUED:
                    continue
                if self._claimed(task_id, now):
                    continue
                counts[entry.tenant_id] = counts.get(entry.tenant_id, 0) + 1
            return {GLOBAL_DEPTH_KEY: sum(counts.values()), **counts}

    async def get(self, task_id: str) -> QueueEntry | None:
        async with self._lock:
            return self._entries.get(task_id)


class MemoryGateStateStore:
    def __init__(self) -> None:
        self._gate: GateState | None = None
        self._window: WindowState | None = None

    async def read(self) -> GateState | None:
        return self._gate

    async def write(
        self,
        snapshot: HeadroomSnapshot,
        phase: WindowPhase,
        *,
        stale_signals: tuple[str, ...] = (),
        emergency: bool = False,
    ) -> None:
        self._gate = GateState(
            snapshot=snapshot,
            phase=phase,
            stale_signals=tuple(stale_signals),
            emergency=bool(emergency),
        )

    async def read_window_state(self) -> WindowState | None:
        return self._window

    async def write_window_state(self, state: WindowState) -> None:
        self._window = state


class MemorySnapshotStore:
    def __init__(self, clock: Callable[[], datetime] | None = None) -> None:
        self._clock = clock or _utcnow
        self._items: dict[str, tuple[dict[str, Any], datetime | None]] = {}

    async def set_json(
        self, key: str, payload: dict[str, Any], ttl_s: int | None = None
    ) -> None:
        expires_at = None if ttl_s is None else self._clock() + timedelta(seconds=ttl_s)
        self._items[key] = (copy.deepcopy(payload), expires_at)

    async def get_json(self, key: str) -> dict[str, Any] | None:
        item = self._items.get(key)
        if item is None:
            return None
        payload, expires_at = item
        if expires_at is not None and self._clock() >= expires_at:
            del self._items[key]
            return None
        return copy.deepcopy(payload)
