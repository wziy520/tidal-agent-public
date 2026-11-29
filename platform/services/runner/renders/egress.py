"""Five-layer egress NetworkPolicy generator (Spec 10 §3.2.2, E2-T3).

Renders Cilium and Kubernetes network policies that implement default-deny
egress for Agent pods while explicitly allowing DNS, NTP, the internal
registry, object storage and the platform gateways.  Cloud metadata
(``169.254.0.0/16``) and control-plane ports are denied explicitly, and each BU
gets a policy that denies cross-BU endpoints by label.

The module also exposes a small evaluator used by escape drills and tests; it
mirrors the rendered policy without needing a cluster.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "EgressConfig",
    "EgressDestination",
    "EgressPolicyError",
    "LayerControl",
    "evaluate_egress",
    "five_layer_controls",
    "render_egress_policies",
    "validate_cilium_policy",
]

AIRGAP_MODES = frozenset({"airgap_a", "airgap_b", "airgap_c"})
MANAGED_BY_LABEL = "tidal.io/managed-by"
BU_LABEL = "tidal.io/bu"
MANAGED_BY_VALUE = "tidal"
PLATFORM_BU = "platform"
DEFAULT_METADATA_CIDRS = ("169.254.0.0/16",)
DEFAULT_CONTROL_PLANE_PORTS = (10250, 2379, 6443)


class EgressPolicyError(ValueError):
    """Rendered Cilium policy is unsafe or would not deny by default."""


@dataclass(frozen=True)
class EgressConfig:
    mode: str
    bu: str
    tenant_id: str
    namespace: str
    control_namespace: str = "tidal-system"
    dns_namespace: str = "kube-system"
    dns_pod_label: str = "kube-dns"
    ntp_cidr: str = "10.10.0.0/24"
    ntp_port: int = 123
    registry_cidr: str = "10.20.40.0/24"
    registry_port: int = 443
    object_storage_cidr: str = "10.20.30.0/24"
    object_storage_port: int = 9000
    gateway_port: int = 8443
    runner_port: int = 8002
    egress_gateway_cidr: str | None = None
    egress_gateway_port: int = 8443
    external_allow_cidrs: tuple[str, ...] = ()
    internet_proxy_cidr: str | None = None
    internet_proxy_port: int = 3128
    metadata_cidrs: tuple[str, ...] = DEFAULT_METADATA_CIDRS
    control_plane_ports: tuple[int, ...] = DEFAULT_CONTROL_PLANE_PORTS
    cluster_service_cidr: str = "10.96.0.0/12"
    endpoint_suffixes: tuple[str, ...] = (".corp.internal",)
    # When set, DNS is restricted to the RPZ resolver instead of kube-dns.
    dns_rpz_namespace: str | None = None
    dns_rpz_app: str = "tidal-dns-rpz"
    blocked_dns_ports: tuple[int, ...] = (853,)
    extra_labels: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.mode not in AIRGAP_MODES:
            raise ValueError(f"unknown airgap mode: {self.mode}")
        for name in ("bu", "tenant_id", "namespace"):
            if not str(getattr(self, name)).strip():
                raise ValueError(f"{name} must not be empty")
        for cidr in self._all_cidrs():
            try:
                ipaddress.ip_network(cidr, strict=False)
            except ValueError as exc:
                raise ValueError(f"invalid CIDR: {cidr}") from exc
        if self.mode == "airgap_a":
            if self.external_allow_cidrs:
                raise ValueError("airgap A cannot have external CIDR allowlists")
            if self.internet_proxy_cidr:
                raise ValueError("airgap A cannot have an internet proxy")
        if self.mode == "airgap_b" and self.internet_proxy_cidr:
            raise ValueError("airgap B cannot have an internet proxy")
        if not self.control_plane_ports:
            raise ValueError("control-plane ports must be explicitly denied")

    def _all_cidrs(self) -> Iterable[str]:
        yield self.ntp_cidr
        yield self.registry_cidr
        yield self.object_storage_cidr
        yield from self.metadata_cidrs
        yield from self.external_allow_cidrs
        yield self.cluster_service_cidr
        if self.egress_gateway_cidr:
            yield self.egress_gateway_cidr
        if self.internet_proxy_cidr:
            yield self.internet_proxy_cidr


@dataclass(frozen=True)
class EgressDestination:
    host: str
    ip: str | None = None
    port: int = 443
    namespace: str | None = None
    app: str | None = None
    bu: str | None = None
    data_level: str = "L2"


@dataclass(frozen=True)
class LayerControl:
    layer: str
    control: str
    enforced: bool
    evidence: str


def _labels(config: EgressConfig, extra: dict[str, str] | None = None) -> dict[str, str]:
    labels = {
        MANAGED_BY_LABEL: MANAGED_BY_VALUE,
        BU_LABEL: config.bu,
    }
    if extra:
        labels.update(extra)
    return labels


def _ports(*ports: tuple[int, str]) -> list[dict[str, Any]]:
    return [{"port": port, "protocol": protocol} for port, protocol in ports]


def _to_endpoints(namespace: str, app: str, port: int) -> dict[str, Any]:
    return {
        "toEndpoints": [
            {
                "matchLabels": {
                    "k8s:io.kubernetes.pod.namespace": namespace,
                    "app": app,
                }
            }
        ],
        "toPorts": [{"ports": [{"port": port, "protocol": "TCP"}]}],
    }


def _dns_rule(config: EgressConfig) -> dict[str, Any]:
    if config.dns_rpz_namespace:
        labels = {
            "k8s:io.kubernetes.pod.namespace": config.dns_rpz_namespace,
            "app.kubernetes.io/name": config.dns_rpz_app,
        }
    else:
        labels = {
            "k8s:io.kubernetes.pod.namespace": config.dns_namespace,
            "k8s-app": config.dns_pod_label,
        }
    return {
        "toEndpoints": [{"matchLabels": labels}],
        "toPorts": [
            {
                "ports": [
                    {"port": 53, "protocol": "UDP"},
                    {"port": 53, "protocol": "TCP"},
                ]
            }
        ],
    }


def render_clusterwide_policy(config: EgressConfig) -> dict[str, Any]:
    egress: list[dict[str, Any]] = [
        _dns_rule(config),
        {
            "toCIDR": [{"cidr": config.ntp_cidr}],
            "toPorts": [{"ports": [{"port": config.ntp_port, "protocol": "UDP"}]}],
        },
        _to_endpoints(config.control_namespace, "model-gateway", config.gateway_port),
        _to_endpoints(config.control_namespace, "mcp-gateway", config.gateway_port),
        _to_endpoints(config.control_namespace, "tidal-runner", config.runner_port),
        {
            "toCIDR": [{"cidr": config.registry_cidr}],
            "toPorts": [{"ports": [{"port": config.registry_port, "protocol": "TCP"}]}],
        },
        {
            "toCIDR": [{"cidr": config.object_storage_cidr}],
            "toPorts": [
                {"ports": [{"port": config.object_storage_port, "protocol": "TCP"}]}
            ],
        },
        {
            "toEndpoints": [{"matchLabels": {BU_LABEL: config.bu}}],
        },
    ]
    if config.egress_gateway_cidr:
        egress.append(
            {
                "toCIDR": [{"cidr": config.egress_gateway_cidr}],
                "toPorts": [
                    {"ports": [{"port": config.egress_gateway_port, "protocol": "TCP"}]}
                ],
            }
        )
    if config.mode == "airgap_b":
        for cidr in config.external_allow_cidrs:
            egress.append(
                {
                    "toCIDR": [{"cidr": cidr}],
                    "toPorts": [{"ports": [{"port": 443, "protocol": "TCP"}]}],
                }
            )
    if config.mode == "airgap_c" and config.internet_proxy_cidr:
        egress.append(
            {
                "toCIDR": [{"cidr": config.internet_proxy_cidr}],
                "toPorts": [
                    {"ports": [{"port": config.internet_proxy_port, "protocol": "TCP"}]}
                ],
            }
        )

    policy = {
        "apiVersion": "cilium.io/v2",
        "kind": "CiliumClusterwideNetworkPolicy",
        "metadata": {"name": "tidal-agent-egress", "labels": _labels(config)},
        "spec": {
            "endpointSelector": {
                "matchLabels": {
                    MANAGED_BY_LABEL: MANAGED_BY_VALUE,
                    BU_LABEL: config.bu,
                }
            },
            "egress": egress,
            "egressDeny": [
                {
                    "toCIDR": [
                        {"cidr": cidr} for cidr in config.metadata_cidrs
                    ]
                },
                {
                    "toPorts": [
                        {
                            "ports": [
                                {"port": port, "protocol": "TCP"}
                                for port in config.control_plane_ports
                            ]
                        }
                    ]
                },
                {
                    # DoT (853) is never permitted, even to allowlisted hosts.
                    "toPorts": [
                        {
                            "ports": [
                                {"port": port, "protocol": protocol}
                                for port in config.blocked_dns_ports
                                for protocol in ("TCP", "UDP")
                            ]
                        }
                    ]
                },
            ],
            "ingressDeny": [{"fromEntities": ["all"]}],
        },
    }
    validate_cilium_policy(policy)
    return policy


def render_bu_policy(config: EgressConfig) -> dict[str, Any]:
    return {
        "apiVersion": "cilium.io/v2",
        "kind": "CiliumNetworkPolicy",
        "metadata": {
            "name": "tidal-cross-bu-deny",
            "namespace": config.namespace,
            "labels": _labels(config),
        },
        "spec": {
            "endpointSelector": {
                "matchLabels": {MANAGED_BY_LABEL: MANAGED_BY_VALUE}
            },
            "egress": [
                {"toEndpoints": [{"matchLabels": {BU_LABEL: config.bu}}]},
                _to_endpoints(
                    config.control_namespace, "model-gateway", config.gateway_port
                ),
                _to_endpoints(
                    config.control_namespace, "mcp-gateway", config.gateway_port
                ),
            ],
            "egressDeny": [
                {
                    "toEndpoints": [
                        {
                            "matchExpressions": [
                                {
                                    "key": BU_LABEL,
                                    "operator": "NotIn",
                                    "values": [config.bu, PLATFORM_BU],
                                }
                            ]
                        }
                    ]
                }
            ],
        },
    }


def render_namespace_policies(config: EgressConfig) -> tuple[dict[str, Any], ...]:
    deny = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {
            "name": "tidal-egress-default-deny",
            "namespace": config.namespace,
            "labels": _labels(config),
        },
        "spec": {
            "podSelector": {"matchLabels": {MANAGED_BY_LABEL: MANAGED_BY_VALUE}},
            "policyTypes": ["Ingress", "Egress"],
        },
    }
    allow = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {
            "name": "tidal-egress-allowlist",
            "namespace": config.namespace,
            "labels": _labels(config),
        },
        "spec": {
            "podSelector": {"matchLabels": {MANAGED_BY_LABEL: MANAGED_BY_VALUE}},
            "policyTypes": ["Egress"],
            "egress": [
                {
                    "to": [
                        {
                            "namespaceSelector": {
                                "matchLabels": {
                                    "kubernetes.io/metadata.name": config.dns_namespace
                                }
                            },
                            "podSelector": {
                                "matchLabels": {"k8s-app": config.dns_pod_label}
                            },
                        }
                    ],
                    "ports": _ports((53, "UDP"), (53, "TCP")),
                },
                {
                    "to": [{"ipBlock": {"cidr": config.registry_cidr}}],
                    "ports": _ports((config.registry_port, "TCP")),
                },
                {
                    "to": [{"ipBlock": {"cidr": config.ntp_cidr}}],
                    "ports": _ports((config.ntp_port, "UDP")),
                },
                {
                    "to": [
                        {
                            "namespaceSelector": {
                                "matchLabels": {
                                    "kubernetes.io/metadata.name": config.control_namespace
                                }
                            },
                            "podSelector": {
                                "matchLabels": {"app": "model-gateway"}
                            },
                        }
                    ],
                    "ports": _ports((config.gateway_port, "TCP")),
                },
                {
                    "to": [{"ipBlock": {"cidr": config.object_storage_cidr}}],
                    "ports": _ports((config.object_storage_port, "TCP")),
                },
            ],
        },
    }
    return deny, allow


def render_egress_policies(config: EgressConfig) -> tuple[dict[str, Any], ...]:
    """Render the complete five-layer egress policy bundle."""

    return (
        render_clusterwide_policy(config),
        render_bu_policy(config),
        *render_namespace_policies(config),
    )


def validate_cilium_policy(policy: dict[str, Any]) -> None:
    """Reject the two classic Cilium fail-open mistakes."""

    if not isinstance(policy, dict):
        raise EgressPolicyError("policy must be a mapping")
    spec = policy.get("spec")
    if not isinstance(spec, dict):
        raise EgressPolicyError("policy spec is missing")
    egress = spec.get("egress") or []
    egress_deny = spec.get("egressDeny") or []
    if not egress and not egress_deny:
        raise EgressPolicyError(
            "Cilium default-deny requires at least one egress/egressDeny rule"
        )
    if not egress:
        raise EgressPolicyError(
            "deny-only policies are rejected: an allowlist is mandatory"
        )
    for rule in egress_deny:
        entities = set(rule.get("toEntities") or ())
        if "all" in entities:
            raise EgressPolicyError(
                "egressDeny 'all' would also deny the explicit allowlist"
            )
    for rule in egress:
        if rule.get("toCIDRSet"):
            for item in rule["toCIDRSet"]:
                if item.get("except") == ["0.0.0.0/0"]:
                    raise EgressPolicyError("except-all CIDR is ambiguous")


def _network(value: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
    return ipaddress.ip_network(value, strict=False)


def _in_cidrs(ip: str | None, cidrs: Iterable[str]) -> bool:
    if not ip:
        return False
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(address in _network(cidr) for cidr in cidrs)


def evaluate_egress(
    config: EgressConfig, destination: EgressDestination
) -> tuple[bool, str]:
    """Pure evaluator used by escape drills; mirrors the rendered policy."""

    if _in_cidrs(destination.ip, config.metadata_cidrs):
        return False, "metadata_denied"
    if destination.port in config.control_plane_ports:
        return False, "control_plane_port_denied"
    if destination.namespace == config.dns_namespace and destination.port == 53:
        return True, "dns_allowed"
    if destination.bu and destination.bu not in {config.bu, PLATFORM_BU}:
        return False, "cross_bu_denied"
    if (
        destination.namespace == config.control_namespace
        and destination.app in {"model-gateway", "mcp-gateway"}
        and destination.port == config.gateway_port
    ):
        return True, "platform_gateway"
    if destination.bu == config.bu:
        return True, "intra_bu"
    if destination.port == config.runner_port and (
        destination.namespace == config.control_namespace
    ):
        return True, "platform_runner"
    if _in_cidrs(destination.ip, (config.registry_cidr,)) and (
        destination.port == config.registry_port
    ):
        return True, "internal_registry"
    if _in_cidrs(destination.ip, (config.object_storage_cidr,)) and (
        destination.port == config.object_storage_port
    ):
        return True, "object_storage"
    if _in_cidrs(destination.ip, (config.ntp_cidr,)) and (
        destination.port == config.ntp_port
    ):
        return True, "ntp"
    if config.egress_gateway_cidr and _in_cidrs(
        destination.ip, (config.egress_gateway_cidr,)
    ) and destination.port == config.egress_gateway_port:
        return True, "egress_gateway"
    if (
        config.mode == "airgap_c"
        and config.internet_proxy_cidr
        and _in_cidrs(destination.ip, (config.internet_proxy_cidr,))
        and destination.port == config.internet_proxy_port
    ):
        if destination.data_level.upper() != "L1":
            return False, "proxy_l1_only"
        return True, "internet_proxy"
    if config.mode == "airgap_b" and _in_cidrs(
        destination.ip, config.external_allow_cidrs
    ) and destination.port == 443:
        return True, "external_allowlist"
    return False, "default_deny"


def five_layer_controls(config: EgressConfig) -> tuple[LayerControl, ...]:
    """Document how each of the five egress layers is enforced."""

    route_evidence = (
        f"no default route; allowlists={list(config.external_allow_cidrs)}"
        if config.mode in {"airgap_a", "airgap_b"}
        else f"read-only proxy={config.internet_proxy_cidr}"
    )
    return (
        LayerControl("L1", "route_firewall", True, route_evidence),
        LayerControl(
            "L2",
            "cilium_default_deny",
            True,
            "CiliumClusterwideNetworkPolicy + per-BU CiliumNetworkPolicy",
        ),
        LayerControl(
            "L3",
            "egress_gateway",
            True,
            "single FQDN/SNI/DLP chokepoint (services/egressgateway)",
        ),
        LayerControl(
            "L4",
            "dns_rpz",
            True,
            "internal resolver only; DoH/DoT blocked; RPZ external NXDOMAIN",
        ),
        LayerControl(
            "L5",
            "endpoint_allowlist",
            True,
            f"model endpoint suffixes={list(config.endpoint_suffixes)}",
        ),
    )