"""Kueue phase result models and Workload observation helpers.

Kept separate from :mod:`loadgen.kueue_verify` so the real-cluster phase
orchestration stays focused on API calls.  Everything here is pure and can be
unit-tested without a cluster.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from loadgen.k8s_units import parse_cpu_quantity, parse_timestamp_utc, seconds_between

KUEUE_GROUP = "kueue.x-k8s.io"
KUEUE_VERSION = "v1beta1"

ManifestFactory = Callable[..., dict[str, Any]]


@dataclass(frozen=True)
class KubeAPIs:
    """The API clients used by the multi-node/Kueue phases."""

    api_client: Any
    batch: Any
    core: Any
    custom: Any
    scheduling: Any


@dataclass(frozen=True)
class KueueObservation:
    admitted_peak: int
    pending_peak: int
    admitted_cpu_peak: float
    evictions: int
    admission_p50_s: float | None
    admission_p95_s: float | None
    admission_p99_s: float | None
    workloads: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "admitted_peak": self.admitted_peak,
            "pending_peak": self.pending_peak,
            "admitted_cpu_peak": round(self.admitted_cpu_peak, 4),
            "evictions": self.evictions,
            "admission_latency_s": {
                "p50": self.admission_p50_s,
                "p95": self.admission_p95_s,
                "p99": self.admission_p99_s,
            },
            "workloads": self.workloads,
        }


@dataclass(frozen=True)
class QuotaPhase:
    jobs: int
    cpu_request_cores: float
    nominal_quota_cores: float
    observation: KueueObservation
    succeeded: int
    failed: int
    lost: int
    wall_seconds: float
    passed: bool
    reasons: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "jobs": self.jobs,
            "cpu_request_cores": self.cpu_request_cores,
            "nominal_quota_cores": self.nominal_quota_cores,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "lost": self.lost,
            "wall_seconds": round(self.wall_seconds, 3),
            **self.observation.as_dict(),
            "passed": self.passed,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class BorrowPhase:
    jobs: int
    nominal_quota_cores: float
    borrowing_limit_cores: float
    observation: KueueObservation
    succeeded: int
    failed: int
    borrowed_cpu_peak: float
    wall_seconds: float
    passed: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "jobs": self.jobs,
            "nominal_quota_cores": self.nominal_quota_cores,
            "borrowing_limit_cores": self.borrowing_limit_cores,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "borrowed_cpu_peak": round(self.borrowed_cpu_peak, 4),
            "wall_seconds": round(self.wall_seconds, 3),
            **self.observation.as_dict(),
            "passed": self.passed,
        }


@dataclass(frozen=True)
class KueuePreemptionPhase:
    low_jobs: int
    high_jobs: int
    low_running_before: int
    evicted_workloads: int
    high_succeeded: int
    low_succeeded: int
    low_failed: int
    high_completion_seconds: float | None
    low_recovery_seconds: float | None
    recovery_rate: float
    passed: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "low_jobs": self.low_jobs,
            "high_jobs": self.high_jobs,
            "low_running_before": self.low_running_before,
            "evicted_workloads": self.evicted_workloads,
            "high_jobs_succeeded": self.high_succeeded,
            "low_jobs_succeeded": self.low_succeeded,
            "low_jobs_failed": self.low_failed,
            "high_completion_seconds": self.high_completion_seconds,
            "low_recovery_seconds": self.low_recovery_seconds,
            "recovery_rate": round(self.recovery_rate, 6),
            "passed": self.passed,
        }


@dataclass(frozen=True)
class HoldDrainPhase:
    jobs: int
    admitted_before: int
    evicted_jobs: int
    eviction_seconds: float | None
    resumed_jobs: int
    readmission_seconds: float | None
    succeeded: int
    failed: int
    recovery_rate: float
    passed: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "jobs": self.jobs,
            "admitted_before": self.admitted_before,
            "evicted_jobs": self.evicted_jobs,
            "eviction_seconds": self.eviction_seconds,
            "resumed_jobs": self.resumed_jobs,
            "readmission_seconds": self.readmission_seconds,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "recovery_rate": round(self.recovery_rate, 6),
            "passed": self.passed,
        }


def condition(obj: dict[str, Any], kind: str) -> dict[str, Any] | None:
    """Return a True condition of the given type, or ``None``."""

    status = obj.get("status") or {}
    for item in status.get("conditions") or []:
        if item.get("type") == kind and item.get("status") == "True":
            return item
    return None


def workload_job_name(workload: dict[str, Any]) -> str | None:
    metadata = workload.get("metadata") or {}
    for ref in metadata.get("ownerReferences") or []:
        if ref.get("kind") == "Job":
            return ref.get("name")
    return None


def workload_cpu_cores(workload: dict[str, Any]) -> float:
    """CPU cores requested by one Workload (sum over podSets/containers)."""

    total = 0.0
    spec = workload.get("spec") or {}
    for pod_set in spec.get("podSets") or []:
        count = pod_set.get("count") or 1
        template = pod_set.get("template") or {}
        pod_spec = template.get("spec") or {}
        for container in pod_spec.get("containers") or []:
            requests = (container.get("resources") or {}).get("requests") or {}
            value = requests.get("cpu")
            if value:
                total += count * parse_cpu_quantity(str(value))
        for container in pod_spec.get("initContainers") or []:
            requests = (container.get("resources") or {}).get("requests") or {}
            value = requests.get("cpu")
            if value:
                total += count * parse_cpu_quantity(str(value))
    return total


def workload_admission_latency(workload: dict[str, Any]) -> float | None:
    metadata = workload.get("metadata") or {}
    created = parse_timestamp_utc(metadata.get("creationTimestamp"))
    admitted = condition(workload, "Admitted")
    admitted_at = parse_timestamp_utc((admitted or {}).get("lastTransitionTime"))
    return seconds_between(admitted_at, created)


def workload_is_finished(workload: dict[str, Any]) -> bool:
    return condition(workload, "Finished") is not None


def workload_is_evicted(workload: dict[str, Any]) -> bool:
    return condition(workload, "Evicted") is not None


def workload_is_admitted(workload: dict[str, Any]) -> bool:
    return condition(workload, "Admitted") is not None


def summarize_workloads(
    workloads: list[dict[str, Any]],
    job_names: set[str],
) -> tuple[int, int, float, int, int, list[float]]:
    """Return (admitted_inflight, pending, admitted_cpu, evicted, finished, latencies)."""

    admitted = 0
    pending = 0
    admitted_cpu = 0.0
    evicted = 0
    finished = 0
    latencies: list[float] = []
    for workload in workloads:
        job_name = workload_job_name(workload)
        if job_name is None or job_name not in job_names:
            continue
        if workload_is_admitted(workload):
            # Record the admission wait even when the workload has already
            # finished, so the phase p50/p95/p99 covers every admitted Job.
            latency = workload_admission_latency(workload)
            if latency is not None:
                latencies.append(latency)
        if workload_is_evicted(workload):
            evicted += 1
            # An evicted workload has lost its admission; it is requeued and
            # will be counted again only after Kueue admits it anew.
            continue
        if workload_is_finished(workload):
            finished += 1
            continue
        if workload_is_admitted(workload):
            admitted += 1
            admitted_cpu += workload_cpu_cores(workload)
        else:
            pending += 1
    return admitted, pending, admitted_cpu, evicted, finished, latencies