"""T14-02: idempotent SSA apply, prune, drift and Kueue degradation."""

from __future__ import annotations

from services.runner.provisioner import TenantProvisioner
from tests.unit.runner.conftest import FIXED_NOW
from tidal.errors import NotFound


def _provisioner(fake_k8s):
    return TenantProvisioner(gateway=fake_k8s, clock=lambda: FIXED_NOW)


async def test_apply_uses_ssa_field_manager(fake_k8s, tenant) -> None:
    result = await _provisioner(fake_k8s).ensure(tenant)
    assert [fm for fm, _obj in fake_k8s.applied] == ["tidal-runner"] * 9
    assert len(result.applied) == 9
    assert result.degraded == ()
    kinds = [obj["kind"] for _fm, obj in fake_k8s.applied]
    assert kinds[0] == "Namespace"
    assert kinds[-1] == "LocalQueue"


async def test_apply_twice_no_change(fake_k8s, tenant) -> None:
    provisioner = _provisioner(fake_k8s)
    await provisioner.ensure(tenant)
    applies = len(fake_k8s.applied)
    second = await provisioner.ensure(tenant)
    assert len(fake_k8s.applied) == applies
    assert second.applied == ()


async def test_drift_reapplied_on_hash_change(fake_k8s, tenant) -> None:
    provisioner = _provisioner(fake_k8s)
    await provisioner.ensure(tenant)
    before = len(fake_k8s.applied)
    key = ("ResourceQuota", tenant.namespace, "tidal-quota")
    drifted = fake_k8s.objects[key]
    drifted["metadata"]["labels"]["tidal.io/template-hash"] = "drifted"
    result = await provisioner.ensure(tenant)
    assert len(fake_k8s.applied) == before + 1
    assert result.applied[0].kind == "ResourceQuota"
    assert fake_k8s.objects[key]["metadata"]["labels"]["tidal.io/template-hash"] != "drifted"


async def test_prune_only_managed_objects(fake_k8s, tenant) -> None:
    fake_k8s.objects[("NetworkPolicy", tenant.namespace, "stale-policy")] = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {
            "name": "stale-policy",
            "namespace": tenant.namespace,
            "labels": {"tidal.io/managed-by": "tidal"},
        },
        "spec": {},
    }
    fake_k8s.objects[("ConfigMap", tenant.namespace, "user-owned")] = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "user-owned", "namespace": tenant.namespace},
    }
    result = await _provisioner(fake_k8s).ensure(tenant)
    pruned_names = {ref.name for ref in result.pruned}
    assert "stale-policy" in pruned_names
    assert "user-owned" not in pruned_names
    assert all(
        obj["metadata"]["name"] != "user-owned" for obj in fake_k8s.deleted_objects
    )


async def test_kueue_missing_degrades(fake_k8s, tenant) -> None:
    fake_k8s.applied_errors["LocalQueue"] = NotFound("no CRD")
    result = await _provisioner(fake_k8s).ensure(tenant)
    assert len(result.applied) == 8
    assert [ref.kind for ref in result.degraded] == ["LocalQueue"]