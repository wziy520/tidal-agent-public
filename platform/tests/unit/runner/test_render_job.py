"""T08-01..T08-05: Job/Pod/ConfigMap rendering is pure and contract-exact."""

from __future__ import annotations

import json
import re
from dataclasses import replace

import pytest

from services.runner.renders.context import RenderInput, TrustLevel
from services.runner.renders.job import (
    render_job,
    render_pod_template,
    render_task_configmap,
)
from services.runner.renders.labels import configmap_name, job_name, queue_name
from services.runner.sandbox import classify_trust
from tests.unit.runner.conftest import IMAGE
from tidal.models import TaskType

SENSITIVE_ENV = re.compile(
    r"(?i)(token|secret|password|api[_-]?key|credential|private[_-]?key)"
)


def _pod(manifest: dict) -> dict:
    return manifest["spec"]["template"]["spec"]


def _container(manifest: dict) -> dict:
    return _pod(manifest)["containers"][0]


# --- T08-01 purity / determinism -----------------------------------------


def test_render_job_is_deterministic(render_input: RenderInput) -> None:
    first = render_job(render_input)
    for _ in range(10):
        assert render_job(render_input) == first


def test_render_job_ignores_environment(
    render_input: RenderInput, monkeypatch: pytest.MonkeyPatch
) -> None:
    baseline = render_job(render_input)
    monkeypatch.setenv("TIDAL_IMAGE", "evil:latest")
    monkeypatch.setenv("TIDAL_MODEL_GATEWAY_URL", "http://evil")
    assert render_job(render_input) == baseline


def test_render_job_matches_golden(render_input: RenderInput, golden_dir) -> None:
    expected = json.loads((golden_dir / "job.json").read_text())
    assert render_job(render_input) == expected


def test_render_task_configmap_matches_golden(
    render_input: RenderInput, golden_dir
) -> None:
    expected = json.loads((golden_dir / "configmap.json").read_text())
    assert render_task_configmap(render_input) == expected


# --- T08-02 naming / labels / annotations --------------------------------


def test_job_name_is_tidal_prefix8(render_input: RenderInput) -> None:
    assert job_name(render_input.task) == "tidal-7f3c9a1b"
    assert render_job(render_input)["metadata"]["name"] == "tidal-7f3c9a1b"


def test_configmap_name_and_queue_name(render_input: RenderInput) -> None:
    assert configmap_name(render_input.task) == "tidal-task-7f3c9a1b"
    assert queue_name(render_input.tenant) == "lq-u-10086"


def test_required_labels_present(render_input: RenderInput) -> None:
    labels = render_job(render_input)["metadata"]["labels"]
    assert labels["app"] == "tidal-agent"
    assert labels["tidal.io/tenant"] == "10086"
    assert labels["tidal.io/task-id"] == render_input.task.id
    assert labels["tidal.io/task-type"] == "code_dev"
    assert labels["tidal.io/managed-by"] == "tidal"
    assert labels["tidal.io/trust"] == "untrusted"
    assert labels["kueue.x-k8s.io/queue-name"] == "lq-u-10086"


def test_pod_labels_include_qos(render_input: RenderInput) -> None:
    labels = render_job(render_input)["spec"]["template"]["metadata"]["labels"]
    assert labels["koordinator.sh/qosClass"] == "BE"
    assert labels["tidal.io/task-id"] == render_input.task.id


def test_annotations_carry_task_key_and_attempt(render_input: RenderInput) -> None:
    annotations = render_job(render_input)["metadata"]["annotations"]
    assert annotations["tidal.io/task-key"] == render_input.task.id
    assert annotations["tidal.io/attempt"] == "1"
    assert annotations["tidal.io/checkpoint-prefix"].startswith(
        "s3://tidal-artifacts/tenants/10086/"
    )
    assert annotations["tidal.io/image-digest"] == IMAGE.split("@", 1)[1]


def test_idempotency_key_used_as_task_key(render_input: RenderInput) -> None:
    task = render_input.task.model_copy(
        update={"idempotency_key": "idem-42", "updated_at": render_input.now}
    )
    inp = replace(render_input, task=task)
    annotations = render_job(inp)["metadata"]["annotations"]
    assert annotations["tidal.io/task-key"] == "idem-42"


