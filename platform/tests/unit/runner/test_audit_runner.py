"""Regression tests for runner audit fixes (P0-3/P1-1..P1-6/P2-*)."""

from __future__ import annotations

import contextlib
from datetime import timedelta

from services.runner.heartbeat import HeartbeatService
from services.runner.informer import JobInformer
from services.runner.launcher import KubernetesJobLauncher
from services.runner.models import HeartbeatIn, RunMetadata
from services.runner.reconciler import TaskReconciler
from services.runner.renders.context import RenderConfig, RenderInput
from services.runner.renders.job import render_job
from services.runner.repositories import MemoryRunMetadataRepo
from services.runner.sandbox import SandboxPreflight, classify_trust
from services.runner.workflow_engine import CheckpointStoreAdapter
from tests.conftest import FIXED_NOW, make_task, make_tenant
from tests.unit.runner.conftest import (
    IMAGE,
    TASK_ID,
    job_active,
    job_complete,
    job_failed,
    pod_dict,
)
from tests.unit.runner.test_reconciler import _reconciler
from tidal.errors import UpstreamError
from tidal.models import TaskType
from tidal.statemachine import TaskState
from tidal.workflow import StepDef, StepType, WorkflowDef


class CollectingPublisher:
    def __init__(self) -> None:
        self.usage: list[tuple[str, int, float]] = []

    async def __call__(self, task_id, tokens, cpu_seconds, ts):  # noqa: ANN001
        self.usage.append((task_id, tokens, cpu_seconds))


def _meta(task_id: str = TASK_ID, **overrides) -> RunMetadata:
    data = {"task_id": task_id, "tenant_id": "10086", "updated_at": FIXED_NOW}
    data.update(overrides)
    return RunMetadata(**data)


def _hb(**overrides) -> HeartbeatIn:
    data = {
        "task_id": TASK_ID,
        "step": 3,
        "checkpoint_step": 2,
        "tokens_used": 100,
        "cpu_seconds": 5.0,
        "ts": FIXED_NOW,
    }
    data.update(overrides)
    return HeartbeatIn(**data)


# --- P1-1: checkpoint persistence -----------------------------------------


async def test_heartbeat_persists_checkpoint_uri_and_step(redis, fixed_now) -> None:
    repo = MemoryRunMetadataRepo()
    await repo.save(_meta())
    service = HeartbeatService(
        redis,
        repo,
        clock=lambda: fixed_now,
        checkpoint_uri_for=lambda task_id, step: (
            f"s3://tidal-artifacts/checkpoints/{task_id}/{step:08d}.bin"
        ),
    )
    await service.record(_hb(), tenant_id="10086")
    meta = await repo.get(TASK_ID)
    assert meta.checkpoint_step == 2
    assert meta.checkpoint_uri == (
        f"s3://tidal-artifacts/checkpoints/{TASK_ID}/00000002.bin"
    )


async def test_exit75_without_uri_but_with_step_requeues(
    fake_k8s, object_reader, fixed_now
) -> None:
    task = make_task(
        id=TASK_ID,
        tenant_id="10086",
        state=TaskState.RUNNING,
        attempts=1,
        started_at=FIXED_NOW,
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
        checkpoint_step=2,
    )
    rec, task_repo, _recorder, _meta_repo = _reconciler(
        fake_k8s, object_reader, fixed_now
    )
    task_repo.tasks[task.id] = task
    fake_k8s.pods = [pod_dict(75)]
    outcome = await rec.on_job_event("MODIFIED", job_failed())
    assert outcome.plan is not None
    assert outcome.plan.chain[-1] is TaskState.QUEUED
    assert outcome.task.state is TaskState.QUEUED


# --- P2-4: server-clock heartbeat throttle --------------------------------


async def test_heartbeat_throttles_on_server_clock_not_client_ts(redis) -> None:
    clock = {"now": FIXED_NOW}
    repo = MemoryRunMetadataRepo()
    await repo.save(_meta())
    service = HeartbeatService(
        redis, repo, clock=lambda: clock["now"], write_interval_s=30
    )
    await service.record(_hb(), tenant_id="10086")
    assert repo.heartbeat_writes == 1

    clock["now"] = FIXED_NOW + timedelta(seconds=31)
    # A forged future client timestamp is clamped and does not freeze writes.
    await service.record(
        _hb(ts=FIXED_NOW + timedelta(hours=2), step=4), tenant_id="10086"
    )
    meta = await repo.get(TASK_ID)
    assert repo.heartbeat_writes == 2
    assert meta.last_step == 4
    assert meta.last_heartbeat_at == clock["now"]


