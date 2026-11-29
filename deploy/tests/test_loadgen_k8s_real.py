"""Unit tests for the multi-node / Kueue real-mode helpers (no cluster needed)."""

from __future__ import annotations

from types import SimpleNamespace

from loadgen.k8s_real import build_job_manifest, collect_nodes, pod_distribution
from loadgen.k8s_units import (
    parse_cpu_quantity,
    parse_memory_quantity_mi,
    parse_timestamp_utc,
)
from loadgen.kueue_models import (
    summarize_workloads as summarize_kueue_workloads,
)
from loadgen.kueue_models import (
    workload_admission_latency,
    workload_cpu_cores,
)


def _manifest(queue_name: str | None = None) -> dict:
    return build_job_manifest(
        name="lg-run-0000",
        namespace="tidal-kueue",
        run_id="run",
        phase="scale",
        index=0,
        image="tidal-loadgen:1",
        duration_s=0.5,
        priority_class="tidal-loadgen-low",
        request_cpu="50m",
        request_memory="8Mi",
        backoff_limit=3,
        queue_name=queue_name,
    )


def test_manifest_without_kueue_is_not_suspended() -> None:
    manifest = _manifest()
    assert "suspend" not in manifest["spec"]
    assert "kueue.x-k8s.io/queue-name" not in manifest["metadata"]["labels"]


def test_manifest_with_kueue_has_label_and_suspend() -> None:
    manifest = _manifest("tidal-lq")
    assert manifest["spec"]["suspend"] is True
    assert manifest["metadata"]["labels"]["kueue.x-k8s.io/queue-name"] == "tidal-lq"


def test_quantity_parsing() -> None:
    assert parse_cpu_quantity("500m") == 0.5
    assert parse_cpu_quantity("2") == 2.0
    assert parse_memory_quantity_mi("8Mi") == 8.0
    assert parse_memory_quantity_mi("1Gi") == 1024.0
    assert parse_timestamp_utc("2026-11-22T08:00:00Z") is not None
    assert parse_timestamp_utc(None) is None


def _node(
    name: str,
    *,
    role: str = "worker",
    taint: bool = False,
    labels: dict | None = None,
) -> SimpleNamespace:
    node_labels = dict(labels or {})
    if role == "control-plane":
        node_labels["node-role.kubernetes.io/control-plane"] = ""
    taints = (
        [SimpleNamespace(effect="NoSchedule", key="node-role.kubernetes.io/control-plane")]
        if taint
        else []
    )
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name,
            labels=node_labels,
            annotations={"tidal.io/cpu-headroom": "2"},
        ),
        status=SimpleNamespace(
            allocatable={"cpu": "6", "memory": "6Gi", "pods": "300"}
        ),
        spec=SimpleNamespace(taints=taints),
    )


def test_collect_nodes_splits_control_plane_and_workers() -> None:
    inventory = collect_nodes(
        [
            _node("cp", role="control-plane", taint=True),
            _node(
                "w1",
                labels={
                    "tidal.io/pool": "idle-gpu",
                    "tidal.io/agent-allowed": "true",
                    "tidal.io/gpu-sim": "true",
                },
            ),
        ]
    )
    assert inventory[0].role == "control-plane"
    assert inventory[0].schedulable is False
    assert inventory[1].role == "worker"
    assert inventory[1].schedulable is True
    assert inventory[1].cpu_cores == 6.0
    assert inventory[1].max_pods == 300
    assert inventory[1].gpu_sim is True
    assert inventory[1].cpu_headroom == "2"


def test_pod_distribution_counts_succeeded_by_node() -> None:
    pods = [
        SimpleNamespace(spec=SimpleNamespace(node_name="w1"), status=SimpleNamespace(phase="Succeeded")),
        SimpleNamespace(spec=SimpleNamespace(node_name="w1"), status=SimpleNamespace(phase="Failed")),
        SimpleNamespace(spec=SimpleNamespace(node_name="w2"), status=SimpleNamespace(phase="Succeeded")),
    ]
    assert pod_distribution(pods) == {
        "w1": {"observed": 2, "succeeded": 1},
        "w2": {"observed": 1, "succeeded": 1},
    }


def _workload(
    job_name: str,
    *,
    cpu: str = "100m",
    admitted_at: str = "2026-11-22T08:00:02Z",
    finished: bool = False,
    evicted: bool = False,
) -> dict:
    conditions = []
    if admitted_at:
        conditions.append(
            {"type": "Admitted", "status": "True", "lastTransitionTime": admitted_at}
        )
    if finished:
        conditions.append({"type": "Finished", "status": "True"})
    if evicted:
        conditions.append({"type": "Evicted", "status": "True"})
    return {
        "metadata": {
            "name": f"job-{job_name}-abc",
            "creationTimestamp": "2026-11-22T08:00:00Z",
            "ownerReferences": [{"kind": "Job", "name": job_name}],
        },
        "spec": {
            "podSets": [
                {
                    "count": 1,
                    "template": {
                        "spec": {
                            "containers": [
                                {
                                    "name": "task",
                                    "resources": {"requests": {"cpu": cpu}},
                                }
                            ]
                        }
                    },
                }
            ]
        },
        "status": {"conditions": conditions},
    }


def test_workload_cpu_and_admission_latency() -> None:
    workload = _workload("lg-1", cpu="250m")
    assert workload_cpu_cores(workload) == 0.25
    assert workload_admission_latency(workload) == 2.0


def test_summarize_workloads_separates_pending_finished_evicted() -> None:
    jobs = {"lg-1", "lg-2", "lg-3", "lg-4"}
    workloads = [
        _workload("lg-1", cpu="100m"),
        _workload("lg-2", cpu="200m", admitted_at="", finished=False),
        _workload("lg-3", cpu="300m", finished=True),
        _workload("lg-4", cpu="400m", evicted=True),
    ]
    admitted, pending, cpu, evicted, finished, latencies = summarize_kueue_workloads(
        workloads, jobs
    )
    assert admitted == 1
    assert pending == 1
    assert cpu == 0.1
    assert evicted == 1
    assert finished == 1
    # Finished and evicted workloads were admitted too; their wait is kept.
    assert latencies == [2.0, 2.0, 2.0]