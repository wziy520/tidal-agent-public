"""T-DEP-01..05: Helm chart rendering, contracts and security semantics."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from conftest import (
    CHART_DIR,
    by_kind,
    by_name,
    container_of,
    env_map,
    env_value,
    helm_render,
)

SERVICES = {
    "tidal-apiserver": 8000,
    "tidal-scheduler": 8001,
    "tidal-runner": 8002,
    "tidal-watchdog": 8003,
    "tidal-model-gateway": 8004,
    "tidal-mcp-gateway": 8005,
    "tidal-console": 80,
    "tidal-distributor": 8006,
}
# D6 (iteration 5): the egress gateway and RPZ resolver are part of the
# default topology; the other deployments remain the six services + console.
DEPLOYMENT_NAMES = set(SERVICES) | {"tidal-egress-gateway", "tidal-dns-rpz"}
SPECIAL_DEPLOYMENTS = {"tidal-dns-rpz"}
# Third-party offline/telemetry switches that cannot be renamed to TIDAL_*.
NON_TIDAL_ENV = {"HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "DO_NOT_TRACK", "ANONYMIZED_TELEMETRY"}
CHART_LABELLED_KINDS = {
    "Deployment",
    "Service",
    "ConfigMap",
    "Ingress",
    "PodDisruptionBudget",
    "NetworkPolicy",
    "ServiceMonitor",
    "PriorityClass",
    "RuntimeClass",
    "ClusterQueue",
    "LocalQueue",
    "ServiceAccount",
    "Role",
    "RoleBinding",
    "ClusterRole",
    "ClusterRoleBinding",
    "ResourceFlavor",
}


def test_chart_metadata() -> None:
    chart = (CHART_DIR / "Chart.yaml").read_text(encoding="utf-8")
    assert re.search(r"^apiVersion:\s*v2$", chart, re.MULTILINE)
    assert re.search(r"^name:\s*tidal-agent$", chart, re.MULTILINE)
    assert re.search(r"^version:\s*\d+\.\d+\.\d+$", chart, re.MULTILINE)
    assert (CHART_DIR / "values.yaml").is_file()
    assert (CHART_DIR / "values.schema.json").is_file()


def test_helm_lint(helm_bin: str) -> None:
    result = subprocess.run(
        [helm_bin, "lint", str(CHART_DIR), "--namespace", "tidal-system"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_deployments_and_services(chart_docs: list[dict[str, Any]]) -> None:
    deployments = by_kind(chart_docs, "Deployment")
    assert {doc["metadata"]["name"] for doc in deployments} == DEPLOYMENT_NAMES

    services = by_kind(chart_docs, "Service")
    names = {doc["metadata"]["name"] for doc in services}
    assert names >= DEPLOYMENT_NAMES
    # Default HA adds the Redis/MinIO headless services (ADR-015).
    assert {"tidal-redis", "tidal-minio"} <= names
    for service in services:
        name = service["metadata"]["name"]
        if name not in SERVICES:
            continue
        ports = service["spec"]["ports"]
        assert ports, f"{name} has no ports"
        assert any(port["port"] == SERVICES[name] for port in ports)
        selector = service["spec"]["selector"]
        assert selector.get("app.kubernetes.io/name") == name


def test_common_labels(chart_docs: list[dict[str, Any]]) -> None:
    for doc in chart_docs:
        if doc.get("kind") not in CHART_LABELLED_KINDS:
            continue
        labels = doc.get("metadata", {}).get("labels", {})
        assert labels.get("app.kubernetes.io/part-of") == "tidal-agent", doc["kind"]
        assert labels.get("app.kubernetes.io/name"), doc["kind"]
        assert labels.get("app.kubernetes.io/instance") == "tidal-agent"
        assert labels.get("app.kubernetes.io/version") == "0.1.0"


def test_deployment_runtime_contract(chart_docs: list[dict[str, Any]]) -> None:
    for deployment in by_kind(chart_docs, "Deployment"):
        name = deployment["metadata"]["name"]
        # The distributor keeps pod-local plan state; delivery receipts are
        # persisted on the task row, so one replica is the safe default.
        expected_replicas = 1 if name == "tidal-distributor" else 2
        assert deployment["spec"]["replicas"] == expected_replicas, name
        container = container_of(deployment)
        if name in SPECIAL_DEPLOYMENTS:
            # The RPZ resolver is a third-party CoreDNS image with its own
            # probe paths and NET_BIND_SERVICE exception.
            assert "coredns" in container["image"], name
            assert "latest" not in container["image"], name
            continue
        assert re.search(r":0\.1\.0$", container["image"]), name
        assert "latest" not in container["image"], name
        resources = container["resources"]
        assert resources["requests"]["cpu"] and resources["requests"]["memory"]
        assert resources["limits"]["cpu"] and resources["limits"]["memory"]
        if name == "tidal-console":
            assert container["livenessProbe"]["httpGet"]["path"] == "/"
            assert container["readinessProbe"]["httpGet"]["path"] == "/"
        else:
            assert container["livenessProbe"]["httpGet"]["path"] == "/healthz"
            assert container["readinessProbe"]["httpGet"]["path"] == "/readyz"
        security = container["securityContext"]
        assert security["runAsNonRoot"] is True
        assert security["allowPrivilegeEscalation"] is False
        assert security["readOnlyRootFilesystem"] is True
        assert security["capabilities"]["drop"] == ["ALL"]
        pod_spec = deployment["spec"]["template"]["spec"]
        assert pod_spec["securityContext"]["runAsNonRoot"] is True
        assert pod_spec["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
        assert pod_spec["containers"][0]["volumeMounts"], f"{name} lacks /tmp mount"
        assert pod_spec["volumes"], f"{name} lacks emptyDir volumes"
        for entry in container.get("env", []):
            assert entry["name"].startswith("TIDAL_") or entry["name"] in NON_TIDAL_ENV, (
                entry["name"]
            )
        if name != "tidal-egress-gateway":
            assert any(
                source.get("configMapRef", {}).get("name") == "tidal-config"
                for source in container.get("envFrom", [])
            ), name


def test_hard_anti_affinity_for_stateless_services(
    chart_docs: list[dict[str, Any]],
) -> None:
    hard = {
        "tidal-apiserver",
        "tidal-scheduler",
        "tidal-runner",
        "tidal-model-gateway",
        "tidal-mcp-gateway",
    }
    for name in hard:
        spec = by_name(chart_docs, "Deployment", name)["spec"]["template"]["spec"]
        required = spec["affinity"]["podAntiAffinity"][
            "requiredDuringSchedulingIgnoredDuringExecution"
        ]
        assert required[0]["topologyKey"] == "kubernetes.io/hostname"


def test_configmap_defaults(chart_docs: list[dict[str, Any]]) -> None:
    config = by_name(chart_docs, "ConfigMap", "tidal-config")
    data = config["data"]
    assert all(key.startswith("TIDAL_") for key in data)
    expected = {
        "TIDAL_SCHEDULE_INTERVAL_S": "5",
        "TIDAL_BATCH_MAX": "500",
        "TIDAL_WATCHDOG_INTERVAL_S": "30",
        "TIDAL_THETA_START": "0.25",
        "TIDAL_THETA_STOP": "0.15",
        "TIDAL_TP8_THETA_START": "0.35",
        "TIDAL_STOP_STREAK": "2",
        "TIDAL_DRAIN_LEAD_MIN": "15",
        "TIDAL_DENSITY_CAP_PER_NODE": "96",
        "TIDAL_NODE_CPU": "256",
        "TIDAL_NODE_MEM_GB": "2048",
        "TIDAL_NODE_SSD_GB": "16384",
        "TIDAL_TZ": "Asia/Shanghai",
        "TIDAL_WEEKDAY_WINDOW": "18:00-08:00",
        "TIDAL_WATERMARK_TRIGGER": "true",
        "TIDAL_WATERMARK_LOW": "0.30",
        "TIDAL_WATERMARK_STREAK": "4",
        "TIDAL_WATERMARK_CLOSE_STREAK": "2",
        "TIDAL_OAUTH2_ISSUER": "https://idp.internal/oauth2",
        "TIDAL_OAUTH2_CLIENT_ID": "tidal-console",
        "TIDAL_HARBOR_REGISTRY": "registry.internal/tidal",
        "TIDAL_IMAGE_PULL_SECRETS": "tidal-registry",
        "TIDAL_OBJECT_STORE_TENANT_PREFIX": "tenants",
        "TIDAL_JOB_TTL_S": "3600",
        "TIDAL_MAX_ATTEMPTS": "3",
    }
    for key, value in expected.items():
        assert data[key] == value, key


def test_secret_is_reference_only(chart_docs: list[dict[str, Any]]) -> None:
    secrets = by_kind(chart_docs, "Secret")
    assert secrets == [], "chart must not render inline plaintext Secrets by default"
    apiserver = container_of(by_name(chart_docs, "Deployment", "tidal-apiserver"))
    env = env_map(apiserver)
    for key in ("TIDAL_PG_DSN", "TIDAL_REDIS_URL", "TIDAL_S3_ENDPOINT"):
        assert key in env
        assert env[key]["valueFrom"]["secretKeyRef"]["name"] == "tidal-platform"


def test_runner_command_override_and_enforce_default(
    chart_docs: list[dict[str, Any]],
) -> None:
    """Review Top6 #1/#6: cluster runner entrypoint + ABAC enforce by default."""

    runner = container_of(by_name(chart_docs, "Deployment", "tidal-runner"))
    assert runner["command"] == ["python", "-m", "services.runner.main"]
    config = by_name(chart_docs, "ConfigMap", "tidal-config")["data"]
    assert config["TIDAL_POLICY_MODE"] == "enforce"
    assert config["TIDAL_POLICY_FAIL_MODE"] == "closed"
    assert config["TIDAL_NAMESPACE_POOL_MIN"] == "20"
    assert config["TIDAL_NAMESPACE_POOL_MAX"] == "5000"


