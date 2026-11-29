"""Declarative tenant bundle renderer (spec 02 section 3, US-014).

``render_tenant_bundle`` returns an ordered list of plain dicts:
Namespace -> ResourceQuota/LimitRange -> NetworkPolicies -> ServiceAccount/RBAC
-> LocalQueue.  It is a pure function: same tenant/config -> same objects and
same ``tidal.io/template-hash`` labels.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from tidal.models import Tenant

MANAGED_BY_LABEL = "tidal.io/managed-by"
TENANT_LABEL = "tidal.io/tenant"
TRUST_LABEL = "tidal.io/trust"
TEMPLATE_HASH_LABEL = "tidal.io/template-hash"
MANAGED_BY_VALUE = "tidal"
PSS_VERSION = "v1.34"
KUEUE_API_VERSION = "kueue.x-k8s.io/v1beta2"
CLUSTER_QUEUE = "tidal-cq"


@dataclass(frozen=True)
class TenantRenderConfig:
    cpu_per_agent: int = 2
    mem_gb_per_agent: int = 4
    storage_gi_per_agent: int = 10
    pods_per_agent: int = 2
    jobs_per_agent: int = 4
    pvc_limit: int = 4
    default_cpu: str = "2"
    default_memory: str = "4Gi"
    default_storage: str = "10Gi"
    max_cpu: str = "8"
    max_memory: str = "32Gi"
    max_storage: str = "20Gi"
    pod_max_cpu: str = "16"
    pod_max_memory: str = "64Gi"
    cluster_queue: str = CLUSTER_QUEUE
    kueue_enabled: bool = True
    control_namespace: str = "tidal-system"
    dns_namespace: str = "kube-system"
    dns_pod_label: str = "kube-dns"
    gateway_port: int = 8443
    runner_port: int = 8002
    object_storage_cidr: str = "10.20.30.0/24"
    object_storage_port: int = 9000


def _canonical(payload: Any) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def _template_hash(obj: dict[str, Any]) -> str:
    """Hash of the object's desired shape (metadata names + spec)."""

    metadata = obj.get("metadata", {})
    core = {
        "apiVersion": obj["apiVersion"],
        "kind": obj["kind"],
        "metadata": {
            key: value
            for key, value in metadata.items()
            if key not in ("labels", "annotations")
        },
        "spec": obj.get("spec"),
        "rules": obj.get("rules"),
        "subjects": obj.get("subjects"),
        "roleRef": obj.get("roleRef"),
        "automountServiceAccountToken": obj.get("automountServiceAccountToken"),
    }
    return hashlib.sha256(_canonical(core)).hexdigest()[:63]


def _stamp(obj: dict[str, Any], tenant: Tenant) -> dict[str, Any]:
    labels = {
        TENANT_LABEL: tenant.id,
        MANAGED_BY_LABEL: MANAGED_BY_VALUE,
        TEMPLATE_HASH_LABEL: _template_hash(obj),
    }
    metadata = obj.setdefault("metadata", {})
    merged = dict(metadata.get("labels") or {})
    merged.update(labels)
    metadata["labels"] = merged
    return obj


def _namespace(tenant: Tenant) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {
            "name": tenant.namespace,
            "labels": {
                TENANT_LABEL: tenant.id,
                MANAGED_BY_LABEL: MANAGED_BY_VALUE,
                TRUST_LABEL: "untrusted",
                "pod-security.kubernetes.io/enforce": "restricted",
                "pod-security.kubernetes.io/enforce-version": PSS_VERSION,
                "pod-security.kubernetes.io/audit": "restricted",
                "pod-security.kubernetes.io/warn": "restricted",
            },
        },
    }


def _quota(tenant: Tenant, cfg: TenantRenderConfig) -> dict[str, Any]:
    concurrency = tenant.quota.max_concurrent
    return {
        "apiVersion": "v1",
        "kind": "ResourceQuota",
        "metadata": {"name": "tidal-quota", "namespace": tenant.namespace},
        "spec": {
            "hard": {
                "requests.cpu": str(concurrency * cfg.cpu_per_agent),
                "requests.memory": f"{concurrency * cfg.mem_gb_per_agent}Gi",
                "limits.cpu": str(concurrency * cfg.cpu_per_agent),
                "limits.memory": f"{concurrency * cfg.mem_gb_per_agent}Gi",
                "pods": str(concurrency * cfg.pods_per_agent),
                "count/jobs.batch": str(concurrency * cfg.jobs_per_agent),
                "requests.ephemeral-storage": (
                    f"{concurrency * cfg.storage_gi_per_agent}Gi"
                ),
                "persistentvolumeclaims": str(cfg.pvc_limit),
            }
        },
    }


