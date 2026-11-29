"""Deterministic fakes for the memory stack (K8s, metrics, Redis, S3, MCP).

The fakes implement the same Protocols as their production adapters, so every
service component under test is the real one.  They live in the wiring layer
(not in ``tidal``) because they are composition-root test doubles.
"""

from __future__ import annotations

import copy
import json
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from typing import Any

from services.runner.models import RunMetadata
from services.watchdog.prometheus import PromResult
from services.watchdog.signals import SignalSpec
from tidal.errors import NotFound
from tidal.models import Task, Tenant

MANAGED_LABEL = "tidal.io/managed-by"
TASK_ID_LABEL = "tidal.io/task-id"


class FakeK8s:
    """Minimal Kubernetes gateway used by the runner reconciler."""

    def __init__(self) -> None:
        self.jobs: dict[tuple[str, str], dict[str, Any]] = {}
        self.pods: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.deleted_jobs: list[tuple[str, str]] = []
        self.annotated: list[tuple[str, str, dict[str, str]]] = []
        self.launches: list[str] = []
        self._task_jobs: dict[str, tuple[str, str]] = {}

    # -- launcher-facing ------------------------------------------------
    async def create_job(self, task: Task, tenant: Tenant, name: str) -> dict[str, Any]:
        key = (tenant.namespace, name)
        job = {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {
                "name": name,
                "namespace": tenant.namespace,
                "labels": {
                    MANAGED_LABEL: "tidal",
                    TASK_ID_LABEL: task.id,
                    "tidal.io/tenant": tenant.id,
                },
            },
            "status": {},
        }
        self.jobs[key] = job
        self.pods[key] = []
        self.launches.append(name)
        self._task_jobs[task.id] = key
        return copy.deepcopy(job)

    async def set_running(self, task_id: str) -> dict[str, Any] | None:
        job = self.job_for_task(task_id)
        if job is None:
            return None
        job["status"] = {}
        return copy.deepcopy(job)

    async def set_terminal(
        self, task_id: str, exit_code: int, *, reason: str | None = None
    ) -> dict[str, Any] | None:
        job = self.job_for_task(task_id)
        if job is None:
            return None
        condition = "Complete" if exit_code == 0 else "Failed"
        job["status"] = {
            "conditions": [
                {
                    "type": condition,
                    "status": "True",
                    "reason": reason or ("Completed" if exit_code == 0 else "Error"),
                }
            ]
        }
        namespace = job["metadata"]["namespace"]
        name = job["metadata"]["name"]
        pod = {
            "metadata": {
                "name": f"{name}-pod",
                "namespace": namespace,
                "labels": {"job-name": name},
            },
            "status": {
                "containerStatuses": [
                    {
                        "name": "agent",
                        "state": {
                            "terminated": {
                                "exitCode": exit_code,
                                "reason": reason or condition,
                            }
                        },
                    }
                ]
            },
        }
        self.pods[(namespace, name)] = [pod]
        return copy.deepcopy(job)

    def job_for_task(self, task_id: str) -> dict[str, Any] | None:
        key = self._task_jobs.get(task_id)
        if key is None:
            return None
        return self.jobs.get(key)

    # -- runner gateway protocol ---------------------------------------
    async def server_side_apply(
        self, obj: dict[str, Any], field_manager: str = "tidal-runner"
    ) -> dict[str, Any]:
        del field_manager
        if obj.get("kind") == "Job":
            metadata = obj.get("metadata", {})
            self.jobs[(metadata.get("namespace", ""), metadata.get("name", ""))] = obj
        return obj

    async def get_job(self, namespace: str, name: str) -> dict[str, Any] | None:
        return self.jobs.get((namespace, name))

    async def delete_job(
        self, namespace: str, name: str, propagation: str = "Background"
    ) -> None:
        del propagation
        self.deleted_jobs.append((namespace, name))
        self.jobs.pop((namespace, name), None)
        self.pods.pop((namespace, name), None)

    async def annotate_job(
        self, namespace: str, name: str, annotations: dict[str, str]
    ) -> None:
        self.annotated.append((namespace, name, dict(annotations)))

    async def list_pods_by_job(
        self, namespace: str, job_name: str
    ) -> list[dict[str, Any]]:
        return copy.deepcopy(self.pods.get((namespace, job_name), []))

    async def delete_pod(
        self, namespace: str, name: str, grace_period_s: int
    ) -> None:
        del namespace, name, grace_period_s

    async def stream_job_events(
        self, resource_version: str | None = None, timeout_seconds: int = 300
    ) -> AsyncIterator[dict[str, Any]]:
        del resource_version, timeout_seconds
        if False:  # pragma: no cover - keeps this an async generator
            yield {}

    async def count_nodes(self, label_selector: str) -> int:
        del label_selector
        return 0

    async def runtimeclass_exists(self, name: str) -> bool:
        return name in {"gvisor", "kata"}