def test_agent_runtime_image_entrypoint_is_the_agent_module() -> None:
    """The digest-pinned runtime image must start ``tidal_runtime.main``."""

    from conftest import REPO_ROOT

    dockerfile = (REPO_ROOT / "agent-runtime" / "Dockerfile").read_text(
        encoding="utf-8"
    )
    entrypoint = next(
        line for line in dockerfile.splitlines() if line.startswith("ENTRYPOINT")
    )
    assert "tidal_runtime.main" in entrypoint
    runner_main = (REPO_ROOT / "platform/services/runner/main.py").read_text(
        encoding="utf-8"
    )
    assert 'if __name__ == "__main__"' in runner_main
    service_dockerfile = REPO_ROOT / "deploy/docker/Dockerfile"
    if service_dockerfile.is_file():
        assert "services.runner.main" in service_dockerfile.read_text(
            encoding="utf-8"
        )


def test_service_env_contract(chart_docs: list[dict[str, Any]]) -> None:
    scheduler = container_of(by_name(chart_docs, "Deployment", "tidal-scheduler"))
    assert env_value(scheduler, "TIDAL_KUEUE_ENABLED") == "true"
    assert env_value(scheduler, "TIDAL_RUNNER_URL") == "http://tidal-runner:8002"
    assert env_value(scheduler, "TIDAL_WEEKDAY_WINDOW") == "18:00-08:00"
    assert env_value(scheduler, "TIDAL_WATERMARK_TRIGGER") == "true"
    assert env_value(scheduler, "TIDAL_WATERMARK_STREAK") == "4"

    apiserver = container_of(by_name(chart_docs, "Deployment", "tidal-apiserver"))
    assert env_value(apiserver, "TIDAL_OAUTH2_CLIENT_ID") == "tidal-console"
    assert env_value(apiserver, "TIDAL_OAUTH2_INTROSPECTION_URL")
    assert env_value(apiserver, "TIDAL_HARBOR_REGISTRY")

    runner = container_of(by_name(chart_docs, "Deployment", "tidal-runner"))
    assert env_value(runner, "TIDAL_RUNNER_KUEUE_ENABLED") == "true"
    runner_image = env_value(runner, "TIDAL_RUNNER_IMAGE")
    assert runner_image and "@sha256:" in runner_image

    watchdog = container_of(by_name(chart_docs, "Deployment", "tidal-watchdog"))
    assert env_value(watchdog, "TIDAL_WATCHDOG_SHADOW_MODE") == "false"
    assert env_value(watchdog, "TIDAL_PROMETHEUS_URL")

    mgw = container_of(by_name(chart_docs, "Deployment", "tidal-model-gateway"))
    assert env_value(mgw, "TIDAL_MGW_CONFIG_FILE") == "/etc/tidal/endpoints.yaml"

    mcp = container_of(by_name(chart_docs, "Deployment", "tidal-mcp-gateway"))
    assert "TIDAL_MCP_DEV_AUTH_SECRET" in env_map(mcp)


