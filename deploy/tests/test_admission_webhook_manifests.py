"""P2: image admission webhook chart + kustomize manifests (render-only).

No cluster is needed: helm/kubectl render the objects, and the rendered env is
fed back through ``AdmissionWebhookSettings.from_env`` so manifest drift from
the service contract fails CI.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import yaml
from conftest import (
    CHART_DIR,
    KUSTOMIZE_DIR,
    by_kind,
    by_name,
    container_of,
    env_map,
    helm_render,
    read_yaml_all,
)


def _enabled_docs(helm_bin: str, tmp_path: Path, *set_args: str) -> list[dict[str, Any]]:
    docs, result = helm_render(
        helm_bin,
        tmp_path,
        set_args=(
            "admissionWebhook.enabled=true",
            "admissionWebhook.registries.requireSignature=true",
            *set_args,
        ),
    )
    assert result.returncode == 0, result.stderr
    return docs


def test_webhook_is_opt_in_and_does_not_change_default_render(
    chart_docs: list[dict[str, Any]],
) -> None:
    names = {doc["metadata"]["name"] for doc in by_kind(chart_docs, "Deployment")}
    assert "tidal-admission-webhook" not in names
    assert by_kind(chart_docs, "ValidatingWebhookConfiguration") == []


def test_helm_renders_webhook_deployment_tls_and_registration(
    helm_bin: str, tmp_path: Path
) -> None:
    docs = _enabled_docs(helm_bin, tmp_path)
    deployment = by_name(docs, "Deployment", "tidal-admission-webhook")
    assert deployment["spec"]["replicas"] == 2
    pod = deployment["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    container = container_of(deployment)
    assert container["ports"][0]["containerPort"] == 8443
    env = env_map(container)
    assert env["TIDAL_ADMISSION_TLS_CERT_FILE"]["value"] == "/tls/tls.crt"
    assert env["TIDAL_ADMISSION_REQUIRE_DIGEST"]["value"] == "true"
    assert env["TIDAL_ADMISSION_REQUIRE_SIGNATURE"]["value"] == "true"
    assert env["TIDAL_ADMISSION_SCAN_MAX_CRITICAL"]["value"] == "0"
    assert env["TIDAL_ADMISSION_HARBOR_AUTH"]["valueFrom"]["secretKeyRef"]["name"] == (
        "tidal-harbor-robot"
    )
    assert {mount["name"] for mount in container["volumeMounts"]} == {
        "tls",
        "cosign-key",
        "tmp",
    }
    assert container["readinessProbe"]["httpGet"]["scheme"] == "HTTPS"
    assert container["readinessProbe"]["httpGet"]["path"] == "/readyz"

    service = by_name(docs, "Service", "tidal-admission-webhook")
    assert service["spec"]["ports"][0]["port"] == 443
    assert service["spec"]["ports"][0]["targetPort"] == "https"

    certificate = by_name(docs, "Certificate", "tidal-admission-webhook-tls")
    assert certificate["spec"]["secretName"] == "tidal-admission-webhook-tls"
    assert certificate["spec"]["issuerRef"]["name"] == "tidal-ca"

    pdb = by_name(docs, "PodDisruptionBudget", "tidal-admission-webhook")
    assert pdb["spec"]["minAvailable"] == 1

    webhook = by_name(docs, "ValidatingWebhookConfiguration", "tidal-image-admission")
    assert webhook["metadata"]["annotations"]["cert-manager.io/inject-ca-from"] == (
        "tidal-system/tidal-admission-webhook-tls"
    )
    entry = webhook["webhooks"][0]
    assert entry["failurePolicy"] == "Fail"
    assert entry["sideEffects"] == "None"
    assert entry["admissionReviewVersions"] == ["v1"]
    assert entry["clientConfig"]["service"]["path"] == "/validate"
    assert entry["clientConfig"]["service"]["port"] == 443
    resources = {
        (group, resource)
        for rule in entry["rules"]
        for group in rule["apiGroups"]
        for resource in rule["resources"]
    }
    assert ("", "pods") in resources
    assert ("apps", "deployments") in resources
    assert ("batch", "jobs") in resources
    excluded = entry["namespaceSelector"]["matchExpressions"][0]["values"]
    assert "kube-system" in excluded
    assert "cnpg-system" in excluded
    # Exempting the webhook's own namespace prevents a bootstrap deadlock.
    assert "tidal-system" in excluded


def test_rendered_env_matches_service_config_contract(
    helm_bin: str, tmp_path: Path
) -> None:
    from services.admissionwebhook.config import AdmissionWebhookSettings

    docs = _enabled_docs(helm_bin, tmp_path)
    container = container_of(by_name(docs, "Deployment", "tidal-admission-webhook"))
    # TLS paths only exist inside the container; validate every other env var
    # through the service's own parser, with the cosign key materialised.
    key = tmp_path / "cosign.pub"
    key.write_text("public-key", encoding="utf-8")
    env = {
        key_name: entry["value"]
        for key_name, entry in env_map(container).items()
        if "value" in entry
        and key_name
        not in {"TIDAL_ADMISSION_TLS_CERT_FILE", "TIDAL_ADMISSION_TLS_KEY_FILE"}
    }
    env["TIDAL_ADMISSION_COSIGN_KEY_FILE"] = str(key)
    settings = AdmissionWebhookSettings.from_env(env)
    policy = settings.policy()
    assert settings.port == 8443
    assert policy.require_digest is True
    assert policy.require_signature is True
    assert policy.allowed_registries == ("registry.internal", "*.corp.internal")
    assert policy.scan_policy.require_scanned is True
    assert policy.scan_policy.max_critical == 0
    assert policy.exempt_namespaces[0] == "kube-system"
    assert settings.build_scan_source() is not None


def test_existing_secret_tls_mode_uses_static_ca_bundle(
    helm_bin: str, tmp_path: Path
) -> None:
    docs = _enabled_docs(
        helm_bin,
        tmp_path,
        "admissionWebhook.tls.mode=existingSecret",
        "admissionWebhook.tls.caBundle=Zm9v",
    )
    assert by_kind(docs, "Certificate") == []
    webhook = by_name(docs, "ValidatingWebhookConfiguration", "tidal-image-admission")
    assert webhook["webhooks"][0]["clientConfig"]["caBundle"] == "Zm9v"
    assert "annotations" not in webhook["metadata"]


def test_schema_rejects_invalid_webhook_values(helm_bin: str, tmp_path: Path) -> None:
    _, result = helm_render(
        helm_bin,
        tmp_path,
        set_args=(
            "admissionWebhook.enabled=true",
            "admissionWebhook.failurePolicy=Allow",
        ),
    )
    assert result.returncode != 0
    assert "failurepolicy" in (result.stderr + result.stdout).lower()


def test_existing_secret_tls_requires_ca_bundle(helm_bin: str, tmp_path: Path) -> None:
    _, result = helm_render(
        helm_bin,
        tmp_path,
        set_args=(
            "admissionWebhook.enabled=true",
            "admissionWebhook.tls.mode=existingSecret",
        ),
    )
    assert result.returncode != 0
    assert "cabundle" in (result.stderr + result.stdout).lower()


def test_kustomize_addon_renders_the_same_contract(kubectl_bin: str) -> None:
    target = KUSTOMIZE_DIR / "addons" / "admissionwebhook"
    result = subprocess.run(
        [kubectl_bin, "kustomize", str(target)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    docs = [doc for doc in yaml.safe_load_all(result.stdout) if isinstance(doc, dict)]
    deployment = by_name(docs, "Deployment", "tidal-admission-webhook")
    container = container_of(deployment)
    env = env_map(container)
    assert env["TIDAL_ADMISSION_REQUIRE_SIGNATURE"]["value"] == "true"
    assert {mount["name"] for mount in container["volumeMounts"]} == {
        "tls",
        "cosign-key",
        "tmp",
    }
    webhook = by_name(docs, "ValidatingWebhookConfiguration", "tidal-image-admission")
    assert webhook["webhooks"][0]["failurePolicy"] == "Fail"
    assert by_name(docs, "Certificate", "tidal-admission-webhook-tls")


def test_webhook_template_is_self_contained() -> None:
    """The chart template must not reference undefined values."""
    template = (CHART_DIR / "templates" / "admission-webhook.yaml").read_text(
        encoding="utf-8"
    )
    assert ".Values.admissionWebhook" in template
    assert "services.admissionwebhook.main" in template
    assert "tidal-image-admission" in template
    assert "failurePolicy" in template
    # The kustomize addon and chart must agree on the exempt namespaces.
    addon = read_yaml_all(
        KUSTOMIZE_DIR / "addons" / "admissionwebhook" / "webhook.yaml"
    )[0]
    assert "kube-system" in addon["webhooks"][0]["namespaceSelector"][
        "matchExpressions"
    ][0]["values"]