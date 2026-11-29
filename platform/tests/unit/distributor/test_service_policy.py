"""Distributor PEP: a policy deny stops dispatch before the executor runs."""

from __future__ import annotations

import pytest

from services.distributor.authz_gate import DistributionPolicyGate
from services.distributor.service import DistributorService
from services.policy.client import PolicyClient
from tests.conftest import FIXED_NOW
from tidal.adapters.memory import MemoryTaskRepo
from tidal.authz import Decision, Operations, PolicyDeniedError
from tidal.models import Task, TaskType
from tidal.statemachine import TaskState


class DenyDistribution:
    def __init__(self) -> None:
        self.calls = 0

    async def decide(self, request) -> Decision:  # noqa: ANN001
        self.calls += 1
        assert request.operation == Operations.DISTRIBUTION_DISPATCH
        return Decision(
            allowed=False,
            policy_id="test.hard",
            reason="export_control_denied",
            hard_deny=True,
        )


class RecordingExecutor:
    def __init__(self) -> None:
        self.calls = 0

    async def distribute_task(self, task_id: str):  # noqa: ANN201
        self.calls += 1
        return []


def _task() -> Task:
    return Task(
        id="t" * 32,
        tenant_id="tenant-1",
        owner_uid="u-1",
        task_type=TaskType.CODE_DEV,
        title="distribute",
        params={"distribution": [{"kind": "console"}]},
        state=TaskState.SUCCEEDED,
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
    )


async def test_policy_deny_blocks_distribution_before_executor() -> None:
    tasks = MemoryTaskRepo()
    task = _task()
    await tasks.save(task)
    engine = DenyDistribution()
    executor = RecordingExecutor()
    service = DistributorService(
        planner=object(),  # type: ignore[arg-type]
        executor=executor,  # type: ignore[arg-type]
        tasks=tasks,
        store=object(),  # type: ignore[arg-type]
        policy_gate=DistributionPolicyGate(
            PolicyClient(engine, mode="enforce", cache_ttl_s=0)
        ),
    )
    with pytest.raises(PolicyDeniedError) as denied:
        await service.distribute(task.id)
    assert denied.value.code == "export_control_denied"
    assert engine.calls == 1
    assert executor.calls == 0