def test_model_endpoint_placeholder(chart_docs: list[dict[str, Any]]) -> None:
    import yaml

    config = by_name(chart_docs, "ConfigMap", "tidal-model-endpoints")
    document = yaml.safe_load(config["data"]["endpoints.yaml"])
    endpoints = document["endpoints"]
    assert endpoints[0]["name"] == "deepseek-v4.1-flash-1017"
    assert endpoints[0]["models"] == ["deepseek-v4.1-flash-1017"]
    assert endpoints[0]["weight"] == 100
    assert endpoints[0]["timeout_s"] == 600
    assert endpoints[0]["api_key_env"] == "TIDAL_MODEL_API_KEY"
    assert any(endpoint["weight"] == 0 for endpoint in endpoints)


def test_priority_and_runtime_classes(chart_docs: list[dict[str, Any]]) -> None:
    classes = {
        doc["metadata"]["name"]: doc
        for doc in by_kind(chart_docs, "PriorityClass")
    }
    assert classes["training"]["value"] == 1_000_000
    assert classes["inference"]["value"] == 500_000
    assert classes["tidal-agent"]["value"] == 100
    assert (
        classes["training"]["value"]
        > classes["inference"]["value"]
        > classes["tidal-agent"]["value"]
    )
    assert classes["tidal-agent-spot"]["value"] == 50
    assert classes["inference"]["preemptionPolicy"] == "PreemptLowerPriority"
    assert classes["tidal-agent"]["preemptionPolicy"] == "PreemptLowerPriority"
    assert classes["tidal-agent-spot"]["preemptionPolicy"] == "Never"

    runtime = by_name(chart_docs, "RuntimeClass", "gvisor")
    assert runtime["handler"] == "runsc"


