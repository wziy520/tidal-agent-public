"""T08-09: drain sets flags, deletes only Pods, skips unknown tasks."""

from __future__ import annotations

from datetime import timedelta

from services.runner.drain import DrainController
from services.runner.models import RunMetadata
from services.runner.repositories import MemoryRunMetadataRepo
from tests.unit.runner.conftest import FIXED_NOW
from tidal.adapters.memory import RecordingJobLauncher


def _controller(redis, repo, launcher, now=FIXED_NOW):
    return DrainController(
        launcher=launcher,
        repo=repo,
        redis=redis,
        clock=lambda: now,
        ttl_extra_s=60,
    )


async def test_drain_sets_redis_flag_and_signals_job(redis, task) -> None:
    repo = MemoryRunMetadataRepo()
    await repo.save(
        RunMetadata(
            task_id=task.id,
            tenant_id=task.tenant_id,
            job_name="tidal-7f3c9a1b",
            namespace=task.tenant_id and "tidal-u-10086",
            updated_at=FIXED_NOW,
        )
    )
    launcher = RecordingJobLauncher()
    controller = _controller(redis, repo, launcher)
    result = await controller.request_drain(task, "window_closing", 120)
    assert result is not None
    assert result.job_name == "tidal-7f3c9a1b"
    assert redis.ttls[f"draining:{task.id}"] == 180
    assert redis.values[f"draining:{task.id}"] == "window_closing"
    assert launcher.drained == ["tidal-7f3c9a1b"]
    meta = await repo.get(task.id)
    assert meta.drain_reason == "window_closing"
    assert meta.drain_deadline_at == FIXED_NOW + timedelta(seconds=120)


async def test_drain_unknown_task_is_noop(redis, task) -> None:
    launcher = RecordingJobLauncher()
    controller = _controller(redis, MemoryRunMetadataRepo(), launcher)
    assert await controller.request_drain(task, "window_closing", 120) is None
    assert launcher.drained == []
    assert redis.values == {}


async def test_drain_without_job_is_noop(redis, task) -> None:
    repo = MemoryRunMetadataRepo()
    await repo.save(
        RunMetadata(task_id=task.id, tenant_id=task.tenant_id, updated_at=FIXED_NOW)
    )
    launcher = RecordingJobLauncher()
    assert await _controller(redis, repo, launcher).request_drain(
        task, "window_closing", 120
    ) is None
    assert launcher.drained == []


async def test_sweep_reports_overdue_drains(redis, task) -> None:
    repo = MemoryRunMetadataRepo()
    await repo.save(
        RunMetadata(
            task_id=task.id,
            tenant_id=task.tenant_id,
            job_name="tidal-7f3c9a1b",
            drain_deadline_at=FIXED_NOW - timedelta(seconds=1),
            updated_at=FIXED_NOW,
        )
    )
    controller = _controller(redis, repo, RecordingJobLauncher())
    assert await controller.sweep() == [task.id]


async def test_sweep_ignores_active_drains(redis, task) -> None:
    repo = MemoryRunMetadataRepo()
    await repo.save(
        RunMetadata(
            task_id=task.id,
            tenant_id=task.tenant_id,
            job_name="tidal-7f3c9a1b",
            drain_deadline_at=FIXED_NOW + timedelta(seconds=30),
            updated_at=FIXED_NOW,
        )
    )
    assert await _controller(redis, repo, RecordingJobLauncher()).sweep() == []