class FakeJobLauncher:
    """Creates fake Jobs and mirrors the real launcher's RunMetadata writes."""

    def __init__(
        self,
        gateway: FakeK8s,
        meta_repo: Any,
        clock: Callable[[], datetime],
    ) -> None:
        self._gateway = gateway
        self._meta = meta_repo
        self._clock = clock
        self.launched: list[str] = []
        self.cancelled: list[str] = []
        self.drained: list[str] = []

    @staticmethod
    def job_name(task_id: str) -> str:
        return f"tidal-{task_id[:8]}"

    def launch_count(self, task_id: str) -> int:
        return sum(1 for name in self.launched if name == self.job_name(task_id))

    async def launch(self, task: Task, tenant: Tenant) -> str:
        name = self.job_name(task.id)
        await self._gateway.create_job(task, tenant, name)
        now = self._clock()
        meta = await self._meta.get(task.id)
        await self._meta.save(
            RunMetadata(
                task_id=task.id,
                tenant_id=tenant.id,
                job_name=name,
                namespace=tenant.namespace,
                attempt=max(1, task.attempts + 1),
                checkpoint_uri=task.checkpoint_uri,
                checkpoint_step=task.checkpoint_step,
                updated_at=now,
            )
            if meta is None or meta.job_name != name
            else meta
        )
        self.launched.append(name)
        return name

    async def cancel(self, job_name: str) -> None:
        self.cancelled.append(job_name)
        for (namespace, name) in list(self._gateway.jobs):
            if name == job_name:
                await self._gateway.delete_job(namespace, name)

    async def signal_drain(self, job_name: str) -> None:
        self.drained.append(job_name)


class FakeRedis:
    """Tiny async Redis subset used by heartbeat/drain."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def setex(self, key: str, ttl: int, value: str) -> None:
        del ttl
        self.values[key] = value

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)

    async def ping(self) -> bool:
        return True


class FakePromClient:
    """Prometheus client returning a fixed signal map, always fresh."""

    def __init__(
        self,
        values: dict[str, float] | None = None,
        *,
        stale: bool = False,
    ) -> None:
        self.values = dict(values or {})
        self.stale = stale
        self.last_durations: dict[str, float] = {}
        self.calls = 0

    async def instant_many(
        self, specs: dict[str, str] | list[SignalSpec], *, now: datetime
    ) -> dict[str, PromResult]:
        self.calls += 1
        names = specs.keys() if isinstance(specs, dict) else [s.name for s in specs]
        results: dict[str, PromResult] = {}
        for name in names:
            self.last_durations[name] = 0.001
            if self.stale:
                results[name] = PromResult(stale=True, error="prometheus_down")
                continue
            results[name] = PromResult(series=(float(self.values.get(name, 0.0)),), ts=now)
        return results


class FakeJsonSink:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def publish_json(self, event: dict[str, Any]) -> None:
        self.events.append(dict(event))


class MemoryArtifactReader:
    """Object-store stub for artifact manifest verification."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def get_bytes(self, uri: str) -> bytes:
        try:
            return self.objects[uri]
        except KeyError as exc:
            raise NotFound(f"object not found: {uri}") from exc

    def put_json(self, uri: str, payload: dict[str, Any]) -> None:
        self.objects[uri] = json.dumps(payload).encode()


class FakeMcpProxy:
    """Returns a deterministic tool list for registry discovery."""

    def __init__(self, tools: list[dict[str, Any]] | None = None) -> None:
        self.tools = tools or [
            {
                "name": "echo",
                "description": "Echo the input",
                "inputSchema": {"type": "object", "properties": {}},
            }
        ]

    async def list_tools(self, server: Any) -> list[dict[str, Any]]:
        del server
        return copy.deepcopy(self.tools)