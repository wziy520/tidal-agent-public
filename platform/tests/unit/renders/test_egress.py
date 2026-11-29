"""E2-T3: five-layer egress NetworkPolicy generator and escape evaluation."""

from __future__ import annotations

import pytest

from services.runner.renders.egress import (
    EgressConfig,
    EgressDestination,
    EgressPolicyError,
    evaluate_egress,
    five_layer_controls,
    render_egress_policies,
    validate_cilium_policy,
)

INTERNAL_IP = "10.20.40.10"
MODEL_IP = "10.20.41.10"
METADATA_IP = "169.254.169.254"
PUBLIC_IP = "93.184.216.34"


def config(mode: str = "airgap_b", **overrides) -> EgressConfig:
    values = {
        "mode": mode,
        "bu": "bu-auto",
        "tenant_id": "tenant-1",
        "namespace": "tidal-dept-battery",
        "control_namespace": "tidal-system",
        "external_allow_cidrs": ("10.30.0.0/16",),
        "internet_proxy_cidr": "10.40.0.0/16" if mode == "airgap_c" else None,
    }
    values.update(overrides)
    return EgressConfig(**values)


def docs(mode: str = "airgap_b", **overrides) -> dict[str, dict]:
    rendered = render_egress_policies(config(mode, **overrides))
    return {f"{doc['kind']}/{doc['metadata']['name']}": doc for doc in rendered}


# ---------------------------------------------------------------------------
# Cilium semantics traps: empty rules, deny precedence, explicit DNS/NTP.
# ---------------------------------------------------------------------------


def test_empty_rule_set_is_invalid() -> None:
    with pytest.raises(EgressPolicyError):
        validate_cilium_policy(
            {
                "apiVersion": "cilium.io/v2",
                "kind": "CiliumClusterwideNetworkPolicy",
                "metadata": {"name": "empty"},
                "spec": {"endpointSelector": {"matchLabels": {}}, "egress": []},
            }
        )


def test_deny_all_entity_rule_is_rejected() -> None:
    with pytest.raises(EgressPolicyError):
        validate_cilium_policy(
            {
                "apiVersion": "cilium.io/v2",
                "kind": "CiliumClusterwideNetworkPolicy",
                "metadata": {"name": "bad"},
                "spec": {
                    "endpointSelector": {"matchLabels": {}},
                    "egressDeny": [{"toEntities": ["all"]}],
                },
            }
        )


def test_clusterwide_policy_is_valid() -> None:
    policy = docs()["CiliumClusterwideNetworkPolicy/tidal-agent-egress"]
    validate_cilium_policy(policy)
    assert policy["spec"]["egress"], "at least one egress rule required"
    assert policy["spec"]["egressDeny"]


def test_dns_ntp_registry_are_explicitly_allowed() -> None:
    spec = docs()["CiliumClusterwideNetworkPolicy/tidal-agent-egress"]["spec"]
    ports = {
        (rule.get("toPorts", [{}])[0].get("ports", [{}])[0].get("port"))
        for rule in spec["egress"]
        if rule.get("toPorts")
    }
    assert "53" in ports or 53 in ports
    assert "123" in ports or 123 in ports
    assert "443" in ports or 443 in ports
    assert "9000" in ports or 9000 in ports


def test_metadata_and_control_plane_ports_are_denied() -> None:
    spec = docs()["CiliumClusterwideNetworkPolicy/tidal-agent-egress"]["spec"]
    denied_cidrs = {
        item.get("cidr")
        for rule in spec["egressDeny"]
        for item in rule.get("toCIDR", []) + rule.get("toCIDRSet", [])
    }
    assert "169.254.0.0/16" in denied_cidrs
    denied_ports = {
        int(port["port"])
        for rule in spec["egressDeny"]
        for ports in rule.get("toPorts", [])
        for port in ports.get("ports", [])
    }
    assert {10250, 2379, 6443}.issubset(denied_ports)


def test_agent_ingress_is_denied_entirely() -> None:
    spec = docs()["CiliumClusterwideNetworkPolicy/tidal-agent-egress"]["spec"]
    assert spec["ingressDeny"] == [{"fromEntities": ["all"]}]


def test_cross_bu_egress_is_denied_by_label() -> None:
    policy = docs()["CiliumNetworkPolicy/tidal-cross-bu-deny"]
    selector = policy["spec"]["egressDeny"][0]["toEndpoints"][0]
    expression = selector["matchExpressions"][0]
    assert expression["key"] == "tidal.io/bu"
    assert expression["operator"] == "NotIn"
    assert "platform" in expression["values"]


