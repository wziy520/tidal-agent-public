"""T08-07/T10-01/02/03/06: Job event -> state machine mapping."""

from __future__ import annotations

import pytest

from services.runner.artifacts import ArtifactCollector
from services.runner.launcher import KubernetesJobLauncher
from services.runner.models import RunMetadata
from services.runner.reconciler import TaskReconciler, decide_terminal
from services.runner.renders.context import RenderConfig
from services.runner.repositories import MemoryRunMetadataRepo
from services.runner.retry import FixedRng, RetryPolicy
from services.runner.sandbox import SandboxPreflight
from tests.conftest import make_task
from tests.unit.runner.conftest import (
    TASK_ID,
    job_active,
    job_complete,
    job_failed,
    pod_dict,
)
from tidal.errors import InvalidTransition
from tidal.models import TaskType
from tidal.statemachine import TaskState

POLICY = RetryPolicy()


def _plan(**overrides):
    data = {
        "exit_code": 0,
        "reason": None,
        "disrupted": False,
        "has_checkpoint": False,
        "attempts": 1,
        "max_attempts": 3,
        "preemptions": 0,
        "max_preemptions": 10,
        "retry_policy": POLICY,
        "rng": FixedRng(),
        "deadline_exceeded": False,
    }
    data.update(overrides)
    return decide_terminal(**data)


def test_exit0_succeeds() -> None:
    plan = _plan()
    assert plan.chain == (TaskState.SUCCEEDED,)
    assert plan.collect_artifacts is True


def test_exit1_fatal_no_retry() -> None:
    plan = _plan(exit_code=1)
    assert plan.chain == (TaskState.FAILED,)
    assert plan.error == "runtime_failure"
    assert plan.retry_after_s is None


def test_exit2_retryable_with_backoff() -> None:
    plan = _plan(exit_code=2, attempts=1)
    assert plan.chain == (TaskState.FAILED, TaskState.QUEUED)
    assert plan.retry_after_s == 30
    plan2 = _plan(exit_code=2, attempts=2)
    assert plan2.retry_after_s == 60


def test_exit2_exhausted_fails() -> None:
    plan = _plan(exit_code=2, attempts=3)
    assert plan.chain == (TaskState.FAILED,)
    assert plan.error == "retry_exhausted"


def test_exit75_preemption_chain() -> None:
    plan = _plan(exit_code=75, has_checkpoint=True)
    assert plan.chain == (
        TaskState.CHECKPOINTED,
        TaskState.PREEMPTED,
        TaskState.QUEUED,
    )
    assert plan.counts_preemption is True
    assert plan.retry_after_s is None


def test_exit75_without_checkpoint_fails() -> None:
    plan = _plan(exit_code=75, has_checkpoint=False)
    assert plan.chain == (TaskState.FAILED,)
    assert plan.error == "checkpoint_missing"


def test_exit75_budget_exhausted() -> None:
    plan = _plan(exit_code=75, has_checkpoint=True, preemptions=10)
    assert plan.chain[-1] is TaskState.FAILED
    assert plan.error == "preemption_budget_exhausted"


def test_exit77_approval_suspension_requeues_without_preemption_budget() -> None:
    plan = _plan(exit_code=77, has_checkpoint=True, preemptions=10)
    assert plan.chain == (
        TaskState.CHECKPOINTED,
        TaskState.PREEMPTED,
        TaskState.QUEUED,
    )
    assert plan.error == "approval_pending"
    assert plan.counts_preemption is False


def test_exit77_without_checkpoint_fails_closed() -> None:
    plan = _plan(exit_code=77, has_checkpoint=False)
    assert plan.chain == (TaskState.FAILED,)
    assert plan.error == "checkpoint_missing"


def test_exit76_timeout_is_retryable() -> None:
    # P2-3: the runner and the scheduler agree on the retryable exit matrix.
    plan = _plan(exit_code=76)
    assert plan.chain == (TaskState.FAILED, TaskState.QUEUED)
    assert plan.error == "runtime_timeout"
    assert plan.retry_after_s == 30

    exhausted = _plan(exit_code=76, attempts=3)
    assert exhausted.chain == (TaskState.FAILED,)
    assert exhausted.error == "retry_exhausted"


