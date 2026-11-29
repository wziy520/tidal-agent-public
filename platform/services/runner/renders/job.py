"""Pure Job / Pod / ConfigMap renderers (spec 02 section 2.2, 01a section 10).

No I/O, no clock reads, no environment reads.  The renderer only consumes the
frozen :class:`RenderInput`; identical inputs always produce equal dicts.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

from services.runner.renders.context import (
    TASK_SPEC_PATH,
    TMP_MOUNT,
    TOKEN_FILE,
    TOKEN_MOUNT_DIR,
    WORKSPACE_MOUNT,
    RenderInput,
    TrustLevel,
)
from services.runner.renders.labels import (
    configmap_name,
    job_annotations,
    job_labels,
    pod_labels,
)

APP_UID = 10000
GPU_TAINTS = (
    "nvidia.com/gpu",
    "tidal.io/inference-only",
    # D-013: training nodes may also host idle-CPU agent pods.
    "tidal.io/training-only",
)


def canonical_json(payload: Any) -> str:
    """Stable JSON used for ConfigMap data and checkpoint hashing."""

    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _quantity(value: float) -> str:
    numeric = float(value)
    if numeric.is_integer():
        return str(int(numeric))
    return f"{numeric:g}"


def _require_digest(image: str) -> None:
    if "@sha256:" not in image:
        raise ValueError("runner image must be pinned by digest (image@sha256:...)")


def _task_spec_payload(inp: RenderInput) -> dict[str, Any]:
    task = inp.task
    level = getattr(task, "data_level", "")
    return {
        "id": task.id,
        "tenant_id": task.tenant_id,
        # Workflow handlers are owner-scoped (notify) and classification-aware
        # (artifact manifests / approval gates), so the sandbox must receive
        # the governance fields the server wrote onto the Task (P0-4).
        "owner_uid": task.owner_uid,
        "clearance": getattr(task, "clearance", "") or "",
        "data_level": getattr(level, "value", level) or "",
        "zone": getattr(task, "zone", "") or "",
        "task_type": task.task_type.value,
        "title": task.title,
        "params": task.params,
        "attempt": task.attempts + 1,
        "checkpoint_uri": task.checkpoint_uri,
        "checkpoint_step": task.checkpoint_step,
        "est_duration_s": task.est_duration_s,
        "active_deadline_s": task.est_duration_s * 2,
        "model_alias": inp.config.model_alias,
        "allowed_mcp_tools": list(inp.config.allowed_mcp_tools),
    }


def render_task_configmap(inp: RenderInput) -> dict[str, Any]:
    """ConfigMap carrying the read-only task spec mounted at ``/etc/tidal``."""

    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {
            "name": configmap_name(inp.task),
            "namespace": inp.namespace,
            "labels": job_labels(inp.task, inp.tenant, inp.trust),
            "annotations": job_annotations(inp),
        },
        "data": {"task.json": canonical_json(_task_spec_payload(inp))},
    }


def _proxy_url(inp: RenderInput) -> str:
    """Embed task identity as proxy Basic auth (CONNECT cannot carry headers)."""

    parsed = urlsplit(inp.config.egress_proxy_url)
    if not parsed.hostname:
        raise ValueError(f"invalid egress proxy url: {inp.config.egress_proxy_url!r}")
    userinfo = (
        f"{quote(inp.task.owner_uid, safe='')}:"
        f"{quote(inp.task.tenant_id, safe='')}:"
        f"{quote(inp.task.id, safe='')}"
    )
    host = parsed.hostname if parsed.port is None else f"{parsed.hostname}:{parsed.port}"
    return urlunsplit(
        (parsed.scheme, f"{userinfo}@{host}", parsed.path, parsed.query, parsed.fragment)
    )


def _env(inp: RenderInput) -> list[dict[str, str]]:
    task = inp.task
    deadline_s = task.est_duration_s * 2
    values = {
        "TIDAL_TASK_ID": task.id,
        "TIDAL_TENANT_ID": task.tenant_id,
        "TIDAL_TASK_TYPE": task.task_type.value,
        "TIDAL_TASK_SPEC_PATH": TASK_SPEC_PATH,
        "TIDAL_MODEL_GATEWAY_URL": inp.config.model_gateway_url,
        "TIDAL_MCP_GATEWAY_URL": inp.config.mcp_gateway_url,
        "TIDAL_ARTIFACT_ENDPOINT": inp.config.artifact_endpoint,
        # P0-6: the sandbox reaches the shared approval record through the
        # runner (task-token authenticated); it never gets DB credentials.
        "TIDAL_APPROVAL_ENDPOINT": inp.config.artifact_endpoint,
        "TIDAL_CHECKPOINT_PREFIX": inp.checkpoint_prefix,
        "TIDAL_HEARTBEAT_INTERVAL_S": str(inp.config.heartbeat_interval_s),
        "TIDAL_ACTIVE_DEADLINE_S": str(deadline_s),
        "TIDAL_ATTEMPT": str(task.attempts + 1),
    }
    if inp.config.egress_proxy_url:
        proxy = _proxy_url(inp)
        values.update(
            {
                "HTTP_PROXY": proxy,
                "HTTPS_PROXY": proxy,
                "http_proxy": proxy,
                "https_proxy": proxy,
                "NO_PROXY": inp.config.egress_no_proxy,
                "no_proxy": inp.config.egress_no_proxy,
            }
        )
    return [{"name": name, "value": value} for name, value in values.items()]


def _resources(inp: RenderInput) -> dict[str, dict[str, str]]:
    task = inp.task
    quantity = {
        "cpu": _quantity(task.est_cpu),
        "memory": f"{_quantity(task.est_mem_gb)}Gi",
        "ephemeral-storage": f"{inp.config.ephemeral_storage_gi}Gi",
    }
    return {"requests": dict(quantity), "limits": dict(quantity)}


def _security_context() -> dict[str, Any]:
    return {
        "runAsNonRoot": True,
        "runAsUser": APP_UID,
        "fsGroup": APP_UID,
        "seccompProfile": {"type": "RuntimeDefault"},
    }


def _container_security_context() -> dict[str, Any]:
    return {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "runAsNonRoot": True,
        "runAsUser": APP_UID,
        "capabilities": {"drop": ["ALL"]},
    }


def _volumes(inp: RenderInput) -> list[dict[str, Any]]:
    return [
        {
            "name": "workspace",
            # Node-local SSD: emptyDir without a medium uses the node disk and
            # the sizeLimit is charged against the ephemeral-storage request.
            "emptyDir": {"sizeLimit": f"{inp.config.workspace_size_gi}Gi"},
        },
        {
            "name": "tmp",
            "emptyDir": {
                "medium": "Memory",
                "sizeLimit": f"{inp.config.tmp_size_gi}Gi",
            },
        },
        {"name": "task-spec", "configMap": {"name": configmap_name(inp.task)}},
        {
            "name": "platform-token",
            "projected": {
                "sources": [
                    {
                        "serviceAccountToken": {
                            "audience": inp.config.token_audience,
                            "expirationSeconds": inp.config.token_ttl_s,
                            "path": TOKEN_FILE,
                        }
                    }
                ]
            },
        },
    ]


def _volume_mounts() -> list[dict[str, Any]]:
    return [
        {"name": "workspace", "mountPath": WORKSPACE_MOUNT},
        {"name": "tmp", "mountPath": TMP_MOUNT},
        {"name": "task-spec", "mountPath": "/etc/tidal", "readOnly": True},
        {"name": "platform-token", "mountPath": TOKEN_MOUNT_DIR, "readOnly": True},
    ]


def _tolerations() -> list[dict[str, str]]:
    return [
        {"key": key, "operator": "Exists", "effect": "NoSchedule"}
        for key in GPU_TAINTS
    ]


def _node_selector(inp: RenderInput) -> dict[str, str]:
    selector = {inp.config.agent_node_label: "true"}
    if inp.trust is TrustLevel.UNTRUSTED:
        selector[inp.config.sandbox_node_label] = "true"
    return selector


def _pod_spec(inp: RenderInput) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "serviceAccountName": inp.config.service_account,
        "automountServiceAccountToken": False,
        "priorityClassName": inp.config.priority_class,
        "restartPolicy": "Never",
        "terminationGracePeriodSeconds": inp.config.drain_grace_s,
        "imagePullSecrets": [
            {"name": name} for name in inp.config.image_pull_secrets
        ],
        "nodeSelector": _node_selector(inp),
        "tolerations": _tolerations(),
        "securityContext": _security_context(),
        "containers": [
            {
                "name": "agent-runtime",
                "image": inp.config.image,
                "imagePullPolicy": "IfNotPresent",
                "env": _env(inp),
                "resources": _resources(inp),
                "securityContext": _container_security_context(),
                "volumeMounts": _volume_mounts(),
            }
        ],
        "volumes": _volumes(inp),
    }
    if inp.trust is TrustLevel.UNTRUSTED:
        spec["runtimeClassName"] = inp.config.runtime_class
    return spec


def render_pod_template(inp: RenderInput) -> dict[str, Any]:
    return {
        "metadata": {"labels": pod_labels(inp.task, inp.tenant, inp.trust)},
        "spec": _pod_spec(inp),
    }


def _pod_failure_policy() -> dict[str, Any]:
    return {
        "rules": [
            {
                "action": "Ignore",
                "onPodConditions": [{"type": "DisruptionTarget", "status": "True"}],
            },
            {
                "action": "FailJob",
                "onExitCodes": {
                    "containerName": "agent-runtime",
                    "operator": "In",
                    "values": [1],
                },
            },
        ]
    }


def render_job(inp: RenderInput) -> dict[str, Any]:
    """Render the batch/v1 Job for one task attempt."""

    _require_digest(inp.config.image)
    _ = inp.trust  # validates the trust level eagerly
    suspend = bool(inp.config.kueue_enabled)
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": inp.job_name,
            "namespace": inp.namespace,
            "labels": job_labels(inp.task, inp.tenant, inp.trust),
            "annotations": job_annotations(inp),
        },
        "spec": {
            "suspend": suspend,
            "backoffLimit": 0,
            "activeDeadlineSeconds": inp.task.est_duration_s * 2,
            "ttlSecondsAfterFinished": inp.config.job_ttl_s,
            "podFailurePolicy": _pod_failure_policy(),
            "template": render_pod_template(inp),
        },
    }