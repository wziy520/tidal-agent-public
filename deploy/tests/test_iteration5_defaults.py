"""Iteration 5 X1: security/sovereignty capabilities are ON by default.

Covers review gaps 2/3 (D4/D6):
* KMS is external (Vault), dev keys are refused, rotation is scheduled;
* the audit WORM is PG + MinIO COMPLIANCE Object Lock (double layer);
* RPZ and the egress gateway render in the default chart/profile;
* the model gateway startup self-check is enabled and external endpoints are
  rejected at render time (fail-closed).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from conftest import CHART_DIR, by_kind, by_name, container_of, env_map, helm_render


def _config(chart_docs: list[dict[str, Any]]) -> dict[str, str]:
    return by_name(chart_docs, "ConfigMap", "tidal-config")["data"]


def test_kms_is_external_and_dev_keys_are_refused(
    chart_docs: list[dict[str, Any]],
) -> None:
    config = _config(chart_docs)
    assert config["TIDAL_KMS_PROVIDER"] == "vault"
    assert config["TIDAL_KMS_REQUIRE_EXTERNAL"] == "true"
    assert config["TIDAL_KMS_ALLOW_DEV_KEY"] == "false"
    assert config["TIDAL_KMS_VAULT_ADDR"].startswith("https://")
    assert config["TIDAL_KMS_VAULT_KEY_NAME"] == "tidal-audit-merkle"
    apiserver = container_of(by_name(chart_docs, "Deployment", "tidal-apiserver"))
    token = env_map(apiserver)["TIDAL_KMS_VAULT_TOKEN"]
    assert token["valueFrom"]["secretKeyRef"]["name"] == "tidal-platform"
    assert token["valueFrom"]["secretKeyRef"]["key"] == "vault-token"


def test_kms_rotation_job_is_scheduled(chart_docs: list[dict[str, Any]]) -> None:
    job = by_name(chart_docs, "CronJob", "tidal-kms-rotate")
    assert job["spec"]["schedule"] == "0 3 1 * *"
    assert job["spec"]["concurrencyPolicy"] == "Forbid"
    container = job["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]
    env = env_map(container)
    assert env["VAULT_ADDR"]["value"].startswith("https://")
    assert env["VAULT_TOKEN"]["valueFrom"]["secretKeyRef"]["key"] == "vault-token"
    assert "transit/keys/tidal-audit-merkle/rotate" in " ".join(container["args"])


def test_require_external_refuses_dev_key_at_startup() -> None:
    from tidal.adapters.kms import KmsConfigError, build_anchor_signer

    with pytest.raises(KmsConfigError):
        build_anchor_signer(
            environ={
                "TIDAL_KMS_PROVIDER": "local",
                "TIDAL_KMS_REQUIRE_EXTERNAL": "true",
                "TIDAL_KMS_ALLOW_DEV_KEY": "false",
            },
            dev_secret="dev-secret-that-must-not-be-used",
        )
    with pytest.raises(KmsConfigError):
        build_anchor_signer(
            environ={
                "TIDAL_KMS_PROVIDER": "vault",
                "TIDAL_KMS_REQUIRE_EXTERNAL": "true",
                "TIDAL_KMS_VAULT_ADDR": "https://vault.internal:8200",
            }
        )


def test_object_lock_is_pg_plus_minio_compliance_by_default(
    chart_docs: list[dict[str, Any]],
) -> None:
    config = _config(chart_docs)
    assert config["TIDAL_AUDIT_WORM_BUCKET"] == "tidal-audit-worm"
    assert config["TIDAL_AUDIT_WORM_S3_ENDPOINT"] == (
        "http://tidal-minio.tidal-system.svc:9000"
    )
    assert config["TIDAL_AUDIT_WORM_LOCK_MODE"] == "COMPLIANCE"
    assert int(config["TIDAL_AUDIT_WORM_RETENTION_DAYS"]) >= 365

    apiserver = container_of(by_name(chart_docs, "Deployment", "tidal-apiserver"))
    env = env_map(apiserver)
    assert env["TIDAL_AUDIT_WORM_ACCESS_KEY"]["valueFrom"]["secretKeyRef"]["key"] == (
        "minio-root-user"
    )
    assert env["TIDAL_AUDIT_WORM_SECRET_KEY"]["valueFrom"]["secretKeyRef"]["key"] == (
        "minio-root-password"
    )

    # The MinIO COMPLIANCE bucket initialiser is part of the default install.
    job = by_name(chart_docs, "Job", "tidal-worm-init")
    container = job["spec"]["template"]["spec"]["containers"][0]
    assert container["env"][0]["name"] == "MINIO_ENDPOINT"
    assert "COMPLIANCE" in by_name(
        chart_docs, "ConfigMap", "tidal-worm-config"
    )["data"]["bucket-policy.json"]


def test_rpz_resolver_is_deployed_by_default(
    chart_docs: list[dict[str, Any]],
) -> None:
    deployment = by_name(chart_docs, "Deployment", "tidal-dns-rpz")
    container = container_of(deployment)
    assert container["args"] == ["-conf", "/etc/coredns/Corefile"]
    assert by_name(chart_docs, "ConfigMap", "tidal-coredns-rpz")["data"]["blocked.hosts"]
    policy = by_name(chart_docs, "NetworkPolicy", "tidal-agent-dns-only")
    ports = {
        port["port"]
        for rule in policy["spec"]["egress"]
        for port in rule.get("ports", [])
    }
    assert ports == {53}
    assert all(
        "853" not in str(port.get("port")) for rule in policy["spec"]["egress"]
        for port in rule.get("ports", [])
    )


@pytest.mark.parametrize("profile", ["values-airgap-a.yaml", "values-airgap-b.yaml", "values-airgap-c.yaml"])
def test_airgap_profiles_render_rpz(
    profile: str, helm_bin: str, tmp_path: Path
) -> None:
    values = __import__("yaml").safe_load((CHART_DIR / profile).read_text())
    docs, result = helm_render(helm_bin, tmp_path, values=values)
    assert result.returncode == 0, result.stderr
    by_name(docs, "Deployment", "tidal-dns-rpz")


def test_egress_gateway_is_default_and_allowlisted(
    chart_docs: list[dict[str, Any]],
) -> None:
    gateway = by_name(chart_docs, "Deployment", "tidal-egress-gateway")
    container = container_of(gateway)
    env = env_map(container)
    assert env["TIDAL_EGRESS_STARTUP_CHECK"]["value"] == "true"
    assert env["TIDAL_EGRESS_PROXY_ENABLED"]["value"] == "true"
    assert env["TIDAL_EGRESS_FQDN_ALLOWLIST"]["value"] == ".corp.internal"
    assert env["TIDAL_EGRESS_DENY_DOH_DOT"]["value"] == "true"
    assert env["TIDAL_EGRESS_AUDIT_REQUIRED"]["value"] == "true"

    services = {doc["metadata"]["name"] for doc in by_kind(chart_docs, "Service")}
    assert "tidal-egress-gateway" in services
    runner = container_of(by_name(chart_docs, "Deployment", "tidal-runner"))
    assert env_map(runner)["TIDAL_RUNNER_EGRESS_PROXY_URL"]["value"] == (
        "http://tidal-egress-gateway.tidal-system:8443"
    )
    platform_policy = by_name(
        chart_docs, "NetworkPolicy", "tidal-platform-egress"
    )
    ports = {
        int(port["port"])
        for rule in platform_policy["spec"]["egress"]
        for port in rule.get("ports", [])
    }
    assert 8443 in ports


def test_model_gateway_self_check_is_on(chart_docs: list[dict[str, Any]]) -> None:
    mgw = container_of(by_name(chart_docs, "Deployment", "tidal-model-gateway"))
    env = env_map(mgw)
    assert env["TIDAL_MGW_SOVEREIGNTY_STARTUP_CHECK"]["value"] == "true"
    for key in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "DO_NOT_TRACK"):
        assert env[key]["value"] == "1"
    assert env["ANONYMIZED_TELEMETRY"]["value"] == "false"


def test_external_model_endpoint_is_rejected_at_render_time(
    helm_bin: str, tmp_path: Path
) -> None:
    values = {
        "modelGateway": {
            "endpoints": [
                {
                    "name": "external",
                    "baseUrl": "https://api.openai.com/v1",
                    "models": ["gpt-4o"],
                    "weight": 100,
                    "timeoutSeconds": 60,
                }
            ]
        }
    }
    docs, result = helm_render(helm_bin, tmp_path, values=values)
    assert result.returncode != 0
    assert docs == []
    combined = (result.stderr + result.stdout).lower()
    assert "outside the sovereignty" in combined


def test_internal_endpoint_suffixes_include_the_cluster_domain(
    chart_docs: list[dict[str, Any]],
) -> None:
    suffixes = _config(chart_docs)["TIDAL_MODEL_ENDPOINT_SUFFIXES"].split(",")
    assert ".corp.internal" in suffixes
    assert ".svc.cluster.local" in suffixes


def test_rendered_kms_config_builds_vault_and_rejects_dev_keys(
    chart_docs: list[dict[str, Any]],
) -> None:
    """The chart's KMS env is consumable by the real signer factory."""

    from tidal.adapters.kms import KmsConfigError, build_anchor_signer

    config = _config(chart_docs)
    env = {
        key: value
        for key, value in config.items()
        if key.startswith("TIDAL_KMS_") or key == "TIDAL_MERKLE_SIGNING_KEY_REF"
    }
    env["TIDAL_KMS_VAULT_TOKEN"] = "chart-managed-vault-token"
    signer = build_anchor_signer(environ=env, dev_secret="dev-must-not-be-used")
    assert type(signer.kms).__name__ == "VaultTransitKMS"
    assert signer.key_ref == "vault://transit/tidal-audit-merkle"

    insecure = dict(env, TIDAL_KMS_PROVIDER="local")
    with pytest.raises(KmsConfigError):
        build_anchor_signer(environ=insecure, dev_secret="dev-must-not-be-used")


def test_harbor_registry_and_pull_secrets_reach_the_runner(
    chart_docs: list[dict[str, Any]],
) -> None:
    """D5: Harbor is real for tenant Jobs, not just a configmap entry."""

    runner = by_name(chart_docs, "Deployment", "tidal-runner")
    env = env_map(container_of(runner))
    assert env["TIDAL_RUNNER_HARBOR_REGISTRY"]["value"] == "registry.internal/tidal"
    assert env["TIDAL_RUNNER_IMAGE_PULL_SECRETS"]["value"] == "tidal-registry"
    pod = runner["spec"]["template"]["spec"]
    assert pod["imagePullSecrets"] == [{"name": "tidal-registry"}]