"""End-to-end negative and recovery branches."""

from __future__ import annotations

from datetime import timedelta

from services.scheduler.window_state import WindowPhase
from services.wiring.memory_stack import (
    build_memory_stack,
    fail_closed_values,
    make_memory_settings,
)
from tests.e2e.conftest import (
    admit,
    auth_headers,
    client_for,
    login,
    submit,
    submit_queued,
)
from tidal.statemachine import TaskState

WEEKDAY_NOON = "2026-11-20T12:00:00+08:00"


async def test_window_closed_rejects_admission() -> None:
    from datetime import datetime

    stack = build_memory_stack(now=datetime.fromisoformat(WEEKDAY_NOON))
    async with client_for(stack.apiserver) as api:
        token, _tenant = await login(api)
        task_id = await submit_queued(api, token)
        await stack.run_watchdog()
        reports = [await stack.run_scheduler() for _ in range(3)]
        assert reports[-1].phase is WindowPhase.CLOSED
        assert reports[-1].dispatched == ()
        assert stack.launcher.launch_count(task_id) == 0
        task = await stack.task_repo.get(task_id)
        assert task is not None and task.state is TaskState.QUEUED


async def test_missing_gate_fails_closed(stack) -> None:
    async with client_for(stack.apiserver) as api:
        token, _tenant = await login(api)
        task_id = await submit_queued(api, token)
        reports = [await stack.run_scheduler() for _ in range(3)]
        assert reports[-1].stale is True
        assert reports[-1].dispatched == ()
        assert stack.launcher.launch_count(task_id) == 0


async def test_headroom_below_theta_start_fails_closed() -> None:
    stack = build_memory_stack(watchdog_values=fail_closed_values())
    async with client_for(stack.apiserver) as api:
        token, _tenant = await login(api)
        task_id = await submit_queued(api, token)
        for _ in range(3):
            snapshot = await stack.run_watchdog()
            await stack.run_scheduler()
        assert snapshot.headroom == 0.0
        assert snapshot.admittable is False
        assert stack.launcher.launch_count(task_id) == 0
        task = await stack.task_repo.get(task_id)
        assert task is not None and task.state is TaskState.QUEUED


async def test_hard_quota_returns_429() -> None:
    stack = build_memory_stack(
        settings=make_memory_settings(max_queue_depth_per_tenant=1)
    )
    async with client_for(stack.apiserver) as api:
        token, _tenant = await login(api)
        first = await submit(api, token, idempotency_key="quota-first-0001")
        assert first.status_code == 201, first.text
        second = await submit(api, token, idempotency_key="quota-second-0002")
        assert second.status_code == 429, second.text
        assert second.json()["error"]["code"] == "QUOTA_EXCEEDED"
        assert await stack.audit.verify_chain() is True
        entries, _ = await stack.audit.query(None, 1, 100)
        assert "quota.rejected" in {entry.action for entry in entries}


async def test_cancel_queued_task_is_never_dispatched(stack) -> None:
    async with client_for(stack.apiserver) as api:
        token, _tenant = await login(api)
        task_id = await submit_queued(api, token, idempotency_key="cancel-000001")
        cancelled = await api.post(
            f"/api/v1/tasks/{task_id}/cancel",
            json={"reason": "no longer needed"},
            headers=auth_headers(token),
        )
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["data"]["state"] == "CANCELLED"

        await stack.run_watchdog()
        for _ in range(3):
            await stack.run_scheduler()
        assert stack.launcher.launch_count(task_id) == 0
        task = await stack.task_repo.get(task_id)
        assert task is not None and task.state is TaskState.CANCELLED
        depth = await stack.queue.depth()
        assert depth["__global__"] == 0
        transitions = [
            event.to_state for event in stack.events.events if event.task_id == task_id
        ]
        assert transitions == [TaskState.QUEUED, TaskState.CANCELLED]
        assert await stack.audit.verify_chain() is True


async def test_deadline_expiry(stack) -> None:
    async with client_for(stack.apiserver) as api:
        token, _tenant = await login(api)
        deadline = (stack.clock.now() + timedelta(seconds=600)).isoformat()
        task_id = await submit_queued(
            api, token, idempotency_key="expire-000001", deadline=deadline
        )
        stack.clock.advance(seconds=601)
        await stack.run_watchdog()
        await stack.run_scheduler()
        task = await stack.task_repo.get(task_id)
        assert task is not None and task.state is TaskState.EXPIRED
        assert stack.launcher.launch_count(task_id) == 0
        transitions = [
            event.to_state for event in stack.events.events if event.task_id == task_id
        ]
        assert transitions == [TaskState.QUEUED, TaskState.EXPIRED]


async def test_retryable_failure_is_capped_at_three_attempts(stack) -> None:
    async with client_for(stack.apiserver) as api:
        token, _tenant = await login(api)
        task_id = await submit_queued(api, token, idempotency_key="retry-000001")
        await admit(stack, task_id)

        for attempt in (1, 2, 3):
            outcome = await stack.mark_job_running(task_id)
            assert outcome is not None and outcome.task.attempts == attempt
            outcome = await stack.fail_job(task_id, exit_code=2)
            assert outcome is not None and outcome.plan is not None
            task = await stack.task_repo.get(task_id)
            assert task is not None
            if attempt < 3:
                assert outcome.plan.retry_after_s is not None
                assert task.state is TaskState.QUEUED
                meta = await stack.meta_repo.get(task_id)
                assert meta is not None and meta.retry_after is not None
                stack.clock.advance(seconds=outcome.plan.retry_after_s + 1)
                await admit(stack, task_id)
            else:
                assert task.state is TaskState.FAILED
                assert task.error == "retry_exhausted"

        assert stack.launcher.launch_count(task_id) == 3
        depth = await stack.queue.depth()
        assert depth["__global__"] == 0


async def test_cancel_terminal_task_returns_409(stack) -> None:
    async with client_for(stack.apiserver) as api:
        token, _tenant = await login(api)
        task_id = await submit_queued(api, token, idempotency_key="terminal-0001")
        await admit(stack, task_id)
        running = await stack.mark_job_running(task_id)
        assert running is not None
        await stack.write_manifest(task_id)
        succeeded = await stack.complete_job(task_id, exit_code=0)
        assert succeeded is not None
        task = await stack.task_repo.get(task_id)
        assert task is not None and task.state is TaskState.SUCCEEDED

        response = await api.post(
            f"/api/v1/tasks/{task_id}/cancel",
            json={"reason": "too late"},
            headers=auth_headers(token),
        )
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "INVALID_TRANSITION"