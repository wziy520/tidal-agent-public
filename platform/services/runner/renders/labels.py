"""Naming, labels and annotations (contract 01a section 10)."""

from __future__ import annotations

from services.runner.renders.context import (
    APP_LABEL,
    MANAGED_BY,
    RenderInput,
    TrustLevel,
)
from tidal.models import Task, Tenant

TENANT_LABEL = "tidal.io/tenant"
TASK_ID_LABEL = "tidal.io/task-id"
TASK_TYPE_LABEL = "tidal.io/task-type"
MANAGED_BY_LABEL = "tidal.io/managed-by"
TRUST_LABEL = "tidal.io/trust"
QUEUE_LABEL = "kueue.x-k8s.io/queue-name"
QOS_LABEL = "koordinator.sh/qosClass"
TASK_KEY_ANNOTATION = "tidal.io/task-key"
ATTEMPT_ANNOTATION = "tidal.io/attempt"
CHECKPOINT_ANNOTATION = "tidal.io/checkpoint-prefix"
IMAGE_DIGEST_ANNOTATION = "tidal.io/image-digest"
RENDERED_AT_ANNOTATION = "tidal.io/rendered-at"
DRAIN_AT_ANNOTATION = "tidal.io/drain-requested-at"


def job_name(task: Task) -> str:
    """``tidal-<task_id[:8]>`` -- stable across retries and preemptions."""

    return f"tidal-{task.id[:8]}"


def configmap_name(task: Task) -> str:
    return f"tidal-task-{task.id[:8]}"


def queue_name(tenant: Tenant) -> str:
    """LocalQueue name for a tenant namespace (``tidal-u-1`` -> ``lq-u-1``)."""

    suffix = tenant.namespace.removeprefix("tidal-")
    return f"lq-{suffix}"


def task_key(task: Task) -> str:
    return task.idempotency_key or task.id


def image_digest(image: str) -> str:
    _, separator, digest = image.partition("@")
    return digest if separator else ""


def base_labels(task: Task, tenant: Tenant) -> dict[str, str]:
    return {
        "app": APP_LABEL,
        TENANT_LABEL: tenant.id,
        TASK_ID_LABEL: task.id,
        TASK_TYPE_LABEL: task.task_type.value,
        MANAGED_BY_LABEL: MANAGED_BY,
    }


def job_labels(task: Task, tenant: Tenant, trust: TrustLevel) -> dict[str, str]:
    labels = base_labels(task, tenant)
    labels[TRUST_LABEL] = trust.value
    labels[QUEUE_LABEL] = queue_name(tenant)
    return labels


def pod_labels(task: Task, tenant: Tenant, trust: TrustLevel) -> dict[str, str]:
    labels = base_labels(task, tenant)
    labels[TRUST_LABEL] = trust.value
    labels[QOS_LABEL] = "BE"
    return labels


def job_annotations(inp: RenderInput) -> dict[str, str]:
    annotations = {
        TASK_KEY_ANNOTATION: task_key(inp.task),
        ATTEMPT_ANNOTATION: str(inp.task.attempts + 1),
        CHECKPOINT_ANNOTATION: inp.checkpoint_prefix,
        IMAGE_DIGEST_ANNOTATION: image_digest(inp.config.image),
    }
    if inp.config.render_timestamp:
        annotations[RENDERED_AT_ANNOTATION] = inp.now.isoformat()
    return annotations