async def test_heartbeat_publishes_usage_deltas(redis) -> None:
    clock = {"now": FIXED_NOW}
    repo = MemoryRunMetadataRepo()
    await repo.save(_meta())
    publisher = CollectingPublisher()
    service = HeartbeatService(
        redis,
        repo,
        clock=lambda: clock["now"],
        write_interval_s=30,
        usage_publisher=publisher,
    )
    await service.record(_hb(tokens_used=100, cpu_seconds=5.0), tenant_id="10086")
    clock["now"] = FIXED_NOW + timedelta(seconds=31)
    await service.record(
        _hb(tokens_used=150, cpu_seconds=9.0, step=4), tenant_id="10086"
    )
    assert publisher.usage == [(TASK_ID, 100, 5.0), (TASK_ID, 50, 4.0)]


# --- P2-2/P2-8/P1-6: reconciler idempotency and attempt lifecycle ----------


async def test_duplicate_terminal_event_is_idempotent(
    fake_k8s, object_reader, fixed_now
) -> None:
    task = make_task(
        id=TASK_ID,
        tenant_id="10086",
        state=TaskState.SUCCEEDED,
        attempts=1,
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
    )
    rec, task_repo, recorder, _meta_repo = _reconciler(
        fake_k8s, object_reader, fixed_now
    )
    task_repo.tasks[task.id] = task
    fake_k8s.pods = [pod_dict(0)]
    outcome = await rec.on_job_event("MODIFIED", job_complete())
    assert outcome is not None
    assert outcome.task.state is TaskState.SUCCEEDED
    assert task_repo.saves == []
    assert recorder.events == []


async def test_late_event_skips_states_already_reached(
    fake_k8s, object_reader, fixed_now
) -> None:
    task = make_task(
        id=TASK_ID,
        tenant_id="10086",
        state=TaskState.CHECKPOINTED,
        attempts=1,
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
    )
    meta_repo = MemoryRunMetadataRepo()
    await meta_repo.save(
        _meta(checkpoint_uri=f"s3://b/checkpoints/{TASK_ID}/00000001.bin", checkpoint_step=1)
    )
    rec, task_repo, _recorder, _meta_repo = _reconciler(
        fake_k8s, object_reader, fixed_now, meta_repo=meta_repo
    )
    task_repo.tasks[task.id] = task
    fake_k8s.pods = [pod_dict(75)]
    outcome = await rec.on_job_event("MODIFIED", job_failed())
    assert outcome is not None
    assert outcome.task.state is TaskState.QUEUED


async def test_resync_counts_the_incremented_attempt(
    fake_k8s, object_reader, fixed_now
) -> None:
    task = make_task(
        id=TASK_ID,
        tenant_id="10086",
        state=TaskState.ADMITTED,
        attempts=0,
        max_attempts=1,
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
    )
    rec, task_repo, _recorder, _meta_repo = _reconciler(
        fake_k8s, object_reader, fixed_now
    )
    task_repo.tasks[task.id] = task
    fake_k8s.pods = [pod_dict(2)]
    outcome = await rec.on_job_event("MODIFIED", job_failed())
    assert outcome is not None and outcome.plan is not None
    assert outcome.plan.chain == (TaskState.FAILED,)
    assert outcome.plan.error == "retry_exhausted"