def test_attempt_change_keeps_name_changes_annotation(
    render_input: RenderInput,
) -> None:
    retried = render_input.task.model_copy(
        update={"attempts": 2, "updated_at": render_input.now}
    )
    inp = replace(render_input, task=retried)
    first = render_job(render_input)
    second = render_job(inp)
    assert first["metadata"]["name"] == second["metadata"]["name"]
    assert second["metadata"]["annotations"]["tidal.io/attempt"] == "3"


# --- T08-03 resources / security / volumes -------------------------------


def test_requests_equal_limits(render_input: RenderInput) -> None:
    resources = _container(render_job(render_input))["resources"]
    assert resources["requests"] == resources["limits"]
    assert resources["requests"]["cpu"] == "2"
    assert resources["requests"]["memory"] == "4Gi"
    assert resources["requests"]["ephemeral-storage"] == "10Gi"


def test_security_context_restricted(render_input: RenderInput) -> None:
    pod = _pod(render_job(render_input))
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["runAsUser"] == 10000
    assert pod["securityContext"]["fsGroup"] == 10000
    assert pod["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    container = _container(render_job(render_input))
    security = container["securityContext"]
    assert security["allowPrivilegeEscalation"] is False
    assert security["readOnlyRootFilesystem"] is True
    assert security["capabilities"] == {"drop": ["ALL"]}


def test_service_account_token_not_auto_mounted(render_input: RenderInput) -> None:
    pod = _pod(render_job(render_input))
    assert pod["serviceAccountName"] == "tidal-agent"
    assert pod["automountServiceAccountToken"] is False


def test_volumes_and_mounts(render_input: RenderInput) -> None:
    pod = _pod(render_job(render_input))
    volumes = {volume["name"]: volume for volume in pod["volumes"]}
    assert volumes["workspace"]["emptyDir"]["sizeLimit"] == "20Gi"
    assert volumes["tmp"]["emptyDir"] == {"medium": "Memory", "sizeLimit": "1Gi"}
    assert volumes["task-spec"]["configMap"]["name"] == "tidal-task-7f3c9a1b"
    token = volumes["platform-token"]["projected"]["sources"][0][
        "serviceAccountToken"
    ]
    assert token["audience"] == "tidal-platform"
    assert token["expirationSeconds"] == 3600
    mounts = {
        mount["name"]: mount
        for mount in _container(render_job(render_input))["volumeMounts"]
    }
    assert mounts["workspace"]["mountPath"] == "/workspace"
    assert mounts["tmp"]["mountPath"] == "/tmp"
    assert mounts["task-spec"] == {
        "name": "task-spec",
        "mountPath": "/etc/tidal",
        "readOnly": True,
    }
    assert mounts["platform-token"]["mountPath"] == "/var/run/secrets/tidal"


def test_image_pull_secrets_and_local_ssd_workspace(render_input: RenderInput) -> None:
    pod = _pod(render_job(render_input))
    assert pod["imagePullSecrets"] == [{"name": "tidal-registry"}]
    inp = replace(
        render_input,
        config=replace(
            render_input.config,
            image_pull_secrets=("harbor-a", "harbor-b"),
            workspace_size_gi=64,
            tmp_size_gi=2,
        ),
    )
    pod = _pod(render_job(inp))
    assert pod["imagePullSecrets"] == [{"name": "harbor-a"}, {"name": "harbor-b"}]
    volumes = {volume["name"]: volume for volume in pod["volumes"]}
    assert volumes["workspace"]["emptyDir"] == {"sizeLimit": "64Gi"}
    assert volumes["tmp"]["emptyDir"] == {"medium": "Memory", "sizeLimit": "2Gi"}


def test_no_sensitive_env(render_input: RenderInput) -> None:
    env = _container(render_job(render_input))["env"]
    assert env
    for item in env:
        assert not SENSITIVE_ENV.search(item["name"]), item["name"]
    values = {item["name"]: item["value"] for item in env}
    assert values["TIDAL_TASK_SPEC_PATH"] == "/etc/tidal/task.json"
    assert values["TIDAL_HEARTBEAT_INTERVAL_S"] == "30"
    assert values["TIDAL_ACTIVE_DEADLINE_S"] == "3600"


def test_job_policies(render_input: RenderInput) -> None:
    spec = render_job(render_input)["spec"]
    assert spec["backoffLimit"] == 0
    assert spec["activeDeadlineSeconds"] == 3600
    assert spec["ttlSecondsAfterFinished"] == 3600
    pod = spec["template"]["spec"]
    assert pod["restartPolicy"] == "Never"
    assert pod["terminationGracePeriodSeconds"] == 120
    rules = spec["podFailurePolicy"]["rules"]
    assert rules[0]["action"] == "Ignore"
    assert rules[0]["onPodConditions"] == [
        {"type": "DisruptionTarget", "status": "True"}
    ]
    assert rules[1]["action"] == "FailJob"
    assert rules[1]["onExitCodes"]["values"] == [1]


# --- T08-04 RuntimeClass / trust -----------------------------------------


def test_untrusted_uses_gvisor(render_input: RenderInput) -> None:
    pod = _pod(render_job(render_input))
    assert pod["runtimeClassName"] == "gvisor"
    assert pod["nodeSelector"] == {
        "tidal.io/agent-allowed": "true",
        "tidal.io/sandbox": "true",
    }


def test_trusted_readonly_omits_runtimeclass(render_input: RenderInput) -> None:
    inp = replace(render_input, trust_level=TrustLevel.TRUSTED_READONLY)
    template = render_pod_template(inp)
    assert "runtimeClassName" not in template["spec"]
    assert template["spec"]["nodeSelector"] == {"tidal.io/agent-allowed": "true"}


def test_invalid_trust_raises(render_input: RenderInput) -> None:
    inp = replace(render_input, trust_level="root")
    with pytest.raises(ValueError, match="trust_level"):
        render_job(inp)


@pytest.mark.parametrize("task_type", [TaskType.CODE_DEV, TaskType.CODE_EVAL, TaskType.DATA])
def test_execution_types_are_untrusted(task_type: TaskType) -> None:
    assert classify_trust(task_type, {}) == "untrusted"


def test_readonly_types_are_trusted() -> None:
    assert classify_trust(TaskType.REVIEW, {}) == "trusted_readonly"
    assert classify_trust(TaskType.DOC, {}) == "trusted_readonly"


@pytest.mark.parametrize(
    "params",
    [
        {"execute": True},
        {"execute": "true"},
        {"validate_command": "compileall src"},
        {"output_patch": True},
        {"write_files": ["a"]},
    ],
)
def test_execution_forces_gvisor(params: dict) -> None:
    assert classify_trust(TaskType.REVIEW, params) == "untrusted"
    assert classify_trust(TaskType.DOC, params) == "untrusted"


def test_image_must_be_digest_pinned(render_input: RenderInput) -> None:
    inp = replace(render_input, config=replace(render_input.config, image="x:latest"))
    with pytest.raises(ValueError, match="digest"):
        render_job(inp)


# --- T08-05 Kueue / priority ---------------------------------------------


def test_queue_label_and_suspend_true(render_input: RenderInput) -> None:
    job = render_job(render_input)
    assert job["spec"]["suspend"] is True
    assert job["metadata"]["labels"]["kueue.x-k8s.io/queue-name"] == "lq-u-10086"


def test_kueue_disabled_uses_suspend_false(render_input: RenderInput) -> None:
    inp = replace(render_input, config=replace(render_input.config, kueue_enabled=False))
    job = render_job(inp)
    assert job["spec"]["suspend"] is False
    assert "kueue.x-k8s.io/queue-name" in job["metadata"]["labels"]


def test_priority_class_name(render_input: RenderInput) -> None:
    pod = _pod(render_job(render_input))
    assert pod["priorityClassName"] == "tidal-agent"
    assert pod["tolerations"] == [
        {"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"},
        {
            "key": "tidal.io/inference-only",
            "operator": "Exists",
            "effect": "NoSchedule",
        },
        {
            "key": "tidal.io/training-only",
            "operator": "Exists",
            "effect": "NoSchedule",
        },
    ]


def test_configmap_carries_task_spec(render_input: RenderInput) -> None:
    cm = render_task_configmap(render_input)
    payload = json.loads(cm["data"]["task.json"])
    assert payload["id"] == render_input.task.id
    assert payload["tenant_id"] == "10086"
    assert payload["task_type"] == "code_dev"
    assert payload["params"] == render_input.task.params
    assert payload["active_deadline_s"] == 3600
    assert payload["model_alias"] == render_input.config.model_alias
    assert cm["metadata"]["labels"]["tidal.io/managed-by"] == "tidal"