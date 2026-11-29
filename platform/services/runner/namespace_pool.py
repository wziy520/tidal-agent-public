"""Execution namespace pool (E1-T8): acquire/release, warm watermarks, caps.

30 万员工 must not create 30 万 namespaces.  Departments/sections lease pooled
namespaces with reference counts; per-task ServiceAccount and NetworkPolicy
objects are created on acquire and cleaned on release.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

from tidal.tenancy import (
    NamespaceLease,
    NamespacePoolConfig,
    NamespacePoolExhausted,
    NamespaceSpec,
    PoolStats,
    TenantLayer,
    sanitize_code,
    task_network_policy_name,
    task_service_account,
)


@runtime_checkable
class NamespaceProvisioner(Protocol):
    async def ensure_namespace(self, spec: NamespaceSpec) -> None: ...

    async def delete_namespace(self, name: str) -> None: ...

    async def ensure_task_objects(
        self,
        *,
        namespace: str,
        task_id: str,
        service_account: str,
        network_policy: str,
    ) -> None: ...

    async def cleanup_task_objects(self, *, namespace: str, task_id: str) -> None: ...


@runtime_checkable
class PoolMetrics(Protocol):
    def set_in_use(self, value: int) -> None: ...


@dataclass(frozen=True)
class _Entry:
    spec: NamespaceSpec
    refs: int
    last_used: datetime
    dedicated: bool


class NamespacePool:
    def __init__(
        self,
        provisioner: NamespaceProvisioner,
        *,
        config: NamespacePoolConfig | None = None,
        clock: Callable[[], datetime] | None = None,
        metrics: PoolMetrics | None = None,
    ) -> None:
        self._provisioner = provisioner
        self._config = config or NamespacePoolConfig()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._metrics = metrics
        self._lock = asyncio.Lock()
        self._namespaces: dict[str, _Entry] = {}

    async def acquire(
        self,
        spec: NamespaceSpec,
        *,
        task_id: str | None = None,
        now: datetime | None = None,
    ) -> NamespaceLease:
        timestamp = now or self._clock()
        async with self._lock:
            entry = self._namespaces.get(spec.name)
            if entry is None:
                self._reserve_capacity(spec)
                await self._provisioner.ensure_namespace(spec)
                entry = _Entry(
                    spec=spec,
                    refs=0,
                    last_used=timestamp,
                    dedicated=spec.layer is TenantLayer.DEDICATED,
                )
            updated = replace(entry, refs=entry.refs + 1, last_used=timestamp)
            self._namespaces[spec.name] = updated
            service_account = network_policy = None
            if task_id is not None:
                service_account = task_service_account(task_id)
                network_policy = task_network_policy_name(task_id)
                await self._provisioner.ensure_task_objects(
                    namespace=spec.name,
                    task_id=task_id,
                    service_account=service_account,
                    network_policy=network_policy,
                )
            self._sync_metrics()
            return NamespaceLease(
                spec=spec,
                task_id=task_id,
                service_account=service_account,
                network_policy=network_policy,
                dedicated=updated.dedicated,
                acquired_at=timestamp,
            )

    async def release(
        self,
        lease: NamespaceLease,
        *,
        cleanup: bool = True,
        now: datetime | None = None,
    ) -> None:
        timestamp = now or self._clock()
        async with self._lock:
            entry = self._namespaces.get(lease.name)
            if entry is None:
                return
            if cleanup and lease.task_id is not None:
                await self._provisioner.cleanup_task_objects(
                    namespace=lease.name, task_id=lease.task_id
                )
            refs = max(0, entry.refs - 1)
            self._namespaces[lease.name] = replace(
                entry, refs=refs, last_used=timestamp
            )
            if refs == 0 and entry.dedicated:
                await self._delete(lease.name)
            self._sync_metrics()

    async def prune(self, *, now: datetime | None = None) -> int:
        """Remove idle namespaces while preserving ``min_warm`` warm ones."""

        timestamp = now or self._clock()
        async with self._lock:
            idle = [
                (name, entry)
                for name, entry in self._namespaces.items()
                if entry.refs == 0 and not entry.dedicated
            ]
            idle.sort(key=lambda item: item[1].last_used)
            removable = max(0, len(idle) - self._config.min_warm)
            removed = 0
            for name, entry in idle[:removable]:
                if (timestamp - entry.last_used).total_seconds() < self._config.idle_ttl_s:
                    continue
                await self._delete(name)
                removed += 1
            self._sync_metrics()
            return removed

    async def ensure_warm(
        self, specs: Iterable[NamespaceSpec], *, now: datetime | None = None
    ) -> int:
        timestamp = now or self._clock()
        created = 0
        async with self._lock:
            for spec in specs:
                if spec.name in self._namespaces:
                    continue
                try:
                    self._reserve_capacity(spec)
                except NamespacePoolExhausted:
                    break
                await self._provisioner.ensure_namespace(spec)
                self._namespaces[spec.name] = _Entry(
                    spec=spec,
                    refs=0,
                    last_used=timestamp,
                    dedicated=spec.layer is TenantLayer.DEDICATED,
                )
                created += 1
            self._sync_metrics()
        return created

    async def stats(self) -> PoolStats:
        async with self._lock:
            return self._stats()

    def _stats(self) -> PoolStats:
        total = len(self._namespaces)
        in_use = sum(1 for entry in self._namespaces.values() if entry.refs > 0)
        return PoolStats(
            total=total,
            in_use=in_use,
            warm=total - in_use,
            max_namespaces=self._config.max_namespaces,
        )

    def _reserve_capacity(self, spec: NamespaceSpec) -> None:
        if spec.layer is TenantLayer.DEDICATED:
            return
        execution = sum(
            1
            for entry in self._namespaces.values()
            if entry.spec.layer is not TenantLayer.DEDICATED
        )
        if execution >= self._config.max_namespaces:
            raise NamespacePoolExhausted(
                f"namespace pool reached {self._config.max_namespaces} namespaces"
            )

    async def _delete(self, name: str) -> None:
        await self._provisioner.delete_namespace(name)
        self._namespaces.pop(name, None)

    def _sync_metrics(self) -> None:
        if self._metrics is not None:
            self._metrics.set_in_use(self._stats().in_use)


# --- Kubernetes provisioner and production facade -------------------------


def namespace_manifest(spec: NamespaceSpec) -> dict[str, Any]:
    labels = dict(spec.labels())
    labels["tidal.io/layer"] = spec.layer.value
    return {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {"name": spec.name, "labels": labels},
    }


def service_account_manifest(namespace: str, name: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "ServiceAccount",
        "metadata": {"namespace": namespace, "name": name},
    }


def network_policy_manifest(namespace: str, name: str, task_id: str) -> dict[str, Any]:
    """Default-deny per-task policy; explicit egress is rendered separately."""

    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"namespace": namespace, "name": name},
        "spec": {
            "podSelector": {"matchLabels": {"tidal.io/task-id": task_id}},
            "policyTypes": ["Ingress", "Egress"],
            "ingress": [],
            "egress": [],
        },
    }


class KubernetesNamespaceProvisioner:
    """Apply pooled Namespace / ServiceAccount / NetworkPolicy objects."""

    def __init__(self, gateway: Any) -> None:
        self._gateway = gateway

    async def ensure_namespace(self, spec: NamespaceSpec) -> None:
        await self._gateway.server_side_apply(
            namespace_manifest(spec), field_manager="tidal-runner"
        )

    async def delete_namespace(self, name: str) -> None:
        await self._gateway.delete_object(
            {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": name}}
        )

    async def ensure_task_objects(
        self,
        *,
        namespace: str,
        task_id: str,
        service_account: str,
        network_policy: str,
    ) -> None:
        for obj in (
            service_account_manifest(namespace, service_account),
            network_policy_manifest(namespace, network_policy, task_id),
        ):
            await self._gateway.server_side_apply(obj, field_manager="tidal-runner")

    async def cleanup_task_objects(self, *, namespace: str, task_id: str) -> None:
        for kind, name in (
            ("ServiceAccount", task_service_account(task_id)),
            ("NetworkPolicy", task_network_policy_name(task_id)),
        ):
            await self._gateway.delete_object(
                {
                    "apiVersion": "v1" if kind == "ServiceAccount" else "networking.k8s.io/v1",
                    "kind": kind,
                    "metadata": {"namespace": namespace, "name": name},
                }
            )


def namespace_spec_for_tenant(tenant: Any) -> NamespaceSpec:
    """Map a governance tenant onto its pooled execution namespace."""

    name = str(getattr(tenant, "namespace", "") or "")
    try:
        return NamespaceSpec(
            name=name,
            layer=TenantLayer.EXECUTION,
            org_path=getattr(tenant, "org_unit_id", None) or "",
            bu=getattr(tenant, "bu", None) or "",
            data_domain=getattr(tenant, "data_domain", None),
        )
    except ValueError:
        return NamespaceSpec(
            name=f"tidal-t-{sanitize_code(str(getattr(tenant, 'id', 'tenant')))}",
            layer=TenantLayer.EXECUTION,
            org_path=getattr(tenant, "org_unit_id", None) or "",
            bu=getattr(tenant, "bu", None) or "",
            data_domain=getattr(tenant, "data_domain", None),
        )


class PooledNamespacePool:
    """Production facade over :class:`NamespacePool` for the Job launcher.

    Keeps the per-task lease so the reconciler can release it when the task
    reaches a terminal state; ``namespace_for`` remains for compatibility.
    """

    def __init__(self, pool: NamespacePool) -> None:
        self._pool = pool
        self._leases: dict[str, NamespaceLease] = {}

    @property
    def inner(self) -> NamespacePool:
        return self._pool

    async def acquire_for(self, task: Any, tenant: Any) -> str:
        lease = await self._pool.acquire(
            namespace_spec_for_tenant(tenant), task_id=task.id
        )
        self._leases[task.id] = lease
        return lease.name

    async def release_task(self, task_id: str, *, cleanup: bool = True) -> None:
        lease = self._leases.pop(task_id, None)
        if lease is not None:
            await self._pool.release(lease, cleanup=cleanup)

    async def release(self, namespace: str) -> None:
        for task_id, lease in list(self._leases.items()):
            if lease.name == namespace:
                await self.release_task(task_id)

    async def stats(self) -> PoolStats:
        return await self._pool.stats()

    def namespace_for(self, tenant: Any) -> str:
        return tenant.namespace


__all__ = [
    "KubernetesNamespaceProvisioner",
    "NamespacePool",
    "NamespaceProvisioner",
    "PoolMetrics",
    "PooledNamespacePool",
    "namespace_manifest",
    "namespace_spec_for_tenant",
    "network_policy_manifest",
    "service_account_manifest",
]