@pytest.mark.parametrize(
    ("overrides", "chain", "error"),
    [
        ({"reason": "OOMKilled", "exit_code": 137}, (TaskState.FAILED,), "oom_killed"),
        ({"deadline_exceeded": True}, (TaskState.FAILED,), "deadline_exceeded"),
    ],
)
def test_resource_and_deadline_failures(overrides, chain, error) -> None:
    plan = _plan(**overrides)
    assert plan.chain == chain
    assert plan.error == error


def test_137_with_disruption_and_checkpoint_requeues() -> None:
    plan = _plan(exit_code=137, disrupted=True, has_checkpoint=True)
    assert plan.chain[0] is TaskState.CHECKPOINTED
    assert plan.chain[-1] is TaskState.QUEUED
    assert plan.counts_preemption is True


def test_137_without_checkpoint_retryable() -> None:
    plan = _plan(exit_code=137, disrupted=True, has_checkpoint=False, attempts=1)
    assert plan.chain[-1] is TaskState.QUEUED
    assert plan.retry_after_s == 30


def test_143_treated_as_preempt() -> None:
    plan = _plan(exit_code=143, has_checkpoint=True)
    assert plan.chain == (
        TaskState.CHECKPOINTED,
        TaskState.PREEMPTED,
        TaskState.QUEUED,
    )


def test_missing_exit_code_unknown_failure_retries() -> None:
    plan = _plan(exit_code=None, attempts=1)
    assert plan.chain[-1] is TaskState.QUEUED


def test_unknown_failure_exhausted() -> None:
    plan = _plan(exit_code=None, attempts=3)
    assert plan.chain == (TaskState.FAILED,)
    assert plan.error == "retry_exhausted"


# --- reconciler integration ----------------------------------------------


class Recorder:
    def __init__(self) -> None:
        self.events: list = []

    async def publish(self, event) -> None:
        self.events.append(event)


def _reconciler(fake_k8s, object_reader, fixed_now, meta_repo=None, recorder=None):
    meta_repo = meta_repo or MemoryRunMetadataRepo()
    recorder = recorder or Recorder()
    task_repo = _MemoryTaskRepo()
    collector = ArtifactCollector(
        reader=object_reader, bucket="tidal-artifacts", clock=lambda: fixed_now
    )
    rec = TaskReconciler(
        gateway=fake_k8s,
        task_repo=task_repo,
        event_sink=recorder,
        meta_repo=meta_repo,
        launcher=KubernetesJobLauncher(
            gateway=fake_k8s,
            repo=meta_repo,
            render_cfg=RenderConfig(
                image="registry.internal/tidal/agent-runtime@sha256:" + "a" * 64
            ),
            sandbox=SandboxPreflight(fake_k8s),
            clock=lambda: fixed_now,
            namespace_for=lambda tenant: tenant.namespace,
        ),
        collector=collector,
        retry_policy=POLICY,
        clock=lambda: fixed_now,
        rng_factory=FixedRng,
    )
    return rec, task_repo, recorder, meta_repo


class _MemoryTaskRepo:
    def __init__(self) -> None:
        self.tasks: dict = {}
        self.saves: list = []

    async def get(self, task_id):
        return self.tasks.get(task_id)

    async def save(self, task):
        self.tasks[task.id] = task
        self.saves.append(task)

    async def by_idempotency(self, tenant_id, key):
        return None

    async def list(self, tenant_id, state, page, limit):
        return list(self.tasks.values()), len(self.tasks)

    async def count_running(self, tenant_id):
        return 0


def _running_task(**overrides):
    from tests.unit.runner.conftest import FIXED_NOW

    base = make_task(
        id=TASK_ID,
        tenant_id="10086",
        task_type=TaskType.CODE_DEV,
        state=TaskState.RUNNING,
        attempts=1,
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
        started_at=FIXED_NOW,
    )
    return base.model_copy(update=overrides)


async def test_event_active_to_running(fake_k8s, object_reader, fixed_now, task) -> None:
    rec, task_repo, recorder, _meta = _reconciler(
        fake_k8s, object_reader, fixed_now
    )
    admitted = task.model_copy(update={"state": TaskState.ADMITTED})
    task_repo.tasks[admitted.id] = admitted
    outcome = await rec.on_job_event("MODIFIED", job_active())
    assert outcome.task.state is TaskState.RUNNING
    assert outcome.task.started_at == fixed_now
    assert recorder.events[-1].actor == "system:runner"
    assert fake_k8s.list_pods_calls == []


