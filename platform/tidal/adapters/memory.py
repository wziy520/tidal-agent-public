"""In-memory adapters used by tests and local development.

Every store is guarded by an ``asyncio.Lock``.  The queue mimics
``FOR UPDATE SKIP LOCKED`` by claiming rows under the lock: concurrent
consumers can never observe the same entry, and claims expire after a short
lease so a crashed consumer cannot strand work.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta

from tidal.adapters._const import (
    AGGREGATE_TASK_ID,
    DEFAULT_CLAIM_LEASE_S,
    GLOBAL_DEPTH_KEY,
)
from tidal.audit import entry_with_hash, verify_chain
from tidal.errors import Conflict, ValidationError
from tidal.models import (
    GENESIS_HASH,
    AuditEntry,
    QueueEntry,
    Task,
    TaskEvent,
    Tenant,
    UsageRecord,
)
from tidal.statemachine import TRANSITIONS, TaskState

__all__ = [
    "AGGREGATE_TASK_ID",
    "DEFAULT_CLAIM_LEASE_S",
    "GLOBAL_DEPTH_KEY",
    "MemoryAuditRepo",
    "MemoryEventSink",
    "MemoryQueueRepo",
    "MemoryTaskRepo",
    "MemoryTenantRepo",
    "MemoryUsageRepo",
    "RecordingJobLauncher",
    "StaticMetricsSource",
]


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _state_reachable(start: TaskState, target: TaskState) -> bool:
    """Return True when ``target`` is reachable from ``start`` legally.

    The reconciler applies a terminal plan as one chain at a single injected
    timestamp (e.g. RUNNING -> FAILED -> QUEUED for a retry), so the stored
    state can be several legal edges behind the target.  A stale writer whose
    target is not reachable from the stored state is still rejected.

    ``QUEUED`` is only ever the *last* hop of a plan chain (a retry/preemption
    requeue) or a single rollback; a path that leaves it would mean the writer
    acted on a snapshot that predates the stored state, so those paths are not
    expanded (P2-4 lost-update guard).
    """

    pending = [start]
    seen = {start}
    while pending:
        state = pending.pop()
        for nxt in TRANSITIONS.get(state, frozenset()):
            if nxt is target:
                return True
            if nxt is TaskState.QUEUED or nxt in seen:
                continue
            seen.add(nxt)
            pending.append(nxt)
    return False


def _validate_page(page: int, limit: int) -> None:
    if page < 1:
        raise ValidationError("page must be >= 1")
    if limit < 1:
        raise ValidationError("limit must be >= 1")


class MemoryTaskRepo:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._tasks: dict[str, Task] = {}
        self._idempotency: dict[tuple[str, str], str] = {}

    async def get(self, task_id: str) -> Task | None:
        async with self._lock:
            return self._tasks.get(task_id)

    async def save(self, task: Task) -> None:
        async with self._lock:
            existing = self._tasks.get(task.id)
            if existing is not None and task.updated_at < existing.updated_at:
                raise Conflict(
                    f"stale task update for {task.id}: "
                    f"{task.updated_at.isoformat()} < {existing.updated_at.isoformat()}"
                )
            if (
                existing is not None
                and task.updated_at == existing.updated_at
                and task.state is not existing.state
                and not _state_reachable(existing.state, task.state)
            ):
                # P2-4: two writers holding the same timestamp would otherwise
                # silently clobber each other.  A legitimate sequential
                # transition (possibly a multi-hop plan chain applied at one
                # timestamp) from the *stored* state still succeeds; the stale
                # writer's target is not reachable from the stored state.
                raise Conflict(
                    f"stale task update for {task.id}: equal updated_at "
                    f"{task.updated_at.isoformat()} with a conflicting state"
                )
            if task.idempotency_key is not None:
                key = (task.tenant_id, task.idempotency_key)
                owner = self._idempotency.get(key)
                if owner is not None and owner != task.id:
                    raise Conflict(
                        f"idempotency key already bound to task {owner}"
                    )
                self._idempotency[key] = task.id
            self._tasks[task.id] = task

    async def by_idempotency(self, tenant_id: str, key: str) -> Task | None:
        async with self._lock:
            task_id = self._idempotency.get((tenant_id, key))
            return None if task_id is None else self._tasks.get(task_id)

    async def list(
        self,
        tenant_id: str | None,
        state: TaskState | None,
        page: int,
        limit: int,
    ) -> tuple[list[Task], int]:
        _validate_page(page, limit)
        async with self._lock:
            tasks = [
                task
                for task in self._tasks.values()
                if (tenant_id is None or task.tenant_id == tenant_id)
                and (state is None or task.state is state)
            ]
        tasks.sort(key=lambda t: (-t.created_at.timestamp(), t.id))
        start = (page - 1) * limit
        return tasks[start : start + limit], len(tasks)

    async def count_running(self, tenant_id: str) -> int:
        async with self._lock:
            return sum(
                1
                for task in self._tasks.values()
                if task.tenant_id == tenant_id and task.state is TaskState.RUNNING
            )


class MemoryQueueRepo:
    def __init__(
        self,
        clock: Callable[[], datetime] | None = None,
        claim_lease_s: int = DEFAULT_CLAIM_LEASE_S,
    ) -> None:
        if claim_lease_s <= 0:
            raise ValidationError("claim_lease_s must be > 0")
        self._lock = asyncio.Lock()
        self._entries: dict[str, QueueEntry] = {}
        self._claims: dict[str, datetime] = {}
        self._clock = clock or _utcnow
        self._claim_lease = timedelta(seconds=claim_lease_s)

    @staticmethod
    def _order_key(entry: QueueEntry) -> tuple[int, float, int]:
        return (-entry.priority, entry.queued_at.timestamp(), entry.enqueue_seq)

    @staticmethod
    def _is_due(entry: QueueEntry, now: datetime) -> bool:
        return entry.run_after is None or entry.run_after <= now

    def _reclaim_expired(self, now: datetime) -> None:
        expired = [
            task_id
            for task_id, expires_at in self._claims.items()
            if expires_at <= now
        ]
        for task_id in expired:
            del self._claims[task_id]

    def _available(
        self, now: datetime, exclude_tenants: frozenset[str]
    ) -> list[QueueEntry]:
        return [
            entry
            for task_id, entry in self._entries.items()
            if task_id not in self._claims
            and entry.tenant_id not in exclude_tenants
            and self._is_due(entry, now)
        ]

    async def enqueue(self, entry: QueueEntry) -> None:
        async with self._lock:
            if entry.task_id in self._entries:
                raise Conflict(f"task {entry.task_id} is already queued")
            self._entries[entry.task_id] = entry

    async def dequeue_batch(
        self, limit: int, exclude_tenants: frozenset[str]
    ) -> list[QueueEntry]:
        if limit <= 0:
            return []
        async with self._lock:
            now = self._clock()
            self._reclaim_expired(now)
            available = self._available(now, exclude_tenants)
            if not available:
                return []
            ordered = sorted(available, key=self._order_key)
            heads: dict[str, QueueEntry] = {}
            for entry in ordered:
                heads.setdefault(entry.tenant_id, entry)
            selected = sorted(heads.values(), key=self._order_key)[:limit]
            if len(selected) < limit:
                selected_ids = {entry.task_id for entry in selected}
                for entry in ordered:
                    if len(selected) >= limit:
                        break
                    if entry.task_id not in selected_ids:
                        selected.append(entry)
            expires_at = now + self._claim_lease
            for entry in selected:
                self._claims[entry.task_id] = expires_at
            return selected

    async def position(self, task_id: str) -> int:
        async with self._lock:
            now = self._clock()
            self._reclaim_expired(now)
            target = self._entries.get(task_id)
            if (
                target is None
                or task_id in self._claims
                or not self._is_due(target, now)
            ):
                return 0
            ordered = sorted(self._available(now, frozenset()), key=self._order_key)
            for index, entry in enumerate(ordered, start=1):
                if entry.task_id == task_id:
                    return index
            return 0

    async def tenant_position(self, task_id: str) -> int:
        """1-based position within the task's tenant (0 if not runnable)."""

        async with self._lock:
            now = self._clock()
            self._reclaim_expired(now)
            target = self._entries.get(task_id)
            if (
                target is None
                or task_id in self._claims
                or not self._is_due(target, now)
            ):
                return 0
            ordered = sorted(
                (
                    entry
                    for entry in self._available(now, frozenset())
                    if entry.tenant_id == target.tenant_id
                ),
                key=self._order_key,
            )
            for index, entry in enumerate(ordered, start=1):
                if entry.task_id == task_id:
                    return index
            return 0

    async def requeue(self, entry: QueueEntry) -> None:
        async with self._lock:
            self._entries[entry.task_id] = entry
            self._claims.pop(entry.task_id, None)

    async def depth(self) -> dict[str, int]:
        async with self._lock:
            counts: dict[str, int] = {}
            for task_id, entry in self._entries.items():
                if task_id in self._claims:
                    continue
                counts[entry.tenant_id] = counts.get(entry.tenant_id, 0) + 1
            result = {GLOBAL_DEPTH_KEY: sum(counts.values())}
            result.update(counts)
            return result


class MemoryTenantRepo:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._tenants: dict[str, Tenant] = {}

    async def get(self, tenant_id: str) -> Tenant | None:
        async with self._lock:
            return self._tenants.get(tenant_id)

    async def save(self, tenant: Tenant) -> None:
        async with self._lock:
            self._tenants[tenant.id] = tenant

    async def list(self, page: int, limit: int) -> tuple[list[Tenant], int]:
        _validate_page(page, limit)
        async with self._lock:
            tenants = sorted(
                self._tenants.values(),
                key=lambda t: (-t.created_at.timestamp(), t.id),
            )
        start = (page - 1) * limit
        return tenants[start : start + limit], len(tenants)

    async def by_owner(self, owner_uid: str) -> list[Tenant]:
        async with self._lock:
            return sorted(
                (t for t in self._tenants.values() if t.owner_uid == owner_uid),
                key=lambda t: t.id,
            )


class MemoryAuditRepo:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._entries: list[AuditEntry] = []

    async def append(self, entry: AuditEntry) -> str:
        async with self._lock:
            previous = self._entries[-1].hash if self._entries else ""
            prev_hash = previous or GENESIS_HASH
            if entry.prev_hash and entry.prev_hash != prev_hash:
                raise Conflict("audit prev_hash does not match chain head")
            prepared = entry_with_hash(entry, prev_hash)
            self._entries.append(prepared)
            return prepared.hash

    async def query(
        self, tenant_id: str | None, page: int, limit: int
    ) -> tuple[list[AuditEntry], int]:
        _validate_page(page, limit)
        async with self._lock:
            entries = [
                entry
                for entry in self._entries
                if tenant_id is None or entry.tenant_id == tenant_id
            ]
        entries.reverse()  # newest first
        start = (page - 1) * limit
        return entries[start : start + limit], len(entries)

    async def verify_chain(self) -> bool:
        async with self._lock:
            return verify_chain(self._entries)


class MemoryUsageRepo:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._records: list[UsageRecord] = []

    async def record(self, record: UsageRecord) -> None:
        async with self._lock:
            self._records.append(record)

    async def daily_totals(self, tenant_id: str, day: date) -> UsageRecord:
        async with self._lock:
            matching = [
                record
                for record in self._records
                if record.tenant_id == tenant_id and record.ts.date() == day
            ]
        return UsageRecord(
            tenant_id=tenant_id,
            task_id=AGGREGATE_TASK_ID,
            ts=datetime.combine(day, time.min, tzinfo=UTC),
            tokens=sum(record.tokens for record in matching),
            tokens_in=sum(record.attributed_tokens_in for record in matching),
            tokens_out=sum(record.attributed_tokens_out for record in matching),
            cpu_seconds=sum(record.cpu_seconds for record in matching),
        )


class MemoryEventSink:
    def __init__(self) -> None:
        self.events: list[TaskEvent] = []

    async def publish(self, event: TaskEvent) -> None:
        self.events.append(event)


class RecordingJobLauncher:
    """Deterministic launcher for tests; mirrors runner's job naming."""

    def __init__(self) -> None:
        self.launched: list[tuple[Task, Tenant]] = []
        self.cancelled: list[str] = []
        self.drained: list[str] = []

    async def launch(self, task: Task, tenant: Tenant) -> str:
        self.launched.append((task, tenant))
        return f"tidal-{task.id[:8]}"

    async def cancel(self, job_name: str) -> None:
        self.cancelled.append(job_name)

    async def signal_drain(self, job_name: str) -> None:
        self.drained.append(job_name)


class StaticMetricsSource:
    def __init__(self, signals: dict[str, float] | None = None) -> None:
        self._signals = dict(signals or {})

    async def query_signals(self) -> dict[str, float]:
        return dict(self._signals)