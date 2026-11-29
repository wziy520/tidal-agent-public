"""Job manifest construction and label constants for the real k8s driver."""

from __future__ import annotations

from typing import Any

RUN_LABEL = "tidal.io/loadgen-run"
PHASE_LABEL = "tidal.io/loadgen-phase"
INDEX_LABEL = "tidal.io/loadgen-index"
LOW_PRIORITY = "tidal-loadgen-low"
HIGH_PRIORITY = "tidal-loadgen-high"
QUEUE_LABEL = "kueue.x-k8s.io/queue-name"


def build_job_manifest(
    *,
    name: str,
    namespace: str,
    run_id: str,
    phase: str,
    index: int,
    image: str,
    duration_s: float,
    priority_class: str,
    request_cpu: str,
    request_memory: str,
    backoff_limit: int,
    queue_name: str | None = None,
) -> dict[str, Any]:
    labels = {
        "app.kubernetes.io/name": "tidal-loadgen",
        RUN_LABEL: run_id,
        PHASE_LABEL: phase,
        INDEX_LABEL: str(index),
    }
    if queue_name:
        # Kueue manages Jobs that carry a LocalQueue label; the Job must start
        # suspended and Kueue flips suspend=false only after quota admission.
        labels[QUEUE_LABEL] = queue_name
    resources = {
        "requests": {
            "cpu": request_cpu,
            "memory": request_memory,
            "ephemeral-storage": "8Mi",
        },
        "limits": {
            "cpu": request_cpu,
            "memory": request_memory,
            "ephemeral-storage": "8Mi",
        },
    }
    job_spec: dict[str, Any] = {
        "backoffLimit": backoff_limit,
        "completions": 1,
        "parallelism": 1,
        "template": {
            "metadata": {"labels": labels},
            "spec": {
                "restartPolicy": "Never",
                "priorityClassName": priority_class,
                "terminationGracePeriodSeconds": 0,
                "securityContext": {
                    "runAsNonRoot": True,
                    "runAsUser": 65534,
                    "runAsGroup": 65534,
                    "seccompProfile": {"type": "RuntimeDefault"},
                },
                "containers": [
                    {
                        "name": "task",
                        "image": image,
                        "imagePullPolicy": "IfNotPresent",
                        "command": [
                            "sh",
                            "-c",
                            f"sleep {duration_s}; echo LOADGEN_DONE",
                        ],
                        "resources": resources,
                        "securityContext": {
                            "allowPrivilegeEscalation": False,
                            "readOnlyRootFilesystem": True,
                            "runAsNonRoot": True,
                            "runAsUser": 65534,
                            "capabilities": {"drop": ["ALL"]},
                        },
                    }
                ],
            },
        },
    }
    if queue_name:
        job_spec["suspend"] = True
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "namespace": namespace, "labels": labels},
        "spec": job_spec,
    }