async def test_complete_exit0_to_succeeded(
    fake_k8s, object_reader, fixed_now
) -> None:
    import hashlib
    import json

    task = _running_task()
    body = b"hello"
    manifest = {
        "task_id": task.id,
        "tenant_id": task.tenant_id,
        "handler": "code_dev",
        "files": [
            {
                "name": "out.txt",
                "uri": f"s3://tidal-artifacts/tenants/10086/{task.id}/artifacts/out.txt",
                "size": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
            }
        ],
        "created_at": "2026-11-22T21:00:00Z",
    }
    object_reader.objects[
        f"s3://tidal-artifacts/tenants/10086/{task.id}/artifacts/out.txt"
    ] = body
    object_reader.objects[
        f"s3://tidal-artifacts/tenants/10086/{task.id}/artifacts/manifest.json"
    ] = json.dumps(manifest).encode()
    rec, task_repo, recorder, _meta = _reconciler(
        fake_k8s, object_reader, fixed_now
    )
    task_repo.tasks[task.id] = task
    fake_k8s.pods = [pod_dict(0)]
    outcome = await rec.on_job_event("MODIFIED", job_complete())
    assert outcome.task.state is TaskState.SUCCEEDED
    assert outcome.task.result_uri.endswith("/artifacts/manifest.json")
    assert fake_k8s.list_pods_calls == ["tidal-7f3c9a1b"]


async def test_artifact_failure_marks_failed(
    fake_k8s, object_reader, fixed_now
) -> None:
    task = _running_task()
    rec, task_repo, _recorder, _meta = _reconciler(
        fake_k8s, object_reader, fixed_now
    )
    task_repo.tasks[task.id] = task
    fake_k8s.pods = [pod_dict(0)]
    outcome = await rec.on_job_event("MODIFIED", job_complete())
    assert outcome.task.state is TaskState.FAILED
    assert outcome.task.error == "artifact_manifest_invalid"


async def test_failure_does_not_read_manifest(
    fake_k8s, object_reader, fixed_now
) -> None:
    task = _running_task()
    rec, task_repo, _recorder, _meta = _reconciler(
        fake_k8s, object_reader, fixed_now
    )
    task_repo.tasks[task.id] = task
    fake_k8s.pods = [pod_dict(1)]
    outcome = await rec.on_job_event("MODIFIED", job_failed())
    assert outcome.task.state is TaskState.FAILED
    assert object_reader.reads == []


async def test_failed_exit2_requeues_with_backoff(
    fake_k8s, object_reader, fixed_now
) -> None:
    task = _running_task(attempts=1)
    rec, task_repo, recorder, meta_repo = _reconciler(
        fake_k8s, object_reader, fixed_now
    )
    task_repo.tasks[task.id] = task
    meta_repo.tasks[task.id] = RunMetadata(
        task_id=task.id,
        tenant_id=task.tenant_id,
        job_name="tidal-7f3c9a1b",
        updated_at=fixed_now,
    )
    fake_k8s.pods = [pod_dict(2)]
    outcome = await rec.on_job_event("MODIFIED", job_failed())
    assert outcome.task.state is TaskState.QUEUED
    meta = await meta_repo.get(task.id)
    assert meta.retry_after is not None
    assert meta.job_name is None
    assert fake_k8s.deleted_jobs
    assert recorder.events[-1].to_state is TaskState.QUEUED


async def test_exit75_chain_preserves_checkpoint(
    fake_k8s, object_reader, fixed_now
) -> None:
    task = _running_task()
    rec, task_repo, recorder, meta_repo = _reconciler(
        fake_k8s, object_reader, fixed_now
    )
    task_repo.tasks[task.id] = task
    meta = RunMetadata(
        task_id=task.id,
        tenant_id=task.tenant_id,
        job_name="tidal-7f3c9a1b",
        checkpoint_uri=f"s3://tidal-artifacts/tenants/10086/{task.id}/checkpoints/step-0007.json",
        checkpoint_step=7,
        updated_at=fixed_now,
    )
    meta_repo.tasks[task.id] = meta
    fake_k8s.pods = [pod_dict(75)]
    outcome = await rec.on_job_event("MODIFIED", job_failed())
    assert [e.to_state for e in recorder.events] == [
        TaskState.CHECKPOINTED,
        TaskState.PREEMPTED,
        TaskState.QUEUED,
    ]
    assert outcome.task.checkpoint_step == 7
    assert outcome.task.checkpoint_uri.endswith("step-0007.json")
    assert outcome.task.attempts == 1
    assert (await meta_repo.get(task.id)).preemptions == 1
    assert (await meta_repo.get(task.id)).retry_after is None
    assert all(
        e.ts >= fixed_now for e in recorder.events
    ), "events must be ordered"


