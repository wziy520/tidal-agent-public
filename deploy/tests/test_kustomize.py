"""T-DEP-06: kustomize base + dev/staging/prod overlays."""

from __future__ import annotations

from typing import Any

from conftest import KUSTOMIZE_DIR, by_kind, by_name, container_of, env_value

SERVICE_NAMES = {
    "tidal-apiserver",
    "tidal-scheduler",
    "tidal-runner",
    "tidal-watchdog",
    "tidal-model-gateway",
    "tidal-mcp-gateway",
    "tidal-console",
}


def _deployments(docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {doc["metadata"]["name"]: doc for doc in by_kind(docs, "Deployment")}


def _kinds(docs: list[dict[str, Any]]) -> set[str]:
    return {doc["kind"] for doc in docs}


def test_base_renders_full_platform(kustomize_docs) -> None:
    docs = kustomize_docs["base"]
    assert set(_deployments(docs)) == SERVICE_NAMES
    service_ports = {
        doc["metadata"]["name"]: doc["spec"]["ports"][0]["port"]
        for doc in by_kind(docs, "Service")
    }
    assert service_ports["tidal-apiserver"] == 8000
    assert service_ports["tidal-scheduler"] == 8001
    assert service_ports["tidal-runner"] == 8002
    assert service_ports["tidal-watchdog"] == 8003
    assert service_ports["tidal-model-gateway"] == 8004
    assert service_ports["tidal-mcp-gateway"] == 8005
    assert service_ports["tidal-console"] == 80
    assert "ClusterQueue" in _kinds(docs)
    assert "PriorityClass" in _kinds(docs)


def test_runner_harbor_registry_and_pull_secrets_are_wired(kustomize_docs) -> None:
    """D5: kustomize runner reads its own TIDAL_RUNNER_* Harbor vars."""

    deployments = _deployments(kustomize_docs["base"])
    runner = deployments["tidal-runner"]
    env = {
        item["name"]: item.get("value")
        for item in container_of(runner)["env"]
    }
    assert env["TIDAL_RUNNER_HARBOR_REGISTRY"] == "registry.internal/tidal"
    assert env["TIDAL_RUNNER_IMAGE_PULL_SECRETS"] == "tidal-registry"


def test_contract_constants_unchanged_in_all_overlays(kustomize_docs) -> None:
    for name in ("base", "overlays/dev", "overlays/staging", "overlays/prod"):
        docs = kustomize_docs[name]
        classes = {doc["metadata"]["name"]: doc for doc in by_kind(docs, "PriorityClass")}
        assert classes["training"]["value"] == 1_000_000, name
        assert classes["inference"]["value"] == 500_000, name
        assert classes["tidal-agent"]["value"] == 100, name
        cq = by_name(docs, "ClusterQueue", "tidal-cq")
        assert cq["spec"]["stopPolicy"] == "HoldAndDrain", name
        resources = cq["spec"]["resourceGroups"][0]["flavors"][0]["resources"]
        quotas = {item["name"]: item["nominalQuota"] for item in resources}
        assert quotas == {"cpu": "20000", "memory": "40Ti", "pods": "12000"}, name


def test_dev_overlay_single_replica_mock_auth(kustomize_docs) -> None:
    docs = kustomize_docs["overlays/dev"]
    deployments = _deployments(docs)
    assert set(deployments) == SERVICE_NAMES
    for name, deployment in deployments.items():
        assert deployment["spec"]["replicas"] == 1, name

    apiserver = container_of(deployments["tidal-apiserver"])
    assert env_value(apiserver, "TIDAL_DEV_AUTH") == "true"
    scheduler = container_of(deployments["tidal-scheduler"])
    assert env_value(scheduler, "TIDAL_KUEUE_ENABLED") == "false"
    watchdog = container_of(deployments["tidal-watchdog"])
    assert env_value(watchdog, "TIDAL_WATCHDOG_SHADOW_MODE") == "true"

    kinds = _kinds(docs)
    assert "PodDisruptionBudget" not in kinds
    assert "ServiceMonitor" not in kinds
    assert "NetworkPolicy" not in kinds
    assert "Ingress" not in kinds


def test_staging_overlay(kustomize_docs) -> None:
    docs = kustomize_docs["overlays/staging"]
    deployments = _deployments(docs)
    for name, deployment in deployments.items():
        assert deployment["spec"]["replicas"] == 2, name
    apiserver = container_of(deployments["tidal-apiserver"])
    issuer = env_value(apiserver, "TIDAL_OIDC_ISSUER")
    assert issuer and "staging" in issuer
    assert env_value(apiserver, "TIDAL_DEV_AUTH") == "false"
    watchdog = container_of(deployments["tidal-watchdog"])
    assert env_value(watchdog, "TIDAL_WATCHDOG_SHADOW_MODE") == "true"
    assert "ServiceMonitor" in _kinds(docs)
    assert "NetworkPolicy" in _kinds(docs)


def test_prod_overlay_ha_oidc_tls(kustomize_docs) -> None:
    docs = kustomize_docs["overlays/prod"]
    deployments = _deployments(docs)
    for name, deployment in deployments.items():
        assert deployment["spec"]["replicas"] == 2, name
    apiserver = container_of(deployments["tidal-apiserver"])
    issuer = env_value(apiserver, "TIDAL_OIDC_ISSUER")
    assert issuer and "prod" in issuer
    assert env_value(apiserver, "TIDAL_DEV_AUTH") == "false"
    scheduler = container_of(deployments["tidal-scheduler"])
    assert env_value(scheduler, "TIDAL_KUEUE_ENABLED") == "true"
    watchdog = container_of(deployments["tidal-watchdog"])
    assert env_value(watchdog, "TIDAL_WATCHDOG_SHADOW_MODE") == "false"

    ingress = by_name(docs, "Ingress", "tidal-ingress")
    assert ingress["spec"]["tls"][0]["secretName"] == "tidal-tls"
    kinds = _kinds(docs)
    assert "NetworkPolicy" in kinds
    assert "ServiceMonitor" in kinds
    assert "PodDisruptionBudget" in kinds


def test_overlays_patch_not_copy() -> None:
    for overlay in ("dev", "staging", "prod"):
        root = KUSTOMIZE_DIR / "overlays" / overlay
        kustomization = (root / "kustomization.yaml").read_text(encoding="utf-8")
        assert "patches:" in kustomization
        for patch_file in (root / "patches").glob("*.yaml"):
            text = patch_file.read_text(encoding="utf-8")
            assert "image:" not in text, f"{overlay}/{patch_file.name} overrides images"
            assert len(text.splitlines()) < 60, f"{overlay}/{patch_file.name} is a full copy"
        # No full deployment manifests duplicated in the overlay.
        assert not (root / "deployments.yaml").exists()


def test_kustomize_tree_shape() -> None:
    base = KUSTOMIZE_DIR / "base" / "kustomization.yaml"
    assert base.is_file()
    for env in ("dev", "staging", "prod"):
        assert (KUSTOMIZE_DIR / "overlays" / env / "kustomization.yaml").is_file()