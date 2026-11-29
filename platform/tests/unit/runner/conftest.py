"""Shared fixtures and fake adapters for runner unit tests."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from services.runner.renders.context import RenderConfig, RenderInput, TrustLevel
from services.runner.renders.labels import job_name
from services.runner.sandbox import SandboxPreflight
from tests.conftest import make_task, make_tenant
from tidal.errors import NotFound, UpstreamError
from tidal.models import Task, TaskType, Tenant

FIXED_NOW = datetime(2026, 11, 22, 21, 0, tzinfo=UTC)
TASK_ID = "7f3c9a1b" + "0" * 24
IMAGE = "registry.internal/tidal/agent-runtime@sha256:" + "a" * 64


class FakeK8sGateway:
    """In-memory Kubernetes gateway recording every call."""

    def __init__(self) -> None:
        self.applied: list[tuple[str, dict[str, Any]]] = []
        self.deleted_jobs: list[tuple[str, str, str]] = []
        self.annotated: list[tuple[str, str, dict[str, str]]] = []
        self.pod_deletes: list[tuple[str, str, int]] = []
        self.objects: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.pods: list[dict[str, Any]] = []
        self.applied_errors: dict[str, Exception] = {}
        self.runtimeclass_present = True
        self.runtimeclass_name = "gvisor"
        self.agent_nodes = 5
        self.sandbox_nodes = 5
        self.watch_calls: list[str | None] = []
        self.stream_script: list[Any] = []
        self.list_pods_calls: list[str] = []
        self.deleted_objects: list[dict[str, Any]] = []
        self._lock = asyncio.Lock()

    # --- apply / read -------------------------------------------------
    async def server_side_apply(
        self, obj: dict[str, Any], field_manager: str = "tidal-runner"
    ) -> dict[str, Any]:
        kind = obj.get("kind", "")
        if kind in self.applied_errors:
            raise self.applied_errors[kind]
        async with self._lock:
            self.applied.append((field_manager, obj))
            meta = obj.get("metadata", {})
            key = (kind, meta.get("namespace", ""), meta.get("name", ""))
            self.objects[key] = obj
        return obj

    async def get_job(self, namespace: str, name: str) -> dict[str, Any] | None:
        return self.objects.get(("Job", namespace, name))

    async def get_object(
        self, api_version: str, kind: str, namespace: str, name: str
    ) -> dict[str, Any] | None:
        return self.objects.get((kind, namespace, name))

    async def list_managed(self, namespace: str) -> list[dict[str, Any]]:
        return [
            obj
            for (kind, ns, _name), obj in self.objects.items()
            if ns == namespace
            and obj.get("metadata", {})
            .get("labels", {})
            .get("tidal.io/managed-by")
            == "tidal"
        ]

    async def delete_object(self, obj: dict[str, Any]) -> None:
        meta = obj.get("metadata", {})
        key = (obj.get("kind", ""), meta.get("namespace", ""), meta.get("name", ""))
        self.deleted_objects.append(obj)
        self.objects.pop(key, None)

    # --- job lifecycle -------------------------------------------------
    async def delete_job(
        self, namespace: str, name: str, propagation: str = "Background"
    ) -> None:
        self.deleted_jobs.append((namespace, name, propagation))
        self.objects.pop(("Job", namespace, name), None)

    async def annotate_job(
        self, namespace: str, name: str, annotations: dict[str, str]
    ) -> None:
        self.annotated.append((namespace, name, dict(annotations)))

    async def list_pods_by_job(
        self, namespace: str, job_name_value: str
    ) -> list[dict[str, Any]]:
        self.list_pods_calls.append(job_name_value)
        return [
            pod
            for pod in self.pods
            if pod.get("metadata", {}).get("labels", {}).get("job-name")
            == job_name_value
            and pod.get("metadata", {}).get("namespace", namespace) == namespace
        ]

    async def delete_pod(
        self, namespace: str, name: str, grace_period_s: int
    ) -> None:
        self.pod_deletes.append((namespace, name, grace_period_s))

    # --- node probe ----------------------------------------------------
    async def runtimeclass_exists(self, name: str) -> bool:
        return self.runtimeclass_present and name == self.runtimeclass_name

    async def count_nodes(self, label_selector: str) -> int:
        if "tidal.io/sandbox=true" in label_selector:
            return self.sandbox_nodes
        return self.agent_nodes

    # --- watch ---------------------------------------------------------
    async def stream_job_events(
        self, resource_version: str | None = None, timeout_seconds: int = 300
    ):
        self.watch_calls.append(resource_version)
        while self.stream_script:
            item = self.stream_script.pop(0)
            if isinstance(item, Exception):
                raise item
            yield item


class InMemoryObjectReader:
    """Reader used by ArtifactCollector tests."""

    def __init__(self, objects: dict[str, bytes] | None = None) -> None:
        self.objects = dict(objects or {})
        self.reads: list[str] = []

    async def get_bytes(self, uri: str) -> bytes:
        self.reads.append(uri)
        try:
            return self.objects[uri]
        except KeyError as exc:
            raise NotFound(f"object not found: {uri}") from exc


class InMemoryRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def setex(self, key: str, ttl: int, value: str) -> None:
        self.values[key] = value
        self.ttls[key] = ttl

    async def get(self, key: str) -> str | None:
        return self.values.get(key)


@pytest.fixture
def fixed_now() -> datetime:
    return FIXED_NOW


@pytest.fixture
def golden_dir() -> Path:
    return Path(__file__).parent / "golden"


@pytest.fixture
def task() -> Task:
    return make_task(
        id=TASK_ID,
        tenant_id="10086",
        owner_uid="u-10086",
        task_type=TaskType.CODE_DEV,
        title="Backfill unit tests",
        params={
            "mode": "unit_test_backfill",
            "snapshot_uri": "s3://tidal-artifacts/tenants/10086/snap/snapshot.tar.gz",
            "targets": ["src/a.py"],
            "rules": [],
        },
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
    )


@pytest.fixture
def tenant() -> Tenant:
    return make_tenant(
        id="10086",
        owner_uid="u-10086",
        display_name="Tenant 10086",
        namespace="tidal-u-10086",
        created_at=FIXED_NOW,
    )


@pytest.fixture
def render_config() -> RenderConfig:
    return RenderConfig(image=IMAGE)


@pytest.fixture
def checkpoint_prefix(task: Task) -> str:
    return f"s3://tidal-artifacts/tenants/10086/{task.id}/checkpoints/"


@pytest.fixture
def render_input(
    task: Task,
    tenant: Tenant,
    render_config: RenderConfig,
    checkpoint_prefix: str,
) -> RenderInput:
    return RenderInput(
        task=task,
        tenant=tenant,
        config=render_config,
        job_name=job_name(task),
        now=FIXED_NOW,
        trust_level=TrustLevel.UNTRUSTED,
        checkpoint_prefix=checkpoint_prefix,
    )


@pytest.fixture
def fake_k8s() -> FakeK8sGateway:
    return FakeK8sGateway()


@pytest.fixture
def sandbox(fake_k8s: FakeK8sGateway) -> SandboxPreflight:
    return SandboxPreflight(fake_k8s)


@pytest.fixture
def object_reader() -> InMemoryObjectReader:
    return InMemoryObjectReader()


@pytest.fixture
def redis() -> InMemoryRedis:
    return InMemoryRedis()


def job_dict(**overrides: Any) -> dict[str, Any]:
    """Minimal Job object used by informer/reconciler tests."""

    data: dict[str, Any] = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": "tidal-7f3c9a1b",
            "namespace": "tidal-u-10086",
            "labels": {
                "tidal.io/task-id": TASK_ID,
                "tidal.io/tenant": "10086",
                "tidal.io/managed-by": "tidal",
            },
        },
        "status": {},
    }
    data.update(overrides)
    return data


def pod_dict(
    exit_code: int | None,
    *,
    reason: str | None = None,
    job_name_value: str = "tidal-7f3c9a1b",
    disruption: bool = False,
) -> dict[str, Any]:
    state: dict[str, Any] = {"terminated": {"exitCode": exit_code}}
    if reason is not None:
        state["terminated"]["reason"] = reason
    pod: dict[str, Any] = {
        "metadata": {
            "name": f"pod-{exit_code}",
            "namespace": "tidal-u-10086",
            "labels": {"job-name": job_name_value},
        },
        "status": {
            "containerStatuses": [
                {"name": "agent-runtime", "state": state, "restartCount": 0}
            ]
        },
    }
    if disruption:
        pod["status"]["conditions"] = [
            {"type": "DisruptionTarget", "status": "True", "reason": "PreemptionByScheduler"}
        ]
    return pod


def job_complete() -> dict[str, Any]:
    return job_dict(
        status={"conditions": [{"type": "Complete", "status": "True"}]}
    )


def job_failed(reason: str = "") -> dict[str, Any]:
    condition = {"type": "Failed", "status": "True"}
    if reason:
        condition["reason"] = reason
    return job_dict(status={"conditions": [condition]})


def job_active() -> dict[str, Any]:
    return job_dict(status={"active": 1})


__all__ = [
    "FIXED_NOW",
    "IMAGE",
    "TASK_ID",
    "FakeK8sGateway",
    "InMemoryObjectReader",
    "InMemoryRedis",
    "UpstreamError",
    "job_active",
    "job_complete",
    "job_dict",
    "job_failed",
    "pod_dict",
]