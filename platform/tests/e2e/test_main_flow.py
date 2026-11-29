"""End-to-end main chain: submit -> gate -> admit -> run -> preempt -> resume -> succeed."""

from __future__ import annotations

from services.scheduler.window_state import WindowPhase
from tests.e2e.conftest import (
    auth_headers,
    client_for,
    login,
    submit,
)
from tidal.statemachine import TaskState

EXPECTED_TRANSITIONS = [
    ("DRAFT", "QUEUED"),
    ("QUEUED", "ADMITTED"),
    ("ADMITTED", "RUNNING"),
    ("RUNNING", "CHECKPOINTED"),
    ("CHECKPOINTED", "PREEMPTED"),
    ("PREEMPTED", "QUEUED"),
    ("QUEUED", "ADMITTED"),
    ("ADMITTED", "RUNNING"),
    ("RUNNING", "SUCCEEDED"),
]


async def test_full_lifecycle_with_preemption_and_resume(stack) -> None:
    async with client_for(stack.apiserver) as api:
        token, tenant_id = await login(api)
        first = await submit(
            api, token, idempotency_key="e2e-main-flow-0001"
        )
        assert first.status_code == 201, first.text
        task_id = first.json()["data"]["id"]
        assert first.json()["data"]["state"] == "QUEUED"
        assert first.json()["data"]["queue_position"] == 1

        replay = await submit(api, token, idempotency_key="e2e-main-flow-0001")
        assert replay.status_code == 200
        assert replay.headers["Idempotent-Replayed"] == "true"
        assert replay.json()["data"]["id"] == task_id

        # P1-3: the scheduler trusts the watchdog's composed admittable flag,
        # so the first watchdog sample of a fresh stack cannot admit yet (it
        # has not observed the scheduler-published window state).  The real
        # loops converge within one watchdog interval; drive both phases.
        reports = []
        snapshot = None
        for _ in range(3):
            snapshot = await stack.run_watchdog()
            reports.append(await stack.run_scheduler())
        assert snapshot is not None
        assert snapshot.headroom >= stack.settings.theta_start
        assert reports[-1].phase is WindowPhase.OPEN
        assert any(report.dispatched == (task_id,) for report in reports)

        task = await stack.task_repo.get(task_id)
        assert task is not None and task.state is TaskState.ADMITTED
        assert stack.launcher.launch_count(task_id) == 1

        outcome = await stack.mark_job_running(task_id)
        assert outcome is not None and outcome.task.state is TaskState.RUNNING
        assert outcome.task.attempts == 1

        runner_token = await stack.issue_runner_token(task_id)
        async with client_for(stack.runner_app) as runner:
            heartbeat = await runner.post(
                "/internal/v1/heartbeat",
                json={
                    "task_id": task_id,
                    "step": 3,
                    "checkpoint_step": 3,
                    "tokens_used": 1234,
                    "cpu_seconds": 42.5,
                    "ts": stack.clock.now().isoformat(),
                },
                headers=auth_headers(runner_token),
            )
        assert heartbeat.status_code == 200, heartbeat.text
        meta = await stack.meta_repo.get(task_id)
        assert meta is not None and meta.last_step == 3

        await stack.set_checkpoint(task_id, step=3)
        outcome = await stack.fail_job(task_id, exit_code=75)
        assert outcome is not None and outcome.plan is not None
        assert outcome.plan.counts_preemption is True
        assert [event.to_state for event in outcome.events] == [
            TaskState.CHECKPOINTED,
            TaskState.PREEMPTED,
            TaskState.QUEUED,
        ]

        task = await stack.task_repo.get(task_id)
        assert task is not None and task.state is TaskState.QUEUED
        assert task.checkpoint_step == 3
        assert task.checkpoint_uri is not None
        assert task.checkpoint_uri.endswith("/checkpoints/3")
        assert await stack.queue.position(task_id) == 1

        await stack.run_watchdog()
        report = await stack.run_scheduler()
        assert report.dispatched == (task_id,)
        assert stack.launcher.launch_count(task_id) == 2

        outcome = await stack.mark_job_running(task_id)
        assert outcome is not None and outcome.task.attempts == 2

        await stack.write_manifest(task_id)
        outcome = await stack.complete_job(task_id, exit_code=0)
        assert outcome is not None
        task = await stack.task_repo.get(task_id)
        assert task is not None and task.state is TaskState.SUCCEEDED
        assert task.result_uri is not None
        assert task.result_uri.endswith("/artifacts/manifest.json")
        assert task.checkpoint_step == 3
        assert task.finished_at is not None

        await stack.apply_usage_event(task_id, tokens=1234, cpu_seconds=42.5)
        task = await stack.task_repo.get(task_id)
        assert task.tokens_used == 1234
        assert task.cpu_seconds == 42.5

        assert await stack.audit.verify_chain() is True
        entries, _ = await stack.audit.query(tenant_id, 1, 100)
        actions = {entry.action for entry in entries}
        assert {"auth.login", "tenant.provisioned", "task.submitted"} <= actions

        transitions = [
            (event.from_state.value, event.to_state.value)
            for event in stack.events.events
            if event.task_id == task_id
        ]
        assert transitions == EXPECTED_TRANSITIONS

        depth = await stack.queue.depth()
        assert depth["__global__"] == 0

        final = await api.get(f"/api/v1/tasks/{task_id}", headers=auth_headers(token))
        assert final.status_code == 200
        assert final.json()["data"]["state"] == "SUCCEEDED"
        assert final.json()["data"]["attempts"] == 2

        audit = await api.get("/api/v1/audit", headers=auth_headers(token))
        assert audit.status_code == 200
        assert audit.json()["meta"]["total"] >= 3


async def test_usage_report_after_gateway_metering(stack) -> None:
    async with client_for(stack.apiserver) as api:
        token, tenant_id = await login(api)

        async with client_for(stack.modelgateway_app) as gateway:
            response = await gateway.post(
                "/v1/chat/completions",
                json={
                    "model": stack.gateway_settings.default_endpoint,
                    "messages": [{"role": "user", "content": "hello tidal"}],
                },
                headers={
                    "Authorization": f"Bearer {stack.issue_gateway_token(tenant_id)}",
                    "X-Tidal-Tenant": tenant_id,
                },
            )
        assert response.status_code == 200, response.text
        assert response.json()["usage"]["total_tokens"] > 0

        report = await api.get("/api/v1/usage/daily", headers=auth_headers(token))
        assert report.status_code == 200
        rows = report.json()["data"]
        today = stack.clock.now().date().isoformat()
        row = next(
            item
            for item in rows
            if item["tenant_id"] == tenant_id and item["date"] == today
        )
        assert row["tokens_in"] > 0