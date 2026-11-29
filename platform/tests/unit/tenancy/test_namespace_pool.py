"""Namespace pool: acquire/release, refcounts, cap, dedicated, warm/prune."""

from __future__ import annotations

import pytest
from pydantic import ValidationError as PydanticValidationError

from services.runner.namespace_pool import NamespacePool
from tests.conftest import FIXED_NOW
from tidal.tenancy import (
    NamespacePoolConfig,
    NamespacePoolExhausted,
    NamespaceSpec,
    TenantLayer,
    namespace_spec_for_unit,
)


class FakeProvisioner:
    def __init__(self) -> None:
        self.ensured: list[str] = []
        self.deleted: list[str] = []
        self.task_objects: list[tuple[str, str, str, str]] = []
        self.cleaned: list[tuple[str, str]] = []

    async def ensure_namespace(self, spec: NamespaceSpec) -> None:
        self.ensured.append(spec.name)

    async def delete_namespace(self, name: str) -> None:
        self.deleted.append(name)

    async def ensure_task_objects(
        self,
        *,
        namespace: str,
        task_id: str,
        service_account: str,
        network_policy: str,
    ) -> None:
        self.task_objects.append(
            (namespace, task_id, service_account, network_policy)
        )

    async def cleanup_task_objects(self, *, namespace: str, task_id: str) -> None:
        self.cleaned.append((namespace, task_id))


class FakeMetrics:
    def __init__(self) -> None:
        self.values: list[int] = []

    def set_in_use(self, value: int) -> None:
        self.values.append(value)


def _spec(name: str, layer: TenantLayer = TenantLayer.EXECUTION) -> NamespaceSpec:
    return NamespaceSpec(name=name, layer=layer)


def _pool(provisioner, **config_overrides):
    config = NamespacePoolConfig(
        min_warm=config_overrides.pop("min_warm", 0),
        max_namespaces=config_overrides.pop("max_namespaces", 10),
        idle_ttl_s=config_overrides.pop("idle_ttl_s", 0),
    )
    metrics = FakeMetrics()
    pool = NamespacePool(
        provisioner,
        config=config,
        clock=lambda: FIXED_NOW,
        metrics=metrics,
    )
    return pool, metrics


@pytest.mark.asyncio
async def test_acquire_release__refcount_and_task_objects():
    provisioner = FakeProvisioner()
    pool, metrics = _pool(provisioner)
    first = await pool.acquire(_spec("tidal-dept-a"), task_id="abcdef123")
    assert first.service_account == "task-abcdef12"
    assert first.network_policy == "task-abcdef12-netpol"
    assert provisioner.ensured == ["tidal-dept-a"]
    assert provisioner.task_objects[0][0] == "tidal-dept-a"
    second = await pool.acquire(_spec("tidal-dept-a"), task_id="ffffffff99")
    assert provisioner.ensured == ["tidal-dept-a"]
    stats = await pool.stats()
    assert stats.total == 1
    assert stats.in_use == 1
    await pool.release(first)
    assert provisioner.cleaned == [("tidal-dept-a", "abcdef123")]
    await pool.release(second)
    assert provisioner.cleaned[-1] == ("tidal-dept-a", "ffffffff99")
    stats = await pool.stats()
    assert stats.in_use == 0
    assert stats.warm == 1
    assert metrics.values[-1] == 0


@pytest.mark.asyncio
async def test_acquire__hard_cap_raises_and_queues():
    provisioner = FakeProvisioner()
    pool, _ = _pool(provisioner, max_namespaces=2)
    await pool.acquire(_spec("tidal-dept-a"))
    await pool.acquire(_spec("tidal-dept-b"))
    with pytest.raises(NamespacePoolExhausted) as excinfo:
        await pool.acquire(_spec("tidal-dept-c"))
    assert excinfo.value.code == "namespace_pool_exhausted"
    assert excinfo.value.http_status == 429
    stats = await pool.stats()
    assert stats.total == 2
    assert stats.exhausted


@pytest.mark.asyncio
async def test_dedicated_namespace__bypasses_pool_cap_and_is_deleted():
    provisioner = FakeProvisioner()
    pool, _ = _pool(provisioner, max_namespaces=1)
    await pool.acquire(_spec("tidal-dept-a"))
    dedicated = await pool.acquire(
        _spec("tidal-u-uid-1", TenantLayer.DEDICATED), task_id="task0001"
    )
    assert dedicated.dedicated
    lease = await pool.acquire(_spec("tidal-u-uid-1", TenantLayer.DEDICATED))
    await pool.release(dedicated)
    assert "tidal-u-uid-1" not in provisioner.deleted
    await pool.release(lease)
    assert provisioner.deleted == ["tidal-u-uid-1"]
    stats = await pool.stats()
    assert stats.total == 1


@pytest.mark.asyncio
async def test_warm_and_prune__keeps_min_warm():
    provisioner = FakeProvisioner()
    pool, _ = _pool(provisioner, min_warm=1, idle_ttl_s=0)
    created = await pool.ensure_warm(
        [_spec("tidal-dept-a"), _spec("tidal-dept-b")], now=FIXED_NOW
    )
    assert created == 2
    stats = await pool.stats()
    assert stats.warm == 2
    removed = await pool.prune(now=FIXED_NOW)
    assert removed == 1
    stats = await pool.stats()
    assert stats.total == 1
    assert stats.warm == 1


@pytest.mark.asyncio
async def test_ensure_warm__stops_at_capacity():
    provisioner = FakeProvisioner()
    pool, _ = _pool(provisioner, max_namespaces=1)
    created = await pool.ensure_warm(
        [_spec("tidal-dept-a"), _spec("tidal-dept-b")], now=FIXED_NOW
    )
    assert created == 1


@pytest.mark.asyncio
async def test_release__unknown_lease_is_idempotent():
    provisioner = FakeProvisioner()
    pool, _ = _pool(provisioner)
    lease = await pool.acquire(_spec("tidal-dept-a"))
    await pool.release(lease)
    await pool.release(lease)
    stats = await pool.stats()
    assert stats.total == 1


def test_namespace_spec__dns_name_validation():
    with pytest.raises(PydanticValidationError):
        NamespaceSpec(name="Tidal-Dept-A", layer=TenantLayer.EXECUTION)


def test_namespace_spec_for_unit__uses_execution_layer(dept_unit):
    spec = namespace_spec_for_unit(dept_unit)
    assert spec.name == "tidal-dept-dept-battery"
    assert spec.layer is TenantLayer.EXECUTION
    assert spec.org_path == dept_unit.path