"""E5-T1: control-plane resilience (replicas, PDB, spread, probes, priority)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from conftest import by_kind, by_name, container_of, helm_render

CONTROL_PLANE = {
    "tidal-apiserver",
    "tidal-scheduler",
    "tidal-runner",
    "tidal-watchdog",
    "tidal-model-gateway",
    "tidal-mcp-gateway",
    "tidal-console",
}
PDB_SERVICES = CONTROL_PLANE - {"tidal-console"}


def test_control_plane_has_at_least_two_replicas(
    chart_docs: list[dict[str, Any]],
) -> None:
    for name in CONTROL_PLANE:
        deployment = by_name(chart_docs, "Deployment", name)
        assert deployment["spec"]["replicas"] >= 2, name


def test_pdb_covers_every_stateless_control_plane_service(
    chart_docs: list[dict[str, Any]],
) -> None:
    pdbs = by_kind(chart_docs, "PodDisruptionBudget")
    assert {pdb["metadata"]["name"] for pdb in pdbs} == PDB_SERVICES
    for pdb in pdbs:
        assert pdb["spec"]["minAvailable"] == 1, pdb["metadata"]["name"]
        selector = pdb["spec"]["selector"]["matchLabels"]
        assert selector["app.kubernetes.io/name"] == pdb["metadata"]["name"]


def test_topology_spread_across_hostname_and_zone(
    chart_docs: list[dict[str, Any]],
) -> None:
    for name in CONTROL_PLANE:
        pod_spec = by_name(chart_docs, "Deployment", name)["spec"]["template"]["spec"]
        spread = pod_spec["topologySpreadConstraints"]
        by_key = {item["topologyKey"]: item for item in spread}
        assert "kubernetes.io/hostname" in by_key, name
        assert "topology.kubernetes.io/zone" in by_key, name
        hostname = by_key["kubernetes.io/hostname"]
        assert hostname["maxSkew"] == 1
        assert hostname["whenUnsatisfiable"] == "DoNotSchedule"
        assert hostname["labelSelector"]["matchLabels"]["app.kubernetes.io/name"] == name


def test_control_plane_priority_is_above_agent(chart_docs: list[dict[str, Any]]) -> None:
    classes = {
        doc["metadata"]["name"]: doc for doc in by_kind(chart_docs, "PriorityClass")
    }
    assert "tidal-control-plane" in classes
    assert classes["tidal-control-plane"]["value"] > classes["tidal-agent"]["value"]
    for name in CONTROL_PLANE:
        pod_spec = by_name(chart_docs, "Deployment", name)["spec"]["template"]["spec"]
        assert pod_spec["priorityClassName"] == "tidal-control-plane", name


def test_graceful_termination_and_startup_probe(
    chart_docs: list[dict[str, Any]],
) -> None:
    for name in CONTROL_PLANE:
        pod_spec = by_name(chart_docs, "Deployment", name)["spec"]["template"]["spec"]
        assert pod_spec["terminationGracePeriodSeconds"] >= 60, name
        container = container_of(by_name(chart_docs, "Deployment", name))
        assert container["startupProbe"]["httpGet"]["path"], name
        assert container["startupProbe"]["failureThreshold"] >= 10, name
        assert container["lifecycle"]["preStop"]["exec"]["command"], name


def test_readiness_gates_are_opt_in(
    tmp_path: Path, helm_bin: str, chart_docs: list[dict[str, Any]]
) -> None:
    default_pod = by_name(
        chart_docs, "Deployment", "tidal-apiserver"
    )["spec"]["template"]["spec"]
    assert "readinessGates" not in default_pod

    docs, result = helm_render(
        helm_bin,
        tmp_path,
        values={
            "apiserver": {
                "readinessGates": [{"conditionType": "tidal.io/dependencies-ready"}]
            }
        },
    )
    assert result.returncode == 0, result.stderr
    pod_spec = by_name(docs, "Deployment", "tidal-apiserver")["spec"]["template"]["spec"]
    assert pod_spec["readinessGates"] == [
        {"conditionType": "tidal.io/dependencies-ready"}
    ]


def test_watchdog_soft_anti_affinity_preserved(
    chart_docs: list[dict[str, Any]],
) -> None:
    pod_spec = by_name(chart_docs, "Deployment", "tidal-watchdog")["spec"][
        "template"
    ]["spec"]
    anti = pod_spec["affinity"]["podAntiAffinity"]
    assert anti["preferredDuringSchedulingIgnoredDuringExecution"]