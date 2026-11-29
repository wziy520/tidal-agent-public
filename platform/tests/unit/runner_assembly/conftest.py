"""Fixtures for production runner assembly tests (fake I/O, real wiring)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest

from services.runner.auth import TokenValidator
from services.runner.config import RunnerSettings
from services.runner.models import RunMetadata
from services.wiring.production import ProductionRunner, build_production_runtime
from tests.unit.runner.conftest import FIXED_NOW, FakeK8sGateway
from tidal.config import TidalSettings
from tidal.errors import Conflict

SECRET = "runner-assembly-secret-0123456789"
IMAGE = "registry.internal/tidal/agent-runtime@sha256:" + "a" * 64
TENANT_ID = "tenant-1"
GATEWAY_AUD = "tidal-platform"


class FakeTaskRepo:
    def __init__(self) -> None:
        self.tasks: dict[str, Any] = {}

    async def get(self, task_id: str) -> Any:
        return self.tasks.get(task_id)

    async def save(self, task: Any) -> None:
        self.tasks[task.id] = task


class FakeMetaRepo:
    def __init__(self) -> None:
        self.items: dict[str, RunMetadata] = {}
        self._lock = asyncio.Lock()

    async def get(self, task_id: str) -> RunMetadata | None:
        return self.items.get(task_id)

    async def save(self, meta: RunMetadata) -> None:
        async with self._lock:
            existing = self.items.get(meta.task_id)
            if existing is not None and meta.updated_at < existing.updated_at:
                raise Conflict("stale run metadata")
            self.items[meta.task_id] = meta

    async def by_job_name(self, job_name: str) -> RunMetadata | None:
        return next(
            (meta for meta in self.items.values() if meta.job_name == job_name), None
        )

    async def list_all(self) -> list[RunMetadata]:
        return list(self.items.values())

    async def mark_drain(
        self, task_id: str, reason: str, deadline_at: datetime, now: datetime
    ) -> RunMetadata | None:
        meta = self.items.get(task_id)
        if meta is None:
            return None
        updated = meta.with_drain(reason, deadline_at, now)
        self.items[task_id] = updated
        return updated

    async def record_heartbeat(
        self,
        task_id: str,
        ts: datetime,
        step: int,
        tokens: int,
        cpu_seconds: float,
        now: datetime,
        *,
        checkpoint_step: int | None = None,
        checkpoint_uri: str | None = None,
    ) -> RunMetadata | None:
        meta = self.items.get(task_id)
        if meta is None:
            return None
        meta = meta.with_heartbeat(
            ts,
            step,
            tokens,
            cpu_seconds,
            now,
            checkpoint_step=checkpoint_step,
            checkpoint_uri=checkpoint_uri,
        )
        self.items[task_id] = meta
        return meta


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.closed = False

    async def setex(self, key: str, ttl: int, value: str) -> None:
        del ttl
        self.values[key] = value

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def aclose(self) -> None:
        self.closed = True


class FakePresigner:
    async def presign_put(self, key: str, size: int, ttl_s: int) -> str:
        del size, ttl_s
        return f"https://artifacts.local/{key}?method=PUT"

    async def presign_get(self, key: str, ttl_s: int) -> str:
        del ttl_s
        return f"https://artifacts.local/{key}?method=GET"


class FakeReader:
    def __init__(self, objects: dict[str, bytes] | None = None) -> None:
        self.objects = dict(objects or {})

    async def get_bytes(self, uri: str) -> bytes:
        from tidal.errors import NotFound

        try:
            return self.objects[uri]
        except KeyError as exc:
            raise NotFound(f"object not found: {uri}") from exc


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def publish(self, event: Any) -> None:
        self.events.append(event)


class FakeCloser:
    def __init__(self) -> None:
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


def make_settings(**overrides: Any) -> RunnerSettings:
    data: dict[str, Any] = {
        "image": IMAGE,
        "mode": "production",
        "dev_auth_secret": SECRET,
        "k8s_in_cluster": False,
        "heartbeat_interval_s": 1,
        "heartbeat_ttl_s": 5,
        "drain_grace_s": 1,
    }
    data.update(overrides)
    return RunnerSettings(**data)


def make_tidal(**overrides: Any) -> TidalSettings:
    data: dict[str, Any] = {
        "pg_dsn": "",
        "dev_auth_secret": "",
        "s3_endpoint": "http://minio:9000",
        "s3_bucket": "tidal-artifacts",
        # Fake assembly has no org directory/clearances; enforce tests inject
        # an explicit deny/allow policy client instead.
        "policy_mode": "shadow",
    }
    data.update(overrides)
    return TidalSettings(**data)


def make_service_token(ttl_s: int = 3600) -> str:
    validator = TokenValidator(SECRET, clock=lambda: FIXED_NOW)
    return validator.issue("service:scheduler", "platform", role="service", ttl_s=ttl_s)


def make_task_token(task_id: str, tenant_id: str) -> str:
    validator = TokenValidator(SECRET, clock=lambda: FIXED_NOW)
    return validator.issue(sub=task_id, tenant=tenant_id)


class RuntimeBundle:
    def __init__(self, runtime: ProductionRunner) -> None:
        self.runtime = runtime
        self.services = runtime.services
        self.gateway: FakeK8sGateway = runtime.repositories["gateway"]
        self.redis: FakeRedis = runtime.repositories["redis"]
        self.presigner: FakePresigner = runtime.repositories["presigner"]
        self.reader: FakeReader = runtime.repositories["reader"]
        self.sink: RecordingSink = runtime.repositories["sink"]
        self.tasks: FakeTaskRepo = runtime.repositories["tasks"]
        self.meta: FakeMetaRepo = runtime.repositories["meta"]

    def closeables(self) -> tuple[FakeCloser, ...]:
        return (FakeCloser(),)


def build_runtime(**overrides: Any) -> RuntimeBundle:
    gateway = overrides.pop("gateway", FakeK8sGateway())
    redis = overrides.pop("redis", FakeRedis())
    presigner = overrides.pop("presigner", FakePresigner())
    reader = overrides.pop("reader", FakeReader())
    sink = overrides.pop("sink", RecordingSink())
    tasks = overrides.pop("tasks", FakeTaskRepo())
    meta = overrides.pop("meta", FakeMetaRepo())
    settings = overrides.pop("settings", make_settings())
    tidal = overrides.pop("tidal", make_tidal())
    repositories = {
        "gateway": gateway,
        "redis": redis,
        "presigner": presigner,
        "reader": reader,
        "sink": sink,
        "tasks": tasks,
        "meta": meta,
    }
    runtime = build_production_runtime(
        settings,
        tidal=tidal,
        repositories=repositories,
        gateway=gateway,
        redis=redis,
        presigner=presigner,
        artifact_reader=reader,
        event_sink=sink,
        clock=lambda: FIXED_NOW,
        **overrides,
    )
    return RuntimeBundle(runtime)


@pytest.fixture
def runtime_bundle() -> RuntimeBundle:
    return build_runtime()


@pytest.fixture
def fixed_now() -> datetime:
    return FIXED_NOW.astimezone(UTC)