def test_kueue_contract(chart_docs: list[dict[str, Any]]) -> None:
    cluster_queue = by_name(chart_docs, "ClusterQueue", "tidal-cq")
    spec = cluster_queue["spec"]
    assert spec["cohort"] == "tidal"
    assert spec["stopPolicy"] == "HoldAndDrain"
    assert spec["preemption"]["withinClusterQueue"] == "LowerPriority"
    resources = spec["resourceGroups"][0]["flavors"][0]["resources"]
    by_resource = {item["name"]: item for item in resources}
    assert by_resource["cpu"]["nominalQuota"] == "20000"
    assert by_resource["cpu"]["borrowingLimit"] == "60000"
    assert by_resource["memory"]["nominalQuota"] == "40Ti"
    assert by_resource["pods"]["nominalQuota"] == "12000"

    local_queue = by_name(chart_docs, "LocalQueue", "tidal-lq")
    assert local_queue["metadata"]["namespace"] == "tidal-system"
    assert local_queue["spec"]["clusterQueue"] == "tidal-cq"


def test_network_policy_isolated(chart_docs: list[dict[str, Any]]) -> None:
    policies = by_kind(chart_docs, "NetworkPolicy")
    assert policies
    default_deny = by_name(chart_docs, "NetworkPolicy", "tidal-default-deny")
    assert default_deny["spec"]["podSelector"] == {}
    assert set(default_deny["spec"]["policyTypes"]) == {"Ingress", "Egress"}

    egress_ports: set[int] = set()
    for policy in policies:
        for rule in policy["spec"].get("egress", []):
            for peer in rule.get("to", []):
                cidr = peer.get("ipBlock", {}).get("cidr")
                assert cidr != "0.0.0.0/0", "platform egress must not allow the world"
            for port in rule.get("ports", []):
                if "port" in port:
                    egress_ports.add(int(port["port"]))
    assert {5432, 6379, 9000, 8002, 8004, 8005, 53}.issubset(egress_ports)


