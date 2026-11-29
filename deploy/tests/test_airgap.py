"""E2-T6/T7/T8/T9 deploy evidence: airgap A/B/C, local telemetry, supply chain."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import CHART_DIR, by_kind, by_name, helm_render, read_yaml

TEMPLATES = CHART_DIR / "templates"
PROFILES = {
    "airgap_a": CHART_DIR / "values-airgap-a.yaml",
    "airgap_b": CHART_DIR / "values-airgap-b.yaml",
    "airgap_c": CHART_DIR / "values-airgap-c.yaml",
}


def render_profile(helm_bin, tmp_path, mode: str):
    values = read_yaml(PROFILES[mode])
    docs, result = helm_render(helm_bin, tmp_path, values=values)
    assert result.returncode == 0, result.stderr
    return docs


@pytest.mark.parametrize("mode", sorted(PROFILES))
def test_airgap_values_files_exist_and_are_consistent(mode: str) -> None:
    values = read_yaml(PROFILES[mode])
    assert values["sovereignty"]["profile"] == mode
    assert values["sovereignty"]["externalFallback"] is False
    assert ".corp.internal" in values["sovereignty"]["endpointSuffixes"]
    assert values["sovereignty"]["telemetryLocalOnly"] is True
    assert values["observability"]["localStack"]["enabled"] is True
    if mode == "airgap_a":
        assert values["egressGateway"]["enabled"] is False
        assert values["sovereignty"]["allowedZones"] == ["Z3"]
    else:
        assert values["egressGateway"]["enabled"] is True


def test_required_templates_exist() -> None:
    for name in (
        "networkpolicy-cilium.yaml",
        "egress-gateway.yaml",
        "dns-rpz.yaml",
        "otel-collector.yaml",
        "loki.yaml",
        "tempo.yaml",
        "minio-worm.yaml",
    ):
        assert (TEMPLATES / name).is_file(), name


@pytest.mark.parametrize("mode", sorted(PROFILES))
def test_airgap_render_has_metadata_deny_and_no_world_egress(
    helm_bin, tmp_path: Path, mode: str
) -> None:
    docs = render_profile(helm_bin, tmp_path, mode)
    cilium = by_name(docs, "CiliumClusterwideNetworkPolicy", "tidal-agent-egress")
    assert cilium["spec"]["egress"], "empty Cilium rule set does not deny"
    assert cilium["spec"]["egressDeny"]
    denied = {
        item.get("cidr")
        for rule in cilium["spec"]["egressDeny"]
        for item in rule.get("toCIDR", []) + rule.get("toCIDRSet", [])
    }
    assert "169.254.0.0/16" in denied
    for policy in by_kind(docs, "CiliumClusterwideNetworkPolicy"):
        for rule in policy["spec"].get("egress", []):
            for item in rule.get("toCIDR", []) + rule.get("toCIDRSet", []):
                assert item.get("cidr") != "0.0.0.0/0"


def test_airgap_a_has_no_egress_gateway_or_internet_proxy(helm_bin, tmp_path: Path) -> None:
    docs = render_profile(helm_bin, tmp_path, "airgap_a")
    assert not by_kind(docs, "Deployment") or all(
        doc["metadata"]["name"] != "tidal-egress-gateway"
        for doc in by_kind(docs, "Deployment")
    )
    rendered = json.dumps(docs)
    assert "internet-proxy" not in rendered
    assert "0.0.0.0/0" not in rendered


def test_airgap_b_enables_gateway_and_local_observability(
    helm_bin, tmp_path: Path
) -> None:
    docs = render_profile(helm_bin, tmp_path, "airgap_b")
    gateway = by_name(docs, "Deployment", "tidal-egress-gateway")
    env = {
        item["name"]: item.get("value")
        for item in gateway["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    assert env["TIDAL_SOVEREIGNTY_PROFILE"] == "airgap_b"
    assert env["TIDAL_EGRESS_DENY_DOH_DOT"] == "true"
    assert by_kind(docs, "DaemonSet"), "OTel collector DaemonSet missing"
    config = by_name(docs, "ConfigMap", "tidal-otel-local")
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" in config["data"]
    assert config["data"]["OTEL_EXPORTER_OTLP_ENDPOINT"].startswith("http://")
    assert config["data"]["OTEL_TRACES_EXPORTER"] == "otlp"


def test_airgap_c_proxy_is_read_only(helm_bin, tmp_path: Path) -> None:
    docs = render_profile(helm_bin, tmp_path, "airgap_c")
    gateway = by_name(docs, "Deployment", "tidal-egress-gateway")
    env = {
        item["name"]: item.get("value")
        for item in gateway["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    assert env["TIDAL_EGRESS_INTERNET_PROXY_ENABLED"] == "true"
    assert env["TIDAL_EGRESS_ALLOWED_METHODS"] == "GET,HEAD"
    config = by_name(docs, "ConfigMap", "tidal-config")
    assert config["data"]["TIDAL_SOVEREIGNTY_PROFILE"] == "airgap_c"
    suffixes = config["data"]["TIDAL_MODEL_ENDPOINT_SUFFIXES"].split(",")
    assert ".corp.internal" in suffixes
    assert ".svc.cluster.local" in suffixes


def test_no_saas_telemetry_exporter_is_rendered(helm_bin, tmp_path: Path) -> None:
    docs = render_profile(helm_bin, tmp_path, "airgap_b")
    # The DNS RPZ blocklist intentionally names phone-home domains; exporter
    # configuration is what must never mention a SaaS endpoint.
    telemetry = [
        doc
        for doc in docs
        if doc.get("metadata", {}).get("name")
        not in {"tidal-dns-rpz", "tidal-coredns-rpz"}
    ]
    rendered = json.dumps(telemetry).lower()
    for forbidden in ("sentry.io", "datadoghq", "honeycomb.io", "newrelic.com", "lightstep"):
        assert forbidden not in rendered


def test_kyverno_rejects_unsigned_images() -> None:
    policy = (CHART_DIR.parent.parent / "kyverno" / "verify-images.yaml").read_text()
    assert "verifyImages" in policy
    assert "keyless" not in policy
    assert "publicKeys" in policy
    assert "mutateDigest: true" in policy
    assert "verifyDigest: true" in policy


def test_airgap_import_pipeline_negative_paths() -> None:
    from airgap.import_bundle import (
        BundleRejected,
        Manifest,
        enforce_four_eyes,
        verify_manifest_hashes,
    )

    digest = "sha256:" + "a" * 64
    document = {
        "version": 1,
        "artifacts": [{"name": "model.tar", "sha256": "a" * 64, "digest": digest}],
        "cosign_signature": "sig",
        "sbom_digest": "b" * 64,
    }
    manifest = Manifest.from_dict(document)
    verify_manifest_hashes(manifest, {"model.tar": "a" * 64})
    with pytest.raises(BundleRejected, match="hash mismatch"):
        verify_manifest_hashes(manifest, {"model.tar": "b" * 64})

    with pytest.raises(BundleRejected, match="two-person"):
        enforce_four_eyes(("security", "security"))
    enforce_four_eyes(("security", "platform"))

    unpinned = Manifest.from_dict(
        {
            **document,
            "artifacts": [{"name": "model.tar", "sha256": "a" * 64, "digest": "latest"}],
        }
    )
    with pytest.raises(BundleRejected, match="digest"):
        unpinned.require_pinned_digest()
    unsigned = Manifest.from_dict({**document, "cosign_signature": ""})
    with pytest.raises(BundleRejected, match="signature"):
        unsigned.require_signed()


def test_zero_egress_script_flags_external_connections() -> None:
    from sovereignty.check_zero_egress import evaluate_connections

    report = evaluate_connections(
        [
            {"dst": "10.20.41.10", "port": 8443},
            {"dst": "93.184.216.34", "port": 443},
        ]
    )
    assert report.passed is False
    assert report.violations == ("93.184.216.34:443",)


def test_worm_template_uses_compliance_object_lock() -> None:
    text = (TEMPLATES / "minio-worm.yaml").read_text()
    assert "objectLock" in text or "ObjectLock" in text
    assert "COMPLIANCE" in text
    assert "1095" in text or "3y" in text


def test_domain_supply_chain_controls(helm_bin, tmp_path: Path) -> None:
    from sovereignty.supply_chain import (
        SupplyChainViolation,
        require_supply_chain,
        validate_supply_chain,
    )

    docs = render_profile(helm_bin, tmp_path, "airgap_b")
    config = by_name(docs, "ConfigMap", "tidal-config")["data"]
    assert validate_supply_chain(config) == ()
    require_supply_chain(config)

    broken = {
        **config,
        "TIDAL_PYPI_INDEX_URL": "https://pypi.org/simple",
        "TIDAL_NPM_REGISTRY": "https://registry.npmjs.org",
    }
    violations = validate_supply_chain(broken)
    assert any("TIDAL_PYPI_INDEX_URL" in item for item in violations)
    assert any("TIDAL_NPM_REGISTRY" in item for item in violations)

    unsafe = {
        **config,
        "TIDAL_COSIGN_MODE": "keyless",
        "TIDAL_PYPI_REQUIRE_HASHES": "false",
        "TIDAL_NPM_IGNORE_SCRIPTS": "false",
        "TIDAL_BUILDKIT_DOCKER_SOCKET": "true",
    }
    with pytest.raises(SupplyChainViolation):
        require_supply_chain(unsafe)
    assert len(validate_supply_chain(unsafe)) >= 4