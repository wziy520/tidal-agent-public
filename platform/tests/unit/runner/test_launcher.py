"""T08-06/T10-03: launcher idempotency, cancel and drain signalling."""

from __future__ import annotations

import pytest

from services.runner.launcher import KubernetesJobLauncher
from services.runner.repositories import MemoryRunMetadataRepo
from services.runner.sandbox import SandboxUnavailable
from tidal.errors import NotFound


def _launcher(fake_k8s, render_config, sandbox, fixed_now):
    return KubernetesJobLauncher(
        gateway=fake_k8s,
        repo=MemoryRunMetadataRepo(),
        render_cfg=render_config,
        sandbox=sandbox,
        clock=lambda: fixed_now,
        namespace_for=lambda tenant: tenant.namespace,
    )


async def test_launch_applies_configmap_then_job(
    fake_k8s, render_config, sandbox, fixed_now, task, tenant
) -> None:
    launcher = _launcher(fake_k8s, render_config, sandbox, fixed_now)
    name = await launcher.launch(task, tenant)
    assert name == "tidal-7f3c9a1b"
    assert [obj["kind"] for _fm, obj in fake_k8s.applied] == ["ConfigMap", "Job"]
    assert {fm for fm, _obj in fake_k8s.applied} == {"tidal-runner"}
    job = fake_k8s.applied[1][1]
    assert job["metadata"]["namespace"] == "tidal-u-10086"
    env = {
        item["name"]: item["value"]
        for item in job["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    assert env["TIDAL_CHECKPOINT_PREFIX"].endswith(f"/{task.id}/checkpoints/")


async def test_launch_twice_same_job(
    fake_k8s, render_config, sandbox, fixed_now, task, tenant
) -> None:
    launcher = _launcher(fake_k8s, render_config, sandbox, fixed_now)
    first = await launcher.launch(task, tenant)
    applies_after_first = len(fake_k8s.applied)
    second = await launcher.launch(task, tenant)
    assert first == second
    assert len(fake_k8s.applied) == applies_after_first


async def test_launch_sandbox_unavailable_raises(
    fake_k8s, render_config, sandbox, fixed_now, task, tenant
) -> None:
    fake_k8s.runtimeclass_present = False
    launcher = _launcher(fake_k8s, render_config, sandbox, fixed_now)
    with pytest.raises(SandboxUnavailable):
        await launcher.launch(task, tenant)
    assert fake_k8s.applied == []


async def test_cancel_deletes_job_with_background(
    fake_k8s, render_config, sandbox, fixed_now, task, tenant
) -> None:
    launcher = _launcher(fake_k8s, render_config, sandbox, fixed_now)
    name = await launcher.launch(task, tenant)
    await launcher.cancel(name)
    assert fake_k8s.deleted_jobs == [("tidal-u-10086", name, "Background")]


async def test_cancel_unknown_job_raises(fake_k8s, render_config, sandbox, fixed_now) -> None:
    launcher = _launcher(fake_k8s, render_config, sandbox, fixed_now)
    with pytest.raises(NotFound):
        await launcher.cancel("tidal-missing")


async def test_signal_drain_annotates_and_deletes_pod_with_grace(
    fake_k8s, render_config, sandbox, fixed_now, task, tenant
) -> None:
    launcher = _launcher(fake_k8s, render_config, sandbox, fixed_now)
    name = await launcher.launch(task, tenant)
    fake_k8s.pods = [
        {
            "metadata": {
                "name": "tidal-7f3c9a1b-x",
                "namespace": "tidal-u-10086",
                "labels": {"job-name": name},
            }
        }
    ]
    await launcher.signal_drain(name)
    assert len(fake_k8s.annotated) == 1
    namespace, annotated_name, annotations = fake_k8s.annotated[0]
    assert namespace == "tidal-u-10086"
    assert annotated_name == name
    assert "tidal.io/drain-requested-at" in annotations
    assert fake_k8s.pod_deletes == [("tidal-u-10086", "tidal-7f3c9a1b-x", 120)]
    assert fake_k8s.deleted_jobs == []


async def test_signal_drain_unknown_job_is_noop(
    fake_k8s, render_config, sandbox, fixed_now
) -> None:
    launcher = _launcher(fake_k8s, render_config, sandbox, fixed_now)
    await launcher.signal_drain("tidal-missing")
    assert fake_k8s.annotated == []
    assert fake_k8s.pod_deletes == []


async def test_doc_with_template_untrusted_renders_gvisor(
    fake_k8s, render_config, sandbox, fixed_now, task, tenant
) -> None:
    from tidal.models import TaskType

    doc_task = task.model_copy(
        update={"task_type": TaskType.DOC, "params": {"input_uris": ["s3://x"]}}
    )
    launcher = KubernetesJobLauncher(
        gateway=fake_k8s,
        repo=MemoryRunMetadataRepo(),
        render_cfg=render_config,
        sandbox=sandbox,
        clock=lambda: fixed_now,
        namespace_for=lambda t: t.namespace,
        trust_level_for=lambda _task: "untrusted",
    )
    name = await launcher.launch(doc_task, tenant)
    job = next(obj for _fm, obj in fake_k8s.applied if obj["kind"] == "Job")
    assert job["metadata"]["name"] == name
    assert job["metadata"]["labels"]["tidal.io/trust"] == "untrusted"
    assert job["spec"]["template"]["spec"]["runtimeClassName"] == "gvisor"


async def test_doc_with_params_untrusted_is_rejected_without_gvisor(
    fake_k8s, render_config, sandbox, fixed_now, task, tenant
) -> None:
    from tidal.models import TaskType

    fake_k8s.runtimeclass_present = False
    doc_task = task.model_copy(
        update={
            "task_type": TaskType.DOC,
            "params": {"input_uris": ["s3://x"], "trust_level": "untrusted"},
        }
    )
    launcher = _launcher(fake_k8s, render_config, sandbox, fixed_now)
    with pytest.raises(SandboxUnavailable):
        await launcher.launch(doc_task, tenant)
    assert fake_k8s.applied == []


async def test_doc_without_declaration_stays_runc_readonly(
    fake_k8s, render_config, sandbox, fixed_now, task, tenant
) -> None:
    from tidal.models import TaskType

    doc_task = task.model_copy(
        update={"task_type": TaskType.DOC, "params": {"input_uris": ["s3://x"]}}
    )
    launcher = _launcher(fake_k8s, render_config, sandbox, fixed_now)
    await launcher.launch(doc_task, tenant)
    job = next(obj for _fm, obj in fake_k8s.applied if obj["kind"] == "Job")
    assert job["metadata"]["labels"]["tidal.io/trust"] == "trusted_readonly"
    assert "runtimeClassName" not in job["spec"]["template"]["spec"]