async def test_attempt_hook_releases_on_retry_not_only_terminal(
    fake_k8s, object_reader, fixed_now
) -> None:
    task = make_task(
        id=TASK_ID,
        tenant_id="10086",
        state=TaskState.RUNNING,
        attempts=1,
        max_attempts=3,
        started_at=FIXED_NOW,
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
    )
    rec, task_repo, _recorder, _meta_repo = _reconciler(
        fake_k8s, object_reader, fixed_now
    )
    attempts: list[str] = []
    terminal: list[str] = []

    async def attempt_hook(updated):
        attempts.append(str(updated.state))

    async def terminal_hook(updated):
        terminal.append(str(updated.state))

    rec._attempt_hook = attempt_hook
    rec._terminal_hook = terminal_hook
    task_repo.tasks[task.id] = task
    fake_k8s.pods = [pod_dict(2)]
    outcome = await rec.on_job_event("MODIFIED", job_failed())
    assert outcome is not None
    assert outcome.task.state is TaskState.QUEUED
    assert attempts == ["TaskState.QUEUED"]
    assert terminal == []


# --- P1-5: workflow engine seam -------------------------------------------


async def test_running_event_invokes_workflow_runner(
    fake_k8s, object_reader, fixed_now, task
) -> None:
    rec, task_repo, _recorder, _meta_repo = _reconciler(
        fake_k8s, object_reader, fixed_now
    )
    calls: list[TaskState] = []

    class Runner:
        async def on_admitted(self, running_task):
            calls.append(running_task.state)

    rec._workflow_runner = Runner()
    admitted = task.model_copy(update={"state": TaskState.ADMITTED})
    task_repo.tasks[admitted.id] = admitted
    outcome = await rec.on_job_event("MODIFIED", job_active())
    assert outcome is not None and outcome.task.state is TaskState.RUNNING
    assert calls == [TaskState.RUNNING]


# --- P2-5 / P1-6: launcher metadata and namespace release -----------------


async def test_relaunch_preserves_preemption_budget(fake_k8s, fixed_now) -> None:
    meta_repo = MemoryRunMetadataRepo()
    await meta_repo.save(_meta(preemptions=4))
    launcher = KubernetesJobLauncher(
        gateway=fake_k8s,
        repo=meta_repo,
        render_cfg=RenderConfig(image=IMAGE),
        sandbox=SandboxPreflight(fake_k8s),
        clock=lambda: fixed_now,
        namespace_for=lambda tenant: tenant.namespace,
    )
    task = make_task(
        id=TASK_ID,
        tenant_id="10086",
        state=TaskState.ADMITTED,
        attempts=2,
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
    )
    await launcher.launch(task, make_tenant(id="10086", namespace="tidal-u-10086"))
    meta = await meta_repo.get(TASK_ID)
    assert meta is not None
    assert meta.preemptions == 4
    assert meta.attempt == 3


async def test_launch_apply_failure_releases_namespace(fake_k8s, fixed_now) -> None:
    class Pool:
        def __init__(self) -> None:
            self.released: list[str] = []

        async def acquire_for(self, task, tenant):
            return tenant.namespace

        async def release_task(self, task_id):
            self.released.append(task_id)

    pool = Pool()
    launcher = KubernetesJobLauncher(
        gateway=fake_k8s,
        repo=MemoryRunMetadataRepo(),
        render_cfg=RenderConfig(image=IMAGE),
        sandbox=SandboxPreflight(fake_k8s),
        clock=lambda: fixed_now,
        namespace_for=lambda tenant: tenant.namespace,
        namespace_pool=pool,
    )
    fake_k8s.applied_errors["Job"] = RuntimeError("admission webhook down")
    task = make_task(
        id=TASK_ID,
        tenant_id="10086",
        state=TaskState.ADMITTED,
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
    )
    with contextlib.suppress(RuntimeError):
        await launcher.launch(
            task, make_tenant(id="10086", namespace="tidal-u-10086")
        )
    assert pool.released == [TASK_ID]


# --- P1-4: informer self-healing ------------------------------------------


async def test_informer_recovers_from_non_upstream_errors(fake_k8s) -> None:
    calls: list[str] = []

    class Handler:
        async def on_job_event(self, event_type, job):
            calls.append(event_type)

    fake_k8s.stream_script = [RuntimeError("Forbidden"), {"type": "MODIFIED", "object": job_active()}]
    informer = JobInformer(fake_k8s, Handler(), backoff_base_s=0.0)
    await informer.run(max_events=1)
    assert calls == ["MODIFIED"]
    assert len(fake_k8s.watch_calls) == 2


