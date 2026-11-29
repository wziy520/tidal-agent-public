"""Shared task read helpers."""

from __future__ import annotations

from services.apiserver.repository.protocols import RepoBundle
from tidal.models import Task
from tidal.statemachine import TaskState

_PAGE_CHUNK = 1000


async def fetch_all_tasks(
    repos: RepoBundle, tenant_id: str | None, state: TaskState | None = None
) -> list[Task]:
    """Read every matching task through the paged repository port."""

    tasks: list[Task] = []
    page = 1
    while True:
        batch, total = await repos.tasks.list(tenant_id, state, page, _PAGE_CHUNK)
        tasks.extend(batch)
        if len(tasks) >= total or not batch:
            return tasks
        page += 1