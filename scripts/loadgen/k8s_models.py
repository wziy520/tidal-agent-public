"""Result and topology models for the real multi-node load driver."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from loadgen.k8s_units import parse_cpu_quantity, parse_memory_quantity_mi


@dataclass(frozen=True)
class NodeInfo:
    """Allocatable capacity and labels for one node in the test cluster."""

    name: str
    role: str
    cpu_cores: float | None
    memory_mi: float | None
    max_pods: int | None
    pool: str
    gpu_sim: bool
    cpu_headroom: str
    schedulable: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "role": self.role,
            "cpu_allocatable": self.cpu_cores,
            "memory_allocatable_mi": self.memory_mi,
            "max_pods": self.max_pods,
            "pool": self.pool,
            "gpu_sim": self.gpu_sim,
            "cpu_headroom": self.cpu_headroom,
            "schedulable": self.schedulable,
        }


def collect_nodes(nodes: list[Any]) -> list[NodeInfo]:
    """Convert node objects into a stable topology description."""

    inventory: list[NodeInfo] = []
    for node in nodes:
        labels = node.metadata.labels or {}
        annotations = node.metadata.annotations or {}
        allocatable = node.status.allocatable or {}
        taints = node.spec.taints or []
        unschedulable_taint = any(taint.effect == "NoSchedule" for taint in taints)
        is_control_plane = "node-role.kubernetes.io/control-plane" in labels
        inventory.append(
            NodeInfo(
                name=node.metadata.name,
                role="control-plane" if is_control_plane else "worker",
                cpu_cores=(
                    parse_cpu_quantity(allocatable["cpu"]) if "cpu" in allocatable else None
                ),
                memory_mi=(
                    parse_memory_quantity_mi(allocatable["memory"])
                    if "memory" in allocatable
                    else None
                ),
                max_pods=int(allocatable["pods"]) if "pods" in allocatable else None,
                pool=labels.get("tidal.io/pool", ""),
                gpu_sim=labels.get("tidal.io/gpu-sim") == "true",
                cpu_headroom=annotations.get("tidal.io/cpu-headroom", ""),
                schedulable=not unschedulable_taint,
            )
        )
    return inventory


def pod_distribution(pods: list[Any]) -> dict[str, dict[str, int]]:
    """Count succeeded/scheduled pods per node for the multi-node report."""

    distribution: dict[str, dict[str, int]] = {}
    for pod in pods:
        node_name = pod.spec.node_name or "unscheduled"
        entry = distribution.setdefault(node_name, {"succeeded": 0, "observed": 0})
        entry["observed"] += 1
        if pod.status.phase == "Succeeded":
            entry["succeeded"] += 1
    return distribution


@dataclass(frozen=True)
class PhaseStats:
    jobs_submitted: int
    jobs_observed: int
    jobs_succeeded: int
    jobs_failed: int
    jobs_lost: int
    duplicates: int
    pods_scheduled: int
    scheduling_p50_s: float | None
    scheduling_p95_s: float | None
    scheduling_p99_s: float | None
    start_p50_s: float | None
    start_p95_s: float | None
    start_p99_s: float | None
    completion_p50_s: float | None
    completion_p95_s: float | None
    completion_p99_s: float | None
    submit_p50_s: float | None
    submit_p95_s: float | None
    submit_p99_s: float | None
    pod_retries: int
    wall_seconds: float
    submit_errors: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "jobs_submitted": self.jobs_submitted,
            "jobs_observed": self.jobs_observed,
            "jobs_succeeded": self.jobs_succeeded,
            "jobs_failed": self.jobs_failed,
            "jobs_lost": self.jobs_lost,
            "duplicates": self.duplicates,
            "pods_scheduled": self.pods_scheduled,
            "scheduling_latency_s": {
                "p50": self.scheduling_p50_s,
                "p95": self.scheduling_p95_s,
                "p99": self.scheduling_p99_s,
            },
            "start_latency_s": {
                "p50": self.start_p50_s,
                "p95": self.start_p95_s,
                "p99": self.start_p99_s,
            },
            "completion_latency_s": {
                "p50": self.completion_p50_s,
                "p95": self.completion_p95_s,
                "p99": self.completion_p99_s,
            },
            "submit_latency_s": {
                "p50": self.submit_p50_s,
                "p95": self.submit_p95_s,
                "p99": self.submit_p99_s,
            },
            "pod_retries": self.pod_retries,
            "wall_seconds": round(self.wall_seconds, 3),
            "submit_errors": list(self.submit_errors),
        }


@dataclass
class PreemptionStats:
    low_jobs: int
    high_jobs: int
    low_running_before: int
    disrupted_pods: int
    high_succeeded: int
    low_succeeded: int
    low_failed: int
    high_completion_seconds: float | None
    low_recovery_seconds: float | None
    recovery_rate: float
    triggered: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "low_jobs": self.low_jobs,
            "high_jobs": self.high_jobs,
            "low_running_before": self.low_running_before,
            "disrupted_low_pods": self.disrupted_pods,
            "high_jobs_succeeded": self.high_succeeded,
            "low_jobs_succeeded": self.low_succeeded,
            "low_jobs_failed": self.low_failed,
            "high_completion_seconds": self.high_completion_seconds,
            "low_recovery_seconds": self.low_recovery_seconds,
            "recovery_rate": round(self.recovery_rate, 6),
            "preemption_triggered": self.triggered,
        }