def test_service_monitors(chart_docs: list[dict[str, Any]]) -> None:
    monitors = by_kind(chart_docs, "ServiceMonitor")
    assert len(monitors) == 8
    names = {doc["metadata"]["name"] for doc in monitors}
    assert names == {f"{name}-monitor" for name in SERVICES}
    for monitor in monitors:
        assert monitor["spec"]["namespaceSelector"]["matchNames"] == ["tidal-system"]
        endpoint = monitor["spec"]["endpoints"][0]
        assert endpoint["path"] == "/metrics"
        assert endpoint["interval"] == "15s"
        assert monitor["metadata"]["labels"]["prometheus"] == "tidal"
        selector = monitor["spec"]["selector"]["matchLabels"]
        assert selector["app.kubernetes.io/name"] in DEPLOYMENT_NAMES


def test_pdb_ingress_and_migration(chart_docs: list[dict[str, Any]]) -> None:
    pdbs = by_kind(chart_docs, "PodDisruptionBudget")
    assert len(pdbs) == 6
    for pdb in pdbs:
        assert pdb["spec"]["minAvailable"] == 1

    ingress = by_name(chart_docs, "Ingress", "tidal-ingress")
    assert ingress["spec"]["ingressClassName"] == "nginx"
    rules = ingress["spec"]["rules"][0]
    assert rules["host"] == "tidal.example.internal"
    paths = {item["path"] for item in rules["http"]["paths"]}
    assert {"/api", "/"} <= paths
    assert ingress["spec"]["tls"][0]["secretName"] == "tidal-tls"

    migration = by_name(chart_docs, "Job", "tidal-migrate")
    assert migration["spec"]["backoffLimit"] == 0
    assert migration["metadata"]["annotations"]["helm.sh/hook"]


def test_rbac_least_privilege(chart_docs: list[dict[str, Any]]) -> None:
    runner = by_name(chart_docs, "ClusterRole", "tidal-runner")
    verbs: set[str] = set()
    resources: set[str] = set()
    for rule in runner["rules"]:
        verbs.update(rule["verbs"])
        resources.update(rule["resources"])
    assert {"get", "list", "watch", "create", "delete"} <= verbs
    assert {"jobs", "pods", "configmaps"} <= resources
    assert "clusterqueues" not in resources

    scheduler = by_name(chart_docs, "ClusterRole", "tidal-scheduler")
    for rule in scheduler["rules"]:
        if "clusterqueues" in rule["resources"]:
            assert set(rule["verbs"]) <= {"get", "list", "watch", "patch", "update"}
            break
    else:  # pragma: no cover - explicit failure path
        raise AssertionError("scheduler cannot patch ClusterQueue")

    assert by_kind(chart_docs, "ClusterRoleBinding")
    assert by_kind(chart_docs, "ServiceAccount")

    provisioner = by_name(chart_docs, "ClusterRole", "tidal-provisioner")
    resources = {
        resource
        for rule in provisioner["rules"]
        for resource in rule["resources"]
    }
    assert {"namespaces", "resourcequotas", "networkpolicies", "localqueues"} <= resources


def test_helm_test_pod_present(chart_docs: list[dict[str, Any]]) -> None:
    pods = by_kind(chart_docs, "Pod")
    assert any(
        "helm.sh/hook" in pod["metadata"].get("annotations", {})
        for pod in pods
    ), "helm test connection Pod missing"