def test_default_deny_network_policies_rendered() -> None:
    rendered = docs()
    default = rendered["NetworkPolicy/tidal-egress-default-deny"]
    assert default["spec"]["podSelector"] == {"matchLabels": {"tidal.io/managed-by": "tidal"}}
    assert set(default["spec"]["policyTypes"]) == {"Ingress", "Egress"}
    allow = rendered["NetworkPolicy/tidal-egress-allowlist"]
    assert allow["spec"]["egress"]


# ---------------------------------------------------------------------------
# Airgap A/B/C and escape simulation.
# ---------------------------------------------------------------------------


def test_airgap_a_has_no_external_path() -> None:
    cfg = config("airgap_a", external_allow_cidrs=())
    rendered = docs("airgap_a", external_allow_cidrs=())
    assert all(
        item.get("cidr") != "0.0.0.0/0"
        for policy in rendered.values()
        for rule in policy.get("spec", {}).get("egress", [])
        for item in rule.get("toCIDR", []) + rule.get("toCIDRSet", [])
    )
    denied, reason = evaluate_egress(cfg, EgressDestination(host=PUBLIC_IP, ip=PUBLIC_IP))
    assert denied is False
    assert reason == "default_deny"


def test_airgap_a_rejects_internet_proxy_configuration() -> None:
    with pytest.raises(ValueError):
        config("airgap_a", internet_proxy_cidr="10.40.0.0/16")


def test_airgap_b_allows_only_allowlisted_domain_cidr() -> None:
    cfg = config("airgap_b")
    allowed, reason = evaluate_egress(
        cfg, EgressDestination(host="10.30.1.5", ip="10.30.1.5", port=443)
    )
    assert allowed is True
    assert reason == "external_allowlist"
    denied, reason = evaluate_egress(cfg, EgressDestination(host=PUBLIC_IP, ip=PUBLIC_IP))
    assert denied is False
    assert reason == "default_deny"


def test_airgap_c_proxy_is_read_only_and_l1_only() -> None:
    cfg = config("airgap_c")
    allowed, reason = evaluate_egress(
        cfg,
        EgressDestination(
            host="10.40.0.10", ip="10.40.0.10", port=3128, data_level="L1"
        ),
    )
    assert allowed is True
    assert reason == "internet_proxy"
    denied, reason = evaluate_egress(
        cfg,
        EgressDestination(
            host="10.40.0.10", ip="10.40.0.10", port=3128, data_level="L2"
        ),
    )
    assert denied is False
    assert reason == "proxy_l1_only"


def test_escape_attempts_are_blocked() -> None:
    cfg = config()
    metadata, reason = evaluate_egress(
        cfg, EgressDestination(host=METADATA_IP, ip=METADATA_IP)
    )
    assert metadata is False
    assert reason == "metadata_denied"

    kubelet, reason = evaluate_egress(
        cfg, EgressDestination(host="10.0.0.1", ip="10.0.0.1", port=10250)
    )
    assert kubelet is False
    assert reason == "control_plane_port_denied"

    foreign_bu, reason = evaluate_egress(
        cfg,
        EgressDestination(
            host="10.50.0.9", ip="10.50.0.9", port=8443, bu="bu-other"
        ),
    )
    assert foreign_bu is False
    assert reason == "cross_bu_denied"


def test_internal_dependencies_are_allowed() -> None:
    cfg = config()
    dns, _ = evaluate_egress(
        cfg,
        EgressDestination(
            host="10.96.0.10", ip="10.96.0.10", port=53, namespace="kube-system"
        ),
    )
    assert dns is True
    model, reason = evaluate_egress(
        cfg,
        EgressDestination(
            host=MODEL_IP,
            ip=MODEL_IP,
            port=8443,
            namespace="tidal-system",
            app="model-gateway",
        ),
    )
    assert model is True
    assert reason == "platform_gateway"
    registry, reason = evaluate_egress(
        cfg, EgressDestination(host=INTERNAL_IP, ip=INTERNAL_IP, port=443)
    )
    assert registry is True
    assert reason == "internal_registry"


def test_five_layer_controls_are_declared() -> None:
    controls = five_layer_controls(config())
    assert [item.layer for item in controls] == ["L1", "L2", "L3", "L4", "L5"]
    assert all(item.enforced for item in controls)
    assert controls[0].control == "route_firewall"
    assert controls[1].control == "cilium_default_deny"


def test_required_labels_rejected_when_blank() -> None:
    with pytest.raises(ValueError):
        EgressConfig(mode="airgap_b", bu="", tenant_id="t", namespace="n")