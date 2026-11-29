"""E7a: isolation audit metadata is written on every distribution attempt."""

from __future__ import annotations

import pytest

from tests.unit.distributor.conftest import Stack
from tidal.distribution import CredentialPurpose, DistributionTarget


@pytest.fixture
def stack() -> Stack:
    return Stack()


def _git_target() -> DistributionTarget:
    return DistributionTarget(
        kind="git_push", host="git.example.com", repo="org/repo", branch="feature/x"
    )


async def test_delivered_audit_carries_credential_and_owner_binding(stack: Stack) -> None:
    target = _git_target()
    task = await stack.add_task(
        params={"distribution": [target.model_dump(mode="json")]}
    )
    await stack.register_credential(CredentialPurpose.GIT_PUSH)
    record = (await stack.planner.plan(task))[0]
    await stack.executor.execute(record.id)
    entries, _ = await stack.audit.query(None, 1, 100)
    delivered = [e for e in entries if e.action == "distribution.delivered"]
    assert delivered
    payload = delivered[-1].payload
    assert payload["owner_uid"] == task.owner_uid
    assert payload["credential_id"]
    assert payload["host"] == "git.example.com"
    assert payload["scope"]["repo"] == "org/repo"
    assert payload["owner_bind_verified"] is True


async def test_owner_mismatch_audit_flags_binding_failure(stack: Stack) -> None:
    target = _git_target()
    task = await stack.add_task(
        params={"distribution": [target.model_dump(mode="json")]}
    )
    await stack.register_credential(CredentialPurpose.GIT_PUSH)
    record = (await stack.planner.plan(task))[0]
    tampered = record.model_copy(update={"owner_uid": "other-owner"})
    await stack.store.save(tampered)
    result = await stack.executor.execute(record.id)
    assert result.state == "failed"
    entries, _ = await stack.audit.query(None, 1, 100)
    failed = [e for e in entries if e.action == "distribution.failed"]
    assert failed
    assert failed[-1].payload["owner_bind_verified"] is False