async def test_invalid_transition_not_written(
    fake_k8s, object_reader, fixed_now, task
) -> None:
    queued = task.model_copy(update={"state": TaskState.QUEUED})
    rec, task_repo, recorder, _meta = _reconciler(
        fake_k8s, object_reader, fixed_now
    )
    task_repo.tasks[queued.id] = queued
    fake_k8s.pods = [pod_dict(0)]
    with pytest.raises(InvalidTransition):
        await rec.on_job_event("MODIFIED", job_complete())
    assert task_repo.saves == []
    assert recorder.events == []


async def test_terminal_job_while_admitted_resyncs_through_running(
    fake_k8s, object_reader, fixed_now
) -> None:
    """A missed RUNNING write-back must not wedge the task in ADMITTED."""

    task = _running_task().model_copy(update={"state": TaskState.ADMITTED})
    rec, task_repo, recorder, _meta = _reconciler(
        fake_k8s, object_reader, fixed_now
    )
    task_repo.tasks[task.id] = task
    fake_k8s.pods = [pod_dict(1)]
    outcome = await rec.on_job_event("MODIFIED", job_failed())
    assert outcome.task.state is TaskState.FAILED
    transitions = [(event.from_state, event.to_state, event.reason) for event in recorder.events]
    assert (TaskState.ADMITTED, TaskState.RUNNING, "resync") in transitions
    assert (TaskState.RUNNING, TaskState.FAILED) in [
        (event.from_state, event.to_state) for event in recorder.events
    ]


async def test_terminal_success_while_admitted_resyncs_then_succeeds(
    fake_k8s, object_reader, fixed_now
) -> None:
    import hashlib
    import json

    task = _running_task().model_copy(update={"state": TaskState.ADMITTED})
    body = b"hello"
    manifest = {
        "task_id": task.id,
        "tenant_id": task.tenant_id,
        "handler": "code_dev",
        "files": [
            {
                "name": "out.txt",
                "uri": f"s3://tidal-artifacts/tenants/10086/{task.id}/artifacts/out.txt",
                "size": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
            }
        ],
        "created_at": "2026-11-22T21:00:00Z",
    }
    object_reader.objects[
        f"s3://tidal-artifacts/tenants/10086/{task.id}/artifacts/out.txt"
    ] = body
    object_reader.objects[
        f"s3://tidal-artifacts/tenants/10086/{task.id}/artifacts/manifest.json"
    ] = json.dumps(manifest).encode()
    rec, task_repo, recorder, _meta = _reconciler(
        fake_k8s, object_reader, fixed_now
    )
    task_repo.tasks[task.id] = task
    fake_k8s.pods = [pod_dict(0)]
    outcome = await rec.on_job_event("MODIFIED", job_complete())
    assert outcome.task.state is TaskState.SUCCEEDED
    assert [event.to_state for event in recorder.events] == [
        TaskState.RUNNING,
        TaskState.SUCCEEDED,
    ]
    assert outcome.task.attempts == 2  # resync ADMITTED->RUNNING consumed an attempt


async def test_sandbox_unavailable_requeues_not_failed(
    fake_k8s, object_reader, fixed_now, task, tenant
) -> None:
    fake_k8s.runtimeclass_present = False
    rec, task_repo, recorder, _meta = _reconciler(
        fake_k8s, object_reader, fixed_now
    )
    admitted = task.model_copy(update={"state": TaskState.ADMITTED})
    task_repo.tasks[admitted.id] = admitted
    result = await rec.launch_task(admitted, tenant)
    assert result.task.state is TaskState.QUEUED
    assert "sandbox_unavailable" in recorder.events[-1].reason
    assert fake_k8s.applied == []