async def test_informer_resets_stale_resource_version(fake_k8s) -> None:
    class Handler:
        async def on_job_event(self, event_type, job):
            return None

    event = {"type": "MODIFIED", "object": job_active()}
    event["object"]["metadata"]["resourceVersion"] = "42"
    fake_k8s.stream_script = [
        event,
        UpstreamError("410 resource version too old"),
        {"type": "MODIFIED", "object": job_active()},
    ]
    informer = JobInformer(fake_k8s, Handler(), backoff_base_s=0.0)
    await informer.run(max_events=2)
    assert fake_k8s.watch_calls[1] is None


# --- P2-11: workflow checkpoints (two-stage, tenant-scoped, sha) ----------


class ArtifactStore:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def put_artifact(self, tenant_id, task_id, name, blob):  # noqa: ANN001
        key = f"{tenant_id}/{task_id}/{name}"
        self.objects[key] = blob
        return f"s3://bucket/{key}"

    async def get(self, uri: str) -> bytes:
        return self.objects[uri.removeprefix("s3://bucket/")]


async def test_workflow_checkpoint_two_stage_with_sha_fallback() -> None:
    store = ArtifactStore()
    adapter = CheckpointStoreAdapter(store)
    first = await adapter.save("tenant-1", "task-1", 1, b"one")
    await adapter.save("tenant-1", "task-1", 2, b"two")
    assert first.endswith("tenant-1/task-1/checkpoint-00000001.bin")
    assert "tenant-1/task-1/checkpoint-latest.json" in store.objects
    assert await adapter.load("tenant-1", "task-1", None) == b"two"

    # Corrupt the newest step: restore falls back to the previous checksummed
    # step instead of starting from scratch.
    store.objects["tenant-1/task-1/checkpoint-00000002.bin"] = b"corrupt"
    assert await adapter.load("tenant-1", "task-1", None) == b"one"


# --- P0-3: gVisor for workflows with execution steps ----------------------


def _workflow(*steps: StepDef, clearance: str = "L2") -> WorkflowDef:
    return WorkflowDef(
        id="wf-review",
        title="Review with code_run",
        task_type=TaskType.REVIEW,
        steps=list(steps),
        clearance=clearance,  # type: ignore[arg-type]
    )


def test_workflow_code_run_forces_gvisor_for_review_tasks() -> None:
    workflow = _workflow(StepDef(id="s1", type=StepType.CODE_RUN))
    assert classify_trust(TaskType.REVIEW, {}, workflow=workflow) == "untrusted"
    assert classify_trust(TaskType.DOC, {}, workflow=workflow) == "untrusted"


def test_l3_l4_workflow_forces_gvisor_even_without_code_run() -> None:
    workflow = _workflow(StepDef(id="s1", type=StepType.NOTIFY), clearance="L3")
    assert classify_trust(TaskType.DOC, {}, workflow=workflow) == "untrusted"


def test_readonly_workflow_stays_trusted() -> None:
    workflow = _workflow(StepDef(id="s1", type=StepType.NOTIFY))
    assert classify_trust(TaskType.DOC, {}, workflow=workflow) == "trusted_readonly"


def test_review_with_code_run_job_gets_runtimeclass(fake_k8s, fixed_now) -> None:
    workflow = _workflow(StepDef(id="s1", type=StepType.CODE_RUN))
    task = make_task(
        id=TASK_ID,
        tenant_id="10086",
        task_type=TaskType.REVIEW,
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
    )
    tenant = make_tenant(id="10086", namespace="tidal-u-10086")
    inp = RenderInput(
        task=task,
        tenant=tenant,
        config=RenderConfig(image=IMAGE),
        job_name="tidal-7f3c9a1b",
        now=fixed_now,
        trust_level=classify_trust(task.task_type, task.params, workflow=workflow),
        checkpoint_prefix="s3://tidal-artifacts/tenants/10086/x/checkpoints/",
    )
    job = render_job(inp)
    assert job["spec"]["template"]["spec"]["runtimeClassName"] == "gvisor"
    assert inp.trust.value == "untrusted"


def test_reconciler_accepts_attempt_hook_keyword() -> None:
    # Guard against re-introducing the terminal-only release regression.
    import inspect

    signature = inspect.signature(TaskReconciler.__init__)
    assert "attempt_hook" in signature.parameters
    assert "workflow_runner" in signature.parameters