"""Iter4-A1: tenant egress policies force DNS through the RPZ resolver."""

from __future__ import annotations

from services.runner.renders.egress import EgressConfig, render_egress_policies


def _config(**overrides) -> EgressConfig:
    values = {
        "mode": "airgap_b",
        "bu": "bu-auto",
        "tenant_id": "tenant-1",
        "namespace": "tidal-u-1",
        "dns_rpz_namespace": "tidal-system",
    }
    values.update(overrides)
    return EgressConfig(**values)


def _clusterwide(config: EgressConfig) -> dict:
    for document in render_egress_policies(config):
        if document["kind"] == "CiliumClusterwideNetworkPolicy":
            return document
    raise AssertionError("clusterwide policy not rendered")


def test_dns_rule_targets_rpz_when_configured() -> None:
    policy = _clusterwide(_config())
    dns_rule = policy["spec"]["egress"][0]
    labels = dns_rule["toEndpoints"][0]["matchLabels"]
    assert labels["k8s:io.kubernetes.pod.namespace"] == "tidal-system"
    assert labels["app.kubernetes.io/name"] == "tidal-dns-rpz"
    assert {port["port"] for port in dns_rule["toPorts"][0]["ports"]} == {53}


def test_dns_falls_back_to_kube_dns_when_rpz_not_configured() -> None:
    policy = _clusterwide(_config(dns_rpz_namespace=None))
    labels = policy["spec"]["egress"][0]["toEndpoints"][0]["matchLabels"]
    assert labels["k8s-app"] == "kube-dns"


def test_dot_port_is_explicitly_denied() -> None:
    policy = _clusterwide(_config())
    deny = policy["spec"]["egressDeny"]
    denied = {
        (port["port"], port["protocol"])
        for rule in deny
        for entry in rule.get("toPorts", [])
        for port in entry["ports"]
    }
    assert (853, "TCP") in denied
    assert (853, "UDP") in denied