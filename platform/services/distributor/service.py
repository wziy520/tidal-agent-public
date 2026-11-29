"""Distributor service facade used by the internal HTTP API."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from services.distributor.executor import DistributionExecutor
from services.distributor.fairness import (
    FairDistributionRunner,
    FairnessConfig,
    FairRunReport,
)
from services.distributor.planner import DistributionPlanner
from services.distributor.store import DistributionStore
from services.policy.subjects import resolve_subject
from tidal.authz import PolicyDeniedError
from tidal.distribution import (
    DistributionRecord,
    DistributionTarget,
    distribution_targets_from_params,
)
from tidal.errors import NotFound
from tidal.org import DataLevel, PrincipalAttributes
from tidal.ports import TaskRepo

SubjectResolver = Callable[[str], Awaitable[PrincipalAttributes]]


class DistributorService:
    def __init__(
        self,
        planner: DistributionPlanner,
        executor: DistributionExecutor,
        tasks: TaskRepo,
        store: DistributionStore,
        *,
        policy_gate: Any | None = None,
        subject_resolver: SubjectResolver | None = None,
        directory: Any | None = None,
        clock: Callable[[], datetime] | None = None,
        fairness: FairnessConfig | None = None,
        owner_weights: dict[str, float] | None = None,
        readiness_checks: list[Callable[[], Awaitable[bool]]] | None = None,
    ) -> None:
        self._planner = planner
        self._executor = executor
        self._tasks = tasks
        self._store = store
        self._gate = policy_gate
        self._subject_resolver = subject_resolver
        self._directory = directory
        self._clock = clock or (lambda: datetime.now(UTC))
        self._fairness = fairness or FairnessConfig()
        self._owner_weights = dict(owner_weights or {})
        self._readiness_checks = tuple(readiness_checks or ())

    async def distribute(self, task_id: str) -> list[DistributionRecord]:
        await self._authorise_dispatch(task_id)
        return await self._executor.distribute_task(task_id)

    async def distribute_many(self, task_ids: list[str]) -> FairRunReport:
        """Plan every terminal task, then execute owner-fair round-robin."""

        items: list[tuple[str, str]] = []
        for task_id in task_ids:
            await self._authorise_dispatch(task_id)
            task = await self._tasks.get(task_id)
            if task is None:
                raise NotFound(f"task not found: {task_id}")
            records = await self._planner.plan(task)
            items.extend((task.owner_uid, record.id) for record in records)
        runner = FairDistributionRunner(
            self._executor,
            config=self._fairness,
            weights=self._owner_weights,
            clock=self._clock,
        )
        return await runner.run(items, now=self._clock())

    async def _authorise_dispatch(self, task_id: str) -> None:
        if self._gate is None:
            return
        task = await self._tasks.get(task_id)
        if task is None:
            raise NotFound("task not found")
        subject = await self._resolve_subject(task.owner_uid)
        params = task.params if isinstance(task.params, dict) else {}
        data_level = _data_level(params, getattr(task, "data_level", None))
        export_controlled = bool(params.get("export_controlled", False))
        project = params.get("project_id") or getattr(task, "project_id", None)
        for target in distribution_targets_from_params(params):
            decision = await self._gate.check(
                subject=subject,
                destination=_destination(target),
                data_level=data_level,
                project=project,
                export_controlled=export_controlled,
                zone=getattr(task, "zone", None),
                now=self._clock(),
            )
            if not decision.allowed:
                raise PolicyDeniedError(decision)

    async def _resolve_subject(self, uid: str) -> PrincipalAttributes:
        if self._subject_resolver is not None:
            return await self._subject_resolver(uid)
        return await resolve_subject(uid, directory=self._directory, now=self._clock())

    async def retry(self, record_id: str) -> DistributionRecord:
        # Retries must pass the same ABAC gate as the first attempt: policies
        # may have tightened or credentials/org membership changed since.
        record = await self._store.get(record_id)
        if record is not None:
            await self._authorise_dispatch(record.task_id)
        return await self._executor.execute(record_id)

    async def records(self, task_id: str) -> list[DistributionRecord]:
        task = await self._tasks.get(task_id)
        if task is None:
            raise NotFound("task not found")
        return await self._store.list_by_task(task_id)

    async def ready(self) -> bool:
        for check in self._readiness_checks:
            try:
                if not await check():
                    return False
            except Exception:  # noqa: BLE001 - a failing probe means not ready
                return False
        return True


def _data_level(params: dict[str, Any], declared: Any) -> DataLevel:
    candidate = params.get("data_level") or declared
    try:
        return DataLevel(str(candidate).upper()) if candidate else DataLevel.L2
    except ValueError:
        return DataLevel.L2


def _destination(target: DistributionTarget) -> str:
    if target.kind == "git_push":
        return f"git:{target.host}/{target.repo}"
    if target.kind == "file_sync":
        return f"file:{target.host or ''}{target.path_prefix or ''}"
    if target.kind == "webhook":
        return f"webhook:{urlsplit(target.webhook_url or '').hostname or ''}"
    return "console"


__all__ = ["DistributorService"]