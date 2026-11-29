"""E1-T8: production launches lease pooled namespaces, not tenant passthrough."""

from __future__ import annotations

import pytest

from services.runner.namespace_pool import (
    KubernetesNamespaceProvisioner,
    NamespacePool,
    PooledNamespacePool,
    namespace_spec_for_tenant,
)
from tests.conftest import make_task, make_tenant
from tests.unit.runner.conftest import FIXED_NOW, FakeK8sGateway
from tidal.tenancy import NamespacePoolConfig, NamespacePoolExhausted


def _pool(gateway: FakeK8sGateway, *, max_namespaces: int = 10) -> PooledNamespacePool:
    return PooledNamespacePool(
        NamespacePool(
            KubernetesNamespaceProvisioner(gateway),
            config=NamespacePoolConfig(min_warm=0, max_namespaces=max_namespaces),
            clock=lambda: FIXED_NOW,
        )
    )


async def test_acquire_creates_namespace_sa_and_netpol_then_releases() -> None:
    gateway = FakeK8sGateway()
    pool = _pool(gateway)
    task = make_task(id="task-1", created_at=FIXED_NOW, updated_at=FIXED_NOW)
    tenant = make_tenant(
        id="tenant-1", namespace="tidal-u-u-1", created_at=FIXED_NOW
    )

    namespace = await pool.acquire_for(task, tenant)
    assert namespace == "tidal-u-u-1"
    kinds = [obj["kind"] for _fm, obj in gateway.applied]
    assert kinds == ["Namespace", "ServiceAccount", "NetworkPolicy"]
    stats = await pool.stats()
    assert stats.total == 1 and stats.in_use == 1

    await pool.release_task(task.id)
    stats = await pool.stats()
    assert stats.total == 1 and stats.in_use == 0


async def test_pool_cap_is_enforced_for_distinct_namespaces() -> None:
    gateway = FakeK8sGateway()
    pool = _pool(gateway, max_namespaces=1)
    first = make_task(id="task-1", created_at=FIXED_NOW, updated_at=FIXED_NOW)
    second = make_task(id="task-2", created_at=FIXED_NOW, updated_at=FIXED_NOW)
    tenant_a = make_tenant(id="a", namespace="tidal-t-a", created_at=FIXED_NOW)
    tenant_b = make_tenant(id="b", namespace="tidal-t-b", created_at=FIXED_NOW)

    await pool.acquire_for(first, tenant_a)
    with pytest.raises(NamespacePoolExhausted):
        await pool.acquire_for(second, tenant_b)


async def test_two_tasks_share_one_department_namespace() -> None:
    gateway = FakeK8sGateway()
    pool = _pool(gateway)
    tenant = make_tenant(
        id="tenant-1", namespace="tidal-dept-battery", created_at=FIXED_NOW
    )
    first = make_task(id="task-1", created_at=FIXED_NOW, updated_at=FIXED_NOW)
    second = make_task(id="task-2", created_at=FIXED_NOW, updated_at=FIXED_NOW)

    await pool.acquire_for(first, tenant)
    await pool.acquire_for(second, tenant)
    stats = await pool.stats()
    assert stats.total == 1 and stats.in_use == 1  # one namespace, two tasks
    namespaces = [obj for _fm, obj in gateway.applied if obj["kind"] == "Namespace"]
    assert len(namespaces) == 1


async def test_release_by_namespace_and_invalid_name_fallback() -> None:
    gateway = FakeK8sGateway()
    pool = _pool(gateway)
    tenant = make_tenant(
        id="tenant-1", namespace="tidal-u-u-1", created_at=FIXED_NOW
    )
    first = make_task(id="task-1", created_at=FIXED_NOW, updated_at=FIXED_NOW)
    second = make_task(id="task-2", created_at=FIXED_NOW, updated_at=FIXED_NOW)
    await pool.acquire_for(first, tenant)
    await pool.acquire_for(second, tenant)
    await pool.release("tidal-u-u-1")
    stats = await pool.stats()
    assert stats.in_use == 0

    broken = make_tenant(
        id="Tenant One!", namespace="Bad Name", created_at=FIXED_NOW
    )
    spec = namespace_spec_for_tenant(broken)
    assert spec.name == "tidal-t-tenant-one"