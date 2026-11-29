"""T14-01/T14-03: tenant bundle rendering and NetworkPolicy semantics."""

from __future__ import annotations

import json

from services.runner.renders.tenant import (
    PSS_VERSION,
    TenantRenderConfig,
    render_tenant_bundle,
)
from tests.conftest import make_tenant
from tidal.models import Tenant, TenantQuota


def _by_kind(bundle: list[dict], kind: str) -> list[dict]:
    return [obj for obj in bundle if obj["kind"] == kind]


def _by_name(bundle: list[dict], name: str) -> dict:
    matches = [obj for obj in bundle if obj["metadata"]["name"] == name]
    assert len(matches) == 1
    return matches[0]


def test_render_tenant_bundle_order(tenant: Tenant) -> None:
    kinds = [obj["kind"] for obj in render_tenant_bundle(tenant)]
    assert kinds == [
        "Namespace",
        "ResourceQuota",
        "LimitRange",
        "NetworkPolicy",
        "NetworkPolicy",
        "ServiceAccount",
        "Role",
        "RoleBinding",
        "LocalQueue",
    ]


def test_quota_numbers_from_tenant() -> None:
    tenant = make_tenant(
        id="7", namespace="tidal-u-7", quota=TenantQuota(max_concurrent=10)
    )
    quota = _by_name(render_tenant_bundle(tenant), "tidal-quota")
    hard = quota["spec"]["hard"]
    assert hard["requests.cpu"] == "20"
    assert hard["requests.memory"] == "40Gi"
    assert hard["limits.cpu"] == "20"
    assert hard["pods"] == "20"
    assert hard["count/jobs.batch"] == "40"
    assert hard["requests.ephemeral-storage"] == "100Gi"
    assert hard["persistentvolumeclaims"] == "4"


def test_pss_labels_fixed_version(tenant: Tenant) -> None:
    namespace = _by_kind(render_tenant_bundle(tenant), "Namespace")[0]
    labels = namespace["metadata"]["labels"]
    assert PSS_VERSION == "v1.34"
    assert labels["pod-security.kubernetes.io/enforce"] == "restricted"
    assert labels["pod-security.kubernetes.io/enforce-version"] == "v1.34"
    assert labels["pod-security.kubernetes.io/audit"] == "restricted"
    assert labels["pod-security.kubernetes.io/warn"] == "restricted"


def test_template_hash_stable_and_bounded(tenant: Tenant) -> None:
    first = render_tenant_bundle(tenant)
    second = render_tenant_bundle(tenant)
    assert first == second
    for obj in first:
        value = obj["metadata"]["labels"]["tidal.io/template-hash"]
        assert 0 < len(value) <= 63


def test_all_objects_managed_and_tenant_labeled(tenant: Tenant) -> None:
    for obj in render_tenant_bundle(tenant):
        labels = obj["metadata"]["labels"]
        assert labels["tidal.io/managed-by"] == "tidal"
        assert labels["tidal.io/tenant"] == "10086"


def test_kueue_disabled_omits_local_queue(tenant: Tenant) -> None:
    bundle = render_tenant_bundle(tenant, TenantRenderConfig(kueue_enabled=False))
    assert _by_kind(bundle, "LocalQueue") == []


def test_default_deny_both_directions(tenant: Tenant) -> None:
    policy = _by_name(render_tenant_bundle(tenant), "default-deny")
    assert policy["spec"]["podSelector"] == {}
    assert policy["spec"]["policyTypes"] == ["Ingress", "Egress"]
    assert "ingress" not in policy["spec"]
    assert "egress" not in policy["spec"]


def test_egress_only_allowlist(tenant: Tenant) -> None:
    policy = _by_name(render_tenant_bundle(tenant), "allow-platform-egress")
    assert policy["spec"]["policyTypes"] == ["Egress"]
    assert "ingress" not in policy["spec"]
    serialized = json.dumps(policy)
    assert "kube-dns" in serialized
    assert "model-gateway" in serialized
    assert "mcp-gateway" in serialized
    assert "tidal-runner" in serialized
    assert "8002" in serialized
    assert "9000" in serialized
    ports = {
        port["port"]
        for rule in policy["spec"]["egress"]
        for port in rule.get("ports", [])
    }
    assert {53, 8443, 8002, 9000} <= ports


def test_no_metadata_or_kubelet_route(tenant: Tenant) -> None:
    serialized = json.dumps(render_tenant_bundle(tenant))
    assert "169.254" not in serialized
    assert "10250" not in serialized


def test_service_account_has_no_k8s_permissions(tenant: Tenant) -> None:
    bundle = render_tenant_bundle(tenant)
    sa = _by_name(bundle, "tidal-agent")
    assert sa["automountServiceAccountToken"] is False
    role = [obj for obj in bundle if obj["kind"] == "Role"][0]
    assert role["rules"] == []
    binding = [obj for obj in bundle if obj["kind"] == "RoleBinding"][0]
    assert binding["roleRef"]["kind"] == "Role"
    assert binding["subjects"][0]["kind"] == "ServiceAccount"