def test_disabled_components_render_nothing(tmp_path: Path, helm_bin: str) -> None:
    docs, result = helm_render(
        helm_bin,
        tmp_path,
        set_args=(
            "global.environment=dev",
            "kueue.enabled=false",
            "ingress.enabled=false",
            "serviceMonitor.enabled=false",
            "networkPolicy.enabled=false",
            "podDisruptionBudget.enabled=false",
            "migration.enabled=false",
            "worm.enabled=false",
            "egressGateway.enabled=false",
            "dnsRpz.enabled=false",
            # dev profile: single-point data services (ADR-015).
            "postgresql.ha.enabled=false",
            "backup.enabled=false",
            "redis.ha.enabled=false",
            "redis.sentinel.enabled=false",
            "minio.erasure.enabled=false",
        ),
    )
    assert result.returncode == 0, result.stderr
    kinds = {doc["kind"] for doc in docs}
    assert "ClusterQueue" not in kinds
    assert "Ingress" not in kinds
    assert "ServiceMonitor" not in kinds
    assert "NetworkPolicy" not in kinds
    assert "PodDisruptionBudget" not in kinds
    assert "Job" not in kinds

def test_workflow_bundle_and_distributor_are_deployed(
    chart_docs: list[dict[str, Any]],
) -> None:
    """P0 (iteration 7): production has the workflow bundle and a distributor."""

    config = by_name(chart_docs, "ConfigMap", "tidal-config")["data"]
    assert config["TIDAL_WORKFLOW_DIR"] == "/app/workflows"
    assert config["TIDAL_RUNNER_WORKFLOW_ROOT"] == "/app/workflows"
    assert config["TIDAL_DISTRIBUTOR_URL"].startswith("http://tidal-distributor")

    distributor = container_of(
        by_name(chart_docs, "Deployment", "tidal-distributor")
    )
    assert distributor["command"] == [
        "python",
        "-m",
        "services.distributor.main",
    ]
    env = env_map(distributor)
    assert env["TIDAL_DISTRIBUTOR_SERVICE_TOKEN"]["valueFrom"][
        "secretKeyRef"
    ]["key"] == "distributor-service-token"
    assert env["TIDAL_DISTRIBUTOR_STATE_DIR"]["value"] == (
        "/var/lib/tidal/distributor"
    )
    mounts = {mount["name"]: mount for mount in distributor["volumeMounts"]}
    assert mounts["distributor-state"]["mountPath"] == "/var/lib/tidal/distributor"

    apiserver = container_of(
        by_name(chart_docs, "Deployment", "tidal-apiserver")
    )
    apiserver_env = env_map(apiserver)
    assert apiserver_env["TIDAL_DISTRIBUTOR_URL"]["value"].startswith(
        "http://tidal-distributor"
    )
    assert apiserver_env["TIDAL_DISTRIBUTOR_SERVICE_TOKEN"]["valueFrom"][
        "secretKeyRef"
    ]["key"] == "distributor-service-token"


def test_images_package_the_workflow_bundle() -> None:
    """P0 (iteration 7): both images carry the executable workflow bundle."""

    from conftest import REPO_ROOT

    control = (REPO_ROOT / "deploy/docker/Dockerfile").read_text(encoding="utf-8")
    assert "COPY agent-runtime/workflows /app/workflows" in control
    assert "COPY platform/tidal /app/tidal" in control
    assert "COPY platform/services /app/services" in control
    assert "pip install --no-deps /tmp/agent-runtime" in control

    runtime = (REPO_ROOT / "agent-runtime/Dockerfile").read_text(encoding="utf-8")
    for source in (
        "agent-runtime/tidal_runtime",
        "agent-runtime/domain_handlers",
        "agent-runtime/workflows",
    ):
        assert f"COPY {source} " in runtime
    assert "tidal_runtime.__file__" in runtime  # build-time bundle assertion
    pyproject = (REPO_ROOT / "agent-runtime/pyproject.toml").read_text(
        encoding="utf-8"
    )
    assert '"workflows" = "tidal_runtime/workflows"' in pyproject
    assert 'packages = ["tidal_runtime", "domain_handlers"]' in pyproject
