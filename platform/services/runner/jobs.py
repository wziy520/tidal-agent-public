"""Internal job-control service: scheduler <-> runner ``JobLauncher`` boundary.

The scheduler speaks the three contract commands (launch/cancel/signal_drain)
over HTTP.  This module owns the glue that turns those commands into
Kubernetes operations while keeping the "already gone" semantics explicit:
a cancel/drain for a job the runner has never recorded is *confirmed* gone
rather than reported as a transient 404.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from services.runner.models import RunMetadata
from tidal.errors import NotFound
from tidal.models import Task, Tenant

CANCEL_ALREADY_GONE = "already_gone"


class LauncherLike(Protocol):
    async def launch(self, task: Task, tenant: Tenant) -> str: ...

    async def cancel(self, job_name: str) -> None: ...

    async def signal_drain(self, job_name: str) -> None: ...


class MetaRepoLike(Protocol):
    async def get(self, task_id: str) -> RunMetadata | None: ...

    async def by_job_name(self, job_name: str) -> RunMetadata | None: ...


@dataclass(frozen=True)
class JobAction:
    """Result of a cancel/drain command."""

    job_name: str
    already_gone: bool = False


class JobControlService:
    """Scheduler-facing facade over :class:`KubernetesJobLauncher`."""

    def __init__(self, launcher: LauncherLike, meta_repo: MetaRepoLike) -> None:
        self._launcher = launcher
        self._meta = meta_repo

    async def launch(self, task: Task, tenant: Tenant) -> str:
        if task.tenant_id != tenant.id:
            raise NotFound("task and tenant do not match")
        return await self._launcher.launch(task, tenant)

    async def binding(self, job_name: str) -> tuple[str, str] | None:
        """Return ``(task_id, tenant_id)`` recorded for ``job_name``."""

        meta = await self._meta.by_job_name(job_name)
        if meta is None:
            return None
        return meta.task_id, meta.tenant_id

    async def tenant_for_task(self, task_id: str) -> str | None:
        meta = await self._meta.get(task_id)
        return None if meta is None else meta.tenant_id

    async def cancel(self, job_name: str) -> JobAction:
        if await self._meta.by_job_name(job_name) is None:
            return JobAction(job_name, already_gone=True)
        try:
            await self._launcher.cancel(job_name)
        except NotFound:
            # The job was deleted between the metadata lookup and the API call:
            # the desired end state is reached, so report it as gone.
            return JobAction(job_name, already_gone=True)
        return JobAction(job_name)

    async def drain(self, job_name: str) -> JobAction:
        if await self._meta.by_job_name(job_name) is None:
            return JobAction(job_name, already_gone=True)
        try:
            await self._launcher.signal_drain(job_name)
        except NotFound:
            return JobAction(job_name, already_gone=True)
        return JobAction(job_name)