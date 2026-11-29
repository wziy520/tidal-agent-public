"""Iter4-A1: RPZ/DNS and egress-gateway Helm templates are mounted safely."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[4]
TEMPLATES = REPO / "deploy" / "helm" / "tidal-agent" / "templates"
HELM = Path("/tmp/helm-dl/darwin-amd64/helm")


def _render() -> list[dict]:
    helm = shutil.which("helm") or (str(HELM) if HELM.exists() else "")
    if not helm:
        pytest.skip("helm binary is not available")
    result = subprocess.run(
        [
            helm,
            "template",
            "tidal",
            str(REPO / "deploy" / "helm" / "tidal-agent"),
            "--set",
            "egressGateway.enabled=true",
            "--set",
            "dnsRpz.deploy=true",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if isinstance(doc, dict)]


def _by_name(docs: list[dict], kind: str, name: str) -> dict:
    matches = [
        doc
        for doc in docs
        if doc.get("kind") == kind and doc.get("metadata", {}).get("name") == name
    ]
    assert matches, f"{kind}/{name} not rendered"
    return matches[0]


def test_coredns_rpz_template_is_a_real_deployment() -> None:
    text = (TEMPLATES / "coredns-rpz.yaml").read_text()
    assert "kind: Deployment" in text
    assert "tidal-dns-rpz" in text
    assert "/etc/coredns" in text
    assert "rpz.db" in text
    assert "readOnlyRootFilesystem: true" in text
    assert "allowPrivilegeEscalation: false" in text
    assert "runAsNonRoot: true" in text
    assert "NET_BIND_SERVICE" in text


def test_networkpolicy_dns_template_only_allows_dns() -> None:
    text = (TEMPLATES / "networkpolicy-dns.yaml").read_text()
    assert "kind: NetworkPolicy" in text
    assert "Egress" in text
    assert "kube-dns" in text
    assert "tidal-dns-rpz" in text
    assert "port: 53" in text


def test_egress_gateway_template_exposes_proxy_and_startup_check() -> None:
    text = (TEMPLATES / "egress-gateway.yaml").read_text()
    assert "TIDAL_EGRESS_STARTUP_CHECK" in text
    assert '"true"' in text
    assert "TIDAL_EGRESS_PROXY_LISTEN" in text
    assert "8443" in text


def test_rendered_chart_mounts_rpz_and_proxy() -> None:
    docs = _render()
    deployment = _by_name(docs, "Deployment", "tidal-dns-rpz")
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    mounts = {mount["mountPath"] for mount in container["volumeMounts"]}
    assert "/etc/coredns" in mounts
    service = _by_name(docs, "Service", "tidal-dns-rpz")
    ports = {port["name"]: port["port"] for port in service["spec"]["ports"]}
    assert ports["dns"] == 53
    assert ports["dns-tcp"] == 53

    policy = _by_name(docs, "NetworkPolicy", "tidal-agent-dns-only")
    assert policy["spec"]["policyTypes"] == ["Egress"]
    rule = policy["spec"]["egress"][0]
    assert rule["ports"] == [{"port": 53, "protocol": "UDP"}, {"port": 53, "protocol": "TCP"}]

    gateway = _by_name(docs, "Deployment", "tidal-egress-gateway")
    env = {
        item["name"]: item.get("value")
        for item in gateway["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    assert env["TIDAL_EGRESS_STARTUP_CHECK"] == "true"
    assert env["TIDAL_EGRESS_PROXY_LISTEN"].endswith(":8443")