"""Repository and runtime ports (contract section 6).

Services depend on these structural protocols, never on concrete adapters.
``runtime_checkable`` lets tests assert adapter conformance while the type
checker still enforces the shapes at call sites.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from datetime import date, datetime
from typing import Any, Protocol, runtime_checkable

from tidal.distribution import (
    Credential,
    CredentialPurpose,
    DistributionRecord,
    SettlementRecord,
)
from tidal.models import (
    AuditEntry,
    QueueEntry,
    Task,
    TaskEvent,
    Tenant,
    UsageRecord,
)
from tidal.statemachine import TaskState


@runtime_checkable
class TaskRepo(Protocol):
    async def get(self, task_id: str) -> Task | None: ...

    async def save(self, task: Task) -> None:
        """Upsert with optimistic locking on ``updated_at``."""
        ...

    async def by_idempotency(self, tenant_id: str, key: str) -> Task | None: ...

    async def list(
        self,
        tenant_id: str | None,
        state: TaskState | None,
        page: int,
        limit: int,
    ) -> tuple[list[Task], int]: ...

    async def count_running(self, tenant_id: str) -> int: ...


@runtime_checkable
class QueueRepo(Protocol):
    async def enqueue(self, entry: QueueEntry) -> None: ...

    async def dequeue_batch(
        self, limit: int, exclude_tenants: frozenset[str]
    ) -> list[QueueEntry]:
        """Claim up to ``limit`` entries; PG uses FOR UPDATE SKIP LOCKED."""
        ...

    async def position(self, task_id: str) -> int:
        """1-based global position among runnable QUEUED entries, 0 if absent."""
        ...

    async def tenant_position(self, task_id: str) -> int:
        """1-based position inside the tenant's queue, 0 if absent."""
        ...

    async def requeue(self, entry: QueueEntry) -> None: ...

    async def depth(self) -> dict[str, int]:
        """Queue depth keyed by tenant plus the global key."""
        ...


@runtime_checkable
class TenantRepo(Protocol):
    async def get(self, tenant_id: str) -> Tenant | None: ...

    async def save(self, tenant: Tenant) -> None: ...

    async def list(self, page: int, limit: int) -> tuple[list[Tenant], int]: ...

    async def by_owner(self, owner_uid: str) -> list[Tenant]: ...


@runtime_checkable
class AuditRepo(Protocol):
    async def append(self, entry: AuditEntry) -> str:
        """Append to the hash chain and return the stored hash."""
        ...

    async def query(
        self, tenant_id: str | None, page: int, limit: int
    ) -> tuple[list[AuditEntry], int]: ...


@runtime_checkable
class UsageRepo(Protocol):
    async def record(self, record: UsageRecord) -> None: ...

    async def daily_totals(self, tenant_id: str, day: date) -> UsageRecord: ...


@runtime_checkable
class EventSink(Protocol):
    async def publish(self, event: TaskEvent) -> None: ...


@runtime_checkable
class CheckpointStore(Protocol):
    async def put(self, task_id: str, step: int, blob: bytes) -> str:
        """Store a checkpoint blob and return its URI."""
        ...

    async def get(self, uri: str) -> bytes: ...


@runtime_checkable
class JobLauncher(Protocol):
    async def launch(self, task: Task, tenant: Tenant) -> str:
        """Create (get-or-create) a job and return its name."""
        ...

    async def cancel(self, job_name: str) -> None: ...

    async def signal_drain(self, job_name: str) -> None: ...


@runtime_checkable
class MetricsSource(Protocol):
    async def query_signals(self) -> dict[str, float]: ...


@runtime_checkable
class CredentialVault(Protocol):
    async def register(
        self,
        owner_uid: str,
        purpose: CredentialPurpose,
        host: str,
        scope: dict[str, Any],
        plaintext: bytes,
        ttl_s: int | None = None,
    ) -> Credential: ...

    async def revoke(self, cred_id: str, actor_uid: str) -> None: ...

    async def list(self, owner_uid: str) -> list[Credential]:
        """Return owner metadata only (never ciphertext)."""
        ...

    def use(
        self, cred_id: str, *, task_id: str, owner_uid: str
    ) -> AbstractAsyncContextManager[bytes]:
        """Fail-closed triple binding; decrypt JIT, yield, zeroize, audit."""
        ...

    async def mint_jit_token(
        self,
        cred_id: str,
        *,
        task_id: str,
        scope: dict[str, Any],
        ttl_s: int,
    ) -> str: ...


@runtime_checkable
class Distributor(Protocol):
    async def plan(self, task: Task) -> list[DistributionRecord]: ...

    async def execute(self, record_id: str) -> DistributionRecord: ...


@runtime_checkable
class Notifier(Protocol):
    async def notify(self, uid: str, event: str, payload: dict[str, Any]) -> None: ...


@runtime_checkable
class SettlementRepo(Protocol):
    async def generate(self, tenant_id: str, period: str) -> SettlementRecord: ...

    async def transition(
        self, settlement_id: str, to_state: str, actor: str
    ) -> SettlementRecord: ...


@runtime_checkable
class Clock(Protocol):
    def now(self) -> datetime:
        """Return a timezone-aware UTC datetime."""
        ...