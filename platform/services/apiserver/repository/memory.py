"""In-memory repository bundle used by unit tests and local development.

The standard stores come from :mod:`tidal.adapters.memory`; this module adds
the access-layer stores and a snapshot/restore transaction so a failed submit
rolls back task, queue, audit, outbox and idempotency writes together.
"""

from __future__ import annotations

import asyncio
import copy
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx

from services.apiserver.repository.distributions import MemoryDistributionRepo
from services.apiserver.repository.notifications import MemoryNotificationPreferenceRepo
from services.apiserver.repository.protocols import (
    IdempotencyRecord,
    OutboxEvent,
    RepoBundle,
)
from services.apiserver.repository.review import (
    MemoryFeedbackStore,
    MemoryReviewActionStore,
    MemoryReviewItemStore,
)
from services.apiserver.repository.selfservice import (
    MemoryMcpConfigStore,
    MemoryPatStore,
)
from services.apiserver.schemas.templates import TemplateRecord
from tidal.adapters.memory import (
    MemoryAuditRepo,
    MemoryEventSink,
    MemoryQueueRepo,
    MemoryTaskRepo,
    MemoryTenantRepo,
    MemoryUsageRepo,
)
from tidal.errors import Conflict, UpstreamError

_TRANSACTIONAL_ATTRS = (
    "_tasks",
    "_idempotency",
    "_entries",
    "_claims",
    "_tenants",
    "_records",
    "_status",
    "_events",
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class MemoryTemplateRepo:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._records: list[TemplateRecord] = []

    async def get(self, template_id: str) -> TemplateRecord | None:
        async with self._lock:
            for record in self._records:
                if record.id == template_id:
                    return record
            return None

    async def list_all(self) -> list[TemplateRecord]:
        async with self._lock:
            return list(self._records)

    async def save(self, record: TemplateRecord) -> None:
        async with self._lock:
            for index, existing in enumerate(self._records):
                if existing.id == record.id:
                    self._records[index] = record
                    return
            self._records.append(record)


class MemoryOutboxRepo:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._events: list[OutboxEvent] = []

    async def append(self, event: OutboxEvent) -> None:
        async with self._lock:
            self._events.append(event)

    async def entries(self) -> list[OutboxEvent]:
        async with self._lock:
            return list(self._events)


class MemoryCache:
    """Dictionary-backed cache with TTLs; ``fail=True`` simulates an outage."""

    def __init__(
        self,
        fail: bool = False,
        *,
        time_fn: Callable[[], float] | None = None,
    ) -> None:
        self._lock = asyncio.Lock()
        self._values: dict[str, Any] = {}
        self._expires: dict[str, float] = {}
        self._counters: dict[str, int] = {}
        self._counter_expires: dict[str, float] = {}
        self._time = time_fn or time.monotonic
        self.fail = fail

    def _check(self) -> None:
        if self.fail:
            raise UpstreamError("cache unavailable")

    def _drop_if_expired(self, key: str) -> bool:
        expires = self._expires.get(key)
        if expires is not None and self._time() >= expires:
            self._values.pop(key, None)
            self._expires.pop(key, None)
            return True
        return False

    async def get_json(self, key: str) -> dict[str, Any] | None:
        self._check()
        async with self._lock:
            self._drop_if_expired(key)
            return copy.deepcopy(self._values.get(key))

    async def consume_json(self, key: str) -> dict[str, Any] | None:
        """Read and delete under one lock so a one-time token cannot be replayed."""

        self._check()
        async with self._lock:
            expired = self._drop_if_expired(key)
            if expired:
                return None
            self._expires.pop(key, None)
            return copy.deepcopy(self._values.pop(key, None))

    async def set_json(
        self, key: str, value: dict[str, Any], ttl_s: int | None = None
    ) -> None:
        self._check()
        async with self._lock:
            self._values[key] = copy.deepcopy(value)
            if ttl_s is None:
                self._expires.pop(key, None)
            else:
                self._expires[key] = self._time() + ttl_s

    async def delete(self, key: str) -> None:
        self._check()
        async with self._lock:
            self._values.pop(key, None)
            self._expires.pop(key, None)

    async def incr_window(self, key: str, ttl_s: int) -> int:
        self._check()
        async with self._lock:
            now = self._time()
            expires = self._counter_expires.get(key)
            if expires is None or now >= expires:
                self._counters[key] = 0
                self._counter_expires[key] = now + ttl_s
            value = self._counters.get(key, 0) + 1
            self._counters[key] = value
            return value

    async def ping(self) -> bool:
        self._check()
        return True

    async def reset_counts(self) -> None:
        async with self._lock:
            self._counters.clear()
            self._counter_expires.clear()


class MemoryIdempotencyRepo:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._records: dict[tuple[str, str], IdempotencyRecord] = {}
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    async def get(self, tenant_id: str, key: str) -> IdempotencyRecord | None:
        async with self._lock:
            return self._records.get((tenant_id, key))

    async def put(self, record: IdempotencyRecord) -> None:
        async with self._lock:
            slot = (record.tenant_id, record.key)
            if slot in self._records:
                raise Conflict("idempotency key already bound")
            self._records[slot] = record

    def lock(self, tenant_id: str, key: str) -> Any:
        slot = (tenant_id, key)
        lock = self._locks.get(slot)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[slot] = lock
        return lock


class MemoryTenantMetaRepo:
    def __init__(self, default_status: str = "provisioning") -> None:
        self._lock = asyncio.Lock()
        self._status: dict[str, str] = {}
        self._default = default_status

    async def get_status(self, tenant_id: str) -> str:
        async with self._lock:
            return self._status.get(tenant_id, self._default)

    async def set_status(self, tenant_id: str, status: str) -> None:
        async with self._lock:
            self._status[tenant_id] = status


class MemoryReadiness:
    def __init__(self, checks: dict[str, bool] | None = None) -> None:
        self.checks = dict(checks or {"postgres": True, "redis": True})

    async def check(self) -> dict[str, bool]:
        return dict(self.checks)


def _snapshot(repos: list[Any]) -> list[tuple[Any, dict[str, Any]]]:
    snapshot: list[tuple[Any, dict[str, Any]]] = []
    for repo in repos:
        data: dict[str, Any] = {}
        for name in _TRANSACTIONAL_ATTRS:
            if hasattr(repo, name):
                data[name] = copy.deepcopy(getattr(repo, name))
        snapshot.append((repo, data))
    return snapshot


def _restore(snapshot: list[tuple[Any, dict[str, Any]]]) -> None:
    for repo, data in snapshot:
        for name, value in data.items():
            setattr(repo, name, copy.deepcopy(value))


def make_transaction(repos: list[Any]) -> Callable[[], Any]:
    @asynccontextmanager
    async def transaction() -> AsyncIterator[None]:
        snapshot = _snapshot(repos)
        try:
            yield
        except BaseException:
            _restore(snapshot)
            raise

    return transaction


def memory_bundle(
    *,
    clock: Callable[[], datetime] | None = None,
    readiness: MemoryReadiness | None = None,
    cache: MemoryCache | None = None,
    http: httpx.AsyncClient | None = None,
) -> RepoBundle:
    """Build an isolated in-memory bundle."""

    current_clock = clock or _utcnow
    task_repo = MemoryTaskRepo()
    queue_repo = MemoryQueueRepo(clock=current_clock)
    tenant_repo = MemoryTenantRepo()
    audit_repo = MemoryAuditRepo()
    usage_repo = MemoryUsageRepo()
    template_repo = MemoryTemplateRepo()
    outbox_repo = MemoryOutboxRepo()
    cache_port = cache or MemoryCache()
    idempotency_repo, meta_repo = MemoryIdempotencyRepo(), MemoryTenantMetaRepo()
    readiness_port = readiness or MemoryReadiness()
    data_repos = [
        task_repo,
        queue_repo,
        tenant_repo,
        audit_repo,
        usage_repo,
        template_repo,
        outbox_repo,
        idempotency_repo,
        meta_repo,
    ]
    return RepoBundle(
        tasks=task_repo,
        queue=queue_repo,
        tenants=tenant_repo,
        audits=audit_repo,
        usage=usage_repo,
        templates=template_repo,
        events=MemoryEventSink(),
        outbox=outbox_repo,
        cache=cache_port,
        idempotency=idempotency_repo,
        tenant_meta=meta_repo,
        readiness=readiness_port,
        transaction=make_transaction(data_repos),
        clock=current_clock,
        http=http,
        distributions=MemoryDistributionRepo(),
        notification_prefs=MemoryNotificationPreferenceRepo(),
        pats=MemoryPatStore(),
        mcp_configs=MemoryMcpConfigStore(),
        review_items=MemoryReviewItemStore(),
        review_actions=MemoryReviewActionStore(),
        feedback=MemoryFeedbackStore(),
    )