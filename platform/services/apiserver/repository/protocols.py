"""Repository protocols extended for the API server.

The task/queue/tenant/audit/usage/event ports come from :mod:`tidal.ports`.
This module adds the access-layer stores the domain contract does not define:
templates, outbox, cache, idempotency fingerprints, tenant status and
readiness probes.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import httpx

from services.apiserver.schemas.templates import TemplateRecord
from tidal.ports import AuditRepo, EventSink, QueueRepo, TaskRepo, TenantRepo, UsageRepo

if TYPE_CHECKING:
    from services.apiserver.repository.distributions import DistributionStore
    from services.apiserver.repository.notifications import NotificationPreferenceStore
    from services.apiserver.repository.review import (
        FeedbackStore,
        ReviewActionStore,
        ReviewItemStore,
    )
    from services.apiserver.repository.settlements import SettlementStore
    from tidal.adapters.scim import ScimGroupStore
    from tidal.selfservice import McpConfigStore, PatStore


@dataclass(frozen=True)
class OutboxEvent:
    topic: str
    tenant_id: str | None
    payload: dict[str, Any]
    created_at: datetime
    request_id: str = ""


@dataclass(frozen=True)
class IdempotencyRecord:
    tenant_id: str
    key: str
    fingerprint: str
    task_id: str
    created_at: datetime


@runtime_checkable
class TemplateRepo(Protocol):
    async def get(self, template_id: str) -> TemplateRecord | None: ...

    async def list_all(self) -> list[TemplateRecord]: ...

    async def save(self, record: TemplateRecord) -> None: ...


@runtime_checkable
class OutboxRepo(Protocol):
    async def append(self, event: OutboxEvent) -> None: ...

    async def entries(self) -> list[OutboxEvent]: ...


@runtime_checkable
class CachePort(Protocol):
    async def get_json(self, key: str) -> dict[str, Any] | None: ...

    async def consume_json(self, key: str) -> dict[str, Any] | None:
        """Atomically read-and-delete a one-time value (refresh/state tokens)."""
        ...

    async def set_json(
        self, key: str, value: dict[str, Any], ttl_s: int | None = None
    ) -> None: ...

    async def delete(self, key: str) -> None: ...

    async def incr_window(self, key: str, ttl_s: int) -> int: ...

    async def ping(self) -> bool: ...


@runtime_checkable
class IdempotencyRepo(Protocol):
    async def get(self, tenant_id: str, key: str) -> IdempotencyRecord | None: ...

    async def put(self, record: IdempotencyRecord) -> None: ...

    def lock(self, tenant_id: str, key: str) -> AbstractAsyncContextManager[None]: ...


@runtime_checkable
class TenantMetaRepo(Protocol):
    async def get_status(self, tenant_id: str) -> str: ...

    async def set_status(self, tenant_id: str, status: str) -> None: ...


@runtime_checkable
class ReadinessPort(Protocol):
    async def check(self) -> dict[str, bool]: ...


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class RepoBundle:
    """All storage dependencies of the API server, injected per app."""

    tasks: TaskRepo
    queue: QueueRepo
    tenants: TenantRepo
    audits: AuditRepo
    usage: UsageRepo
    templates: TemplateRepo
    events: EventSink
    outbox: OutboxRepo
    cache: CachePort
    idempotency: IdempotencyRepo
    tenant_meta: TenantMetaRepo
    readiness: ReadinessPort
    transaction: Callable[[], AbstractAsyncContextManager[None]]
    clock: Callable[[], datetime] = field(default=_utcnow)
    http: httpx.AsyncClient | None = None
    settlements: SettlementStore | None = None
    distributions: DistributionStore | None = None
    notification_prefs: NotificationPreferenceStore | None = None
    pats: PatStore | None = None
    mcp_configs: McpConfigStore | None = None
    # --- review workbench (Spec 15) ---------------------------------------
    review_items: ReviewItemStore | None = None
    review_actions: ReviewActionStore | None = None
    feedback: FeedbackStore | None = None
    scim_groups: ScimGroupStore | None = None