def _limit_range(tenant: Tenant, cfg: TenantRenderConfig) -> dict[str, Any]:
    defaults = {
        "cpu": cfg.default_cpu,
        "memory": cfg.default_memory,
        "ephemeral-storage": cfg.default_storage,
    }
    maximum = {
        "cpu": cfg.max_cpu,
        "memory": cfg.max_memory,
        "ephemeral-storage": cfg.max_storage,
    }
    return {
        "apiVersion": "v1",
        "kind": "LimitRange",
        "metadata": {"name": "tidal-defaults", "namespace": tenant.namespace},
        "spec": {
            "limits": [
                {
                    "type": "Container",
                    "default": dict(defaults),
                    "defaultRequest": dict(defaults),
                    "max": dict(maximum),
                    "maxLimitRequestRatio": {"cpu": "2", "memory": "2"},
                },
                {
                    "type": "Pod",
                    "max": {"cpu": cfg.pod_max_cpu, "memory": cfg.pod_max_memory},
                },
            ]
        },
    }


def _default_deny(tenant: Tenant) -> dict[str, Any]:
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": "default-deny", "namespace": tenant.namespace},
        "spec": {
            "podSelector": {},
            "policyTypes": ["Ingress", "Egress"],
        },
    }


def _peer(namespace: str, app_label: str, cfg: TenantRenderConfig) -> dict[str, Any]:
    return {
        "to": [
            {
                "namespaceSelector": {  # noqa: E501 - k8s key names
                    "matchLabels": {"kubernetes.io/metadata.name": namespace}
                },
                "podSelector": {"matchLabels": {"app": app_label}},
            }
        ],
        "ports": [{"protocol": "TCP", "port": cfg.gateway_port}],
    }


def _allow_platform_egress(tenant: Tenant, cfg: TenantRenderConfig) -> dict[str, Any]:
    control = {"kubernetes.io/metadata.name": cfg.control_namespace}
    rules = [
        {
            "to": [
                {
                    "namespaceSelector": {
                        "matchLabels": {
                            "kubernetes.io/metadata.name": cfg.dns_namespace
                        }
                    },
                    "podSelector": {
                        "matchLabels": {"k8s-app": cfg.dns_pod_label}
                    },
                }
            ],
            "ports": [
                {"protocol": "UDP", "port": 53},
                {"protocol": "TCP", "port": 53},
            ],
        },
        _peer(cfg.control_namespace, "model-gateway", cfg),
        _peer(cfg.control_namespace, "mcp-gateway", cfg),
        {
            "to": [
                {
                    "namespaceSelector": {"matchLabels": control},
                    "podSelector": {"matchLabels": {"app": "tidal-runner"}},
                }
            ],
            "ports": [{"protocol": "TCP", "port": cfg.runner_port}],
        },
        {
            "to": [{"ipBlock": {"cidr": cfg.object_storage_cidr}}],
            "ports": [{"protocol": "TCP", "port": cfg.object_storage_port}],
        },
    ]
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {
            "name": "allow-platform-egress",
            "namespace": tenant.namespace,
        },
        "spec": {
            "podSelector": {"matchLabels": {MANAGED_BY_LABEL: MANAGED_BY_VALUE}},
            "policyTypes": ["Egress"],
            "egress": rules,
        },
    }


def _service_account(tenant: Tenant) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "ServiceAccount",
        "metadata": {"name": "tidal-agent", "namespace": tenant.namespace},
        "automountServiceAccountToken": False,
    }


def _role(tenant: Tenant, kind: str) -> dict[str, Any]:
    return {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": kind,
        "metadata": {"name": "tidal-agent-noop", "namespace": tenant.namespace},
        "rules": [],
    }


def _role_binding(tenant: Tenant) -> dict[str, Any]:
    return {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "RoleBinding",
        "metadata": {"name": "tidal-agent-noop", "namespace": tenant.namespace},
        "subjects": [
            {"kind": "ServiceAccount", "name": "tidal-agent", "namespace": tenant.namespace}
        ],
        "roleRef": {
            "apiGroup": "rbac.authorization.k8s.io",
            "kind": "Role",
            "name": "tidal-agent-noop",
        },
    }


def _local_queue(tenant: Tenant, cfg: TenantRenderConfig) -> dict[str, Any]:
    suffix = tenant.namespace.removeprefix("tidal-")
    return {
        "apiVersion": KUEUE_API_VERSION,
        "kind": "LocalQueue",
        "metadata": {"name": f"lq-{suffix}", "namespace": tenant.namespace},
        "spec": {"clusterQueue": cfg.cluster_queue},
    }


def render_tenant_bundle(
    tenant: Tenant, cfg: TenantRenderConfig | None = None
) -> list[dict[str, Any]]:
    """Return the ordered desired objects for a tenant namespace."""

    config = cfg or TenantRenderConfig()
    bundle: list[dict[str, Any]] = [
        _namespace(tenant),
        _quota(tenant, config),
        _limit_range(tenant, config),
        _default_deny(tenant),
        _allow_platform_egress(tenant, config),
        _service_account(tenant),
        _role(tenant, "Role"),
        _role_binding(tenant),
    ]
    if config.kueue_enabled:
        bundle.append(_local_queue(tenant, config))
    return [_stamp(obj, tenant) for obj in bundle]