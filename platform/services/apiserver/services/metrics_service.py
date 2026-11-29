"""Adoption / value / showback metrics (Spec 15 §3).

North-star metrics: adoption rate = adopted / (adopted + rejected) and hours
saved = configurable coefficient estimate calibrated by user feedback.  Every
role is scoped: employees see only their own artifacts, tenant admins their
tenant, platform admins (and auditors) everything unless a tenant is given.
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from services.apiserver.auth.jwt import Principal
from services.apiserver.repository.protocols import RepoBundle
from services.apiserver.schemas.metrics import (
    AdoptionMetrics,
    AdoptionTrendPoint,
    DepartmentShowback,
    ShowbackMetrics,
    ShowbackRow,
    ShowbackTotals,
    ValueByType,
    ValueMetrics,
)
from services.apiserver.services.task_queries import fetch_all_tasks
from services.apiserver.settings import APISettings
from tidal.errors import ForbiddenError, UpstreamError
from tidal.models import (
    DECIDED_REVIEW_STATES,
    FeedbackRecord,
    ReviewItem,
    Task,
    TaskType,
)
from tidal.statemachine import TaskState

PERIOD_PATTERN = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
SHOWBACK_ROLES = frozenset({"tenant-admin", "platform-admin", "auditor"})
GLOBAL_ROLES = frozenset({"platform-admin", "auditor"})


@dataclass(frozen=True)
class _Scope:
    tenant_id: str | None
    owner_uid: str | None


@dataclass(frozen=True)
class _ValueTally:
    coefficient_hours: float = 0.0
    feedback_hours: float = 0.0
    feedback_tasks: int = 0
    by_type: dict[TaskType, tuple[int, float]] | None = None


def _bounds(period: str) -> tuple[datetime, datetime]:
    match = PERIOD_PATTERN.fullmatch(period)
    if match is None:
        raise ValueError("period must be formatted as YYYY-MM")
    year, month = int(match.group(1)), int(match.group(2))
    start = datetime(year, month, 1, tzinfo=UTC)
    last_day = calendar.monthrange(year, month)[1]
    end = datetime(year, month, last_day, 23, 59, 59, 999999, tzinfo=UTC)
    return start, end


def _in_period(ts: datetime, start: datetime, end: datetime) -> bool:
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return start <= ts <= end


def _rate(adopted: int, rejected: int) -> float:
    decided = adopted + rejected
    return round(adopted / decided, 4) if decided else 0.0


def _delivery_rate(adopted: int, delivered: int) -> float:
    """Product decision Q3 north star: approvals / everything delivered."""

    return round(adopted / delivered, 4) if delivered else 0.0


def _avg(values: Iterable[int | float | None]) -> float:
    """Average, defaulting to 0.0 so the console never renders null scores."""

    clean = [float(value) for value in values if value is not None]
    return round(sum(clean) / len(clean), 2) if clean else 0.0


class MetricsService:
    def __init__(self, repos: RepoBundle, settings: APISettings) -> None:
        self._repos = repos
        self._settings = settings

    # -- scoping -----------------------------------------------------------
    def period(self, period: str | None) -> str:
        if period is not None:
            _bounds(period)  # validate eagerly
            return period
        now = self._repos.clock()
        return f"{now.year:04d}-{now.month:02d}"

    def _scope(self, principal: Principal, tenant: str | None) -> _Scope:
        if principal.role in GLOBAL_ROLES:
            return _Scope(tenant_id=tenant, owner_uid=None)
        if tenant is not None and tenant != principal.tenant_id:
            raise ForbiddenError("tenant filter is not allowed for this role")
        if principal.role == "tenant-admin":
            return _Scope(tenant_id=principal.tenant_id, owner_uid=None)
        return _Scope(tenant_id=principal.tenant_id, owner_uid=principal.uid)

    # -- adoption ----------------------------------------------------------
    async def adoption(
        self, *, principal: Principal, period: str | None = None, tenant: str | None = None
    ) -> AdoptionMetrics:
        effective = self.period(period)
        start, end = _bounds(effective)
        scope = self._scope(principal, tenant)
        store = self._repos.review_items
        if store is None:
            raise UpstreamError("review item store is not configured")
        items = [
            item
            for item in await store.list()
            if _matches_scope(item.tenant_id, item.owner_uid, scope)
            and _in_period(_decision_ts(item), start, end)
        ]
        adopted = sum(
            1 for item in items if item.state in {"adopted", "adopted_edited"}
        )
        rejected = sum(1 for item in items if item.state == "rejected")
        pending = sum(1 for item in items if item.state == "pending")
        tasks = await self._tasks(scope)
        delivered_ids = {
            task.id
            for task in tasks
            if task.state is TaskState.SUCCEEDED
            and task.result_uri
            and _in_period(task.created_at, start, end)
        }
        adopted_delivered = sum(
            1
            for item in items
            if item.state in {"adopted", "adopted_edited"}
            and item.task_id in delivered_ids
        )
        return AdoptionMetrics(
            period=effective,
            tenant_id=scope.tenant_id,
            adopted=adopted,
            rejected=rejected,
            pending=pending,
            decided=adopted + rejected,
            adoption_rate=_rate(adopted, rejected),
            delivered=len(delivered_ids),
            delivery_adoption_rate=_delivery_rate(
                adopted_delivered, len(delivered_ids)
            ),
            trend=_trend(items),
        )

    # -- value -------------------------------------------------------------
    async def value(
        self, *, principal: Principal, period: str | None = None, tenant: str | None = None
    ) -> ValueMetrics:
        effective = self.period(period)
        start, end = _bounds(effective)
        scope = self._scope(principal, tenant)
        tasks = await self._tasks(scope)
        in_period = [task for task in tasks if _in_period(task.created_at, start, end)]
        succeeded = [task for task in in_period if task.state is TaskState.SUCCEEDED]
        feedback = await self._feedback_for(tasks)
        tally = self._tally(succeeded, feedback)
        ratings = [
            record.quality_rating
            for task_id, record in feedback.items()
            if task_id in {task.id for task in in_period}
        ]
        usefulness = [
            record.usefulness
            for task_id, record in feedback.items()
            if task_id in {task.id for task in in_period}
        ]
        adopted_ids, _rejected_ids = await self._decision_ids(
            {task.id for task in succeeded}
        )
        adopted_tasks = [task for task in succeeded if task.id in adopted_ids]
        adopted_tally = self._tally(adopted_tasks, feedback)
        by_type = tally.by_type or {}
        hours_saved = round(tally.coefficient_hours + tally.feedback_hours, 2)
        adopted_hours = round(
            adopted_tally.coefficient_hours + adopted_tally.feedback_hours, 2
        )
        return ValueMetrics(
            period=effective,
            tenant_id=scope.tenant_id,
            task_count=len(succeeded),
            succeeded_count=len(succeeded),
            adopted_count=len(adopted_ids),
            coefficient_hours=round(tally.coefficient_hours, 2),
            feedback_hours=round(tally.feedback_hours, 2),
            hours_saved=hours_saved,
            time_saved_hours=hours_saved,
            feedback_tasks=tally.feedback_tasks,
            feedback_count=tally.feedback_tasks,
            adopted_task_count=len(adopted_tasks),
            adopted_hours_saved=adopted_hours,
            candidate_hours_saved=hours_saved,
            quality_avg=_avg(ratings),
            usefulness_avg=_avg(usefulness),
            by_task_type=[
                ValueByType(
                    task_type=task_type,
                    tasks=count,
                    hours_saved=round(hours, 2),
                )
                for task_type, (count, hours) in sorted(
                    by_type.items(), key=lambda pair: pair[0].value
                )
            ],
        )

    # -- showback ----------------------------------------------------------
    async def showback(
        self, *, principal: Principal, period: str | None = None, tenant: str | None = None
    ) -> ShowbackMetrics:
        if principal.role not in SHOWBACK_ROLES:
            raise ForbiddenError("showback requires tenant-admin or above")
        effective = self.period(period)
        start, end = _bounds(effective)
        scope = self._scope(principal, tenant)
        tasks = [
            task
            for task in await self._tasks(scope)
            if _in_period(task.created_at, start, end)
        ]
        feedback = await self._feedback_for(tasks)
        adopted, rejected = await self._decision_ids({task.id for task in tasks})

        groups: dict[tuple[str, str], list[Task]] = {}
        for task in tasks:
            key = (task.tenant_id, task.org_unit_id or "unassigned")
            groups.setdefault(key, []).append(task)

        rows: list[ShowbackRow] = []
        departments: dict[str, dict[str, Any]] = {}
        for (tenant_id, org_unit), group in sorted(groups.items()):
            succeeded = [
                task for task in group if task.state is TaskState.SUCCEEDED
            ]
            tally = self._tally(succeeded, feedback)
            group_adopted = sum(1 for task in group if task.id in adopted)
            group_rejected = sum(1 for task in group if task.id in rejected)
            group_hours = round(
                tally.coefficient_hours + tally.feedback_hours, 2
            )
            group_ratings = [
                feedback[task.id].quality_rating
                for task in group
                if task.id in feedback
            ]
            department = departments.setdefault(
                org_unit,
                {
                    "tenants": set(),
                    "task_count": 0,
                    "adopted": 0,
                    "rejected": 0,
                    "hours": 0.0,
                    "ratings": [],
                },
            )
            department["tenants"].add(tenant_id)
            department["task_count"] += len(group)
            department["adopted"] += group_adopted
            department["rejected"] += group_rejected
            department["hours"] += group_hours
            department["ratings"].extend(group_ratings)
            rows.append(
                ShowbackRow(
                    tenant_id=tenant_id,
                    org_unit_id=org_unit,
                    task_count=len(group),
                    succeeded_count=len(succeeded),
                    tokens=sum(task.tokens_used for task in group),
                    cpu_hours=round(sum(task.cpu_seconds for task in group) / 3600, 2),
                    hours_saved=group_hours,
                    adopted=group_adopted,
                    rejected=group_rejected,
                    adoption_rate=_rate(group_adopted, group_rejected),
                    quality_avg=_avg(group_ratings),
                )
            )
        total_adopted = sum(row.adopted for row in rows)
        total_rejected = sum(row.rejected for row in rows)
        totals = ShowbackTotals(
            task_count=sum(row.task_count for row in rows),
            succeeded_count=sum(row.succeeded_count for row in rows),
            tokens=sum(row.tokens for row in rows),
            cpu_hours=round(sum(row.cpu_hours for row in rows), 2),
            hours_saved=round(sum(row.hours_saved for row in rows), 2),
            adopted=total_adopted,
            rejected=total_rejected,
            adoption_rate=_rate(total_adopted, total_rejected),
            quality_avg=_avg(
                feedback[task.id].quality_rating
                for task in tasks
                if task.id in feedback
            ),
        )
        dept_rows = [
            DepartmentShowback(
                department=name,
                tenant_count=len(data["tenants"]),
                task_count=data["task_count"],
                adopted=data["adopted"],
                adoption_rate=_rate(data["adopted"], data["rejected"]),
                time_saved_hours=round(data["hours"], 2),
                quality_avg=_avg(data["ratings"]),
            )
            for name, data in sorted(
                departments.items(),
                key=lambda pair: (-round(pair[1]["hours"], 2), pair[0]),
            )
        ]
        task_ids = {task.id for task in tasks}
        period_items = [
            item
            for item in await self._review_items()
            if item.task_id in task_ids
            and _matches_scope(item.tenant_id, item.owner_uid, scope)
            and _in_period(_decision_ts(item), start, end)
        ]
        return ShowbackMetrics(
            period=effective,
            departments=dept_rows,
            trend=_trend(period_items),
            rows=rows,
            totals=totals,
        )

    # -- helpers -----------------------------------------------------------
    async def _tasks(self, scope: _Scope) -> list[Task]:
        tasks = await fetch_all_tasks(self._repos, scope.tenant_id, None)
        if scope.owner_uid is not None:
            tasks = [task for task in tasks if task.owner_uid == scope.owner_uid]
        return tasks

    async def _review_items(self) -> list[ReviewItem]:
        store = self._repos.review_items
        return [] if store is None else await store.list()

    async def _feedback_for(
        self, tasks: list[Task]
    ) -> dict[str, FeedbackRecord]:
        store = self._repos.feedback
        if store is None:
            return {}
        task_ids = {task.id for task in tasks}
        latest: dict[str, FeedbackRecord] = {}
        for record in await store.list():
            if record.task_id not in task_ids:
                continue
            current = latest.get(record.task_id)
            if current is None or (record.created_at, record.id) > (
                current.created_at,
                current.id,
            ):
                latest[record.task_id] = record
        return latest

    def _coefficient(self, task_type: TaskType) -> float:
        return float(
            self._settings.value_hours_by_task_type.get(
                task_type.value, self._settings.value_hours_default
            )
        )

    def _tally(
        self, tasks: list[Task], feedback: dict[str, FeedbackRecord]
    ) -> _ValueTally:
        coefficient_hours = 0.0
        feedback_hours = 0.0
        feedback_tasks = 0
        by_type: dict[TaskType, tuple[int, float]] = {}
        for task in tasks:
            coefficient = self._coefficient(task.task_type)
            record = feedback.get(task.id)
            if record is not None and record.time_saved_hours is not None:
                hours = float(record.time_saved_hours)
                feedback_hours += hours
                feedback_tasks += 1
            else:
                hours = coefficient
                coefficient_hours += hours
            count, current = by_type.get(task.task_type, (0, 0.0))
            by_type[task.task_type] = (count + 1, current + hours)
        return _ValueTally(
            coefficient_hours=coefficient_hours,
            feedback_hours=feedback_hours,
            feedback_tasks=feedback_tasks,
            by_type=by_type,
        )

    async def _decision_ids(
        self, task_ids: set[str]
    ) -> tuple[set[str], set[str]]:
        store = self._repos.review_items
        if store is None:
            return set(), set()
        adopted: set[str] = set()
        rejected: set[str] = set()
        for item in await store.list():
            if item.task_id not in task_ids:
                continue
            if item.state in {"adopted", "adopted_edited"}:
                adopted.add(item.task_id)
            elif item.state == "rejected":
                rejected.add(item.task_id)
        return adopted, rejected


def _matches_scope(tenant_id: str, owner_uid: str, scope: _Scope) -> bool:
    if scope.tenant_id is not None and tenant_id != scope.tenant_id:
        return False
    return scope.owner_uid is None or owner_uid == scope.owner_uid


def _decision_ts(item: ReviewItem) -> datetime:
    if item.state in DECIDED_REVIEW_STATES:
        return item.adopted_at or item.rejected_at or item.updated_at
    return item.updated_at


def _trend(items: list[ReviewItem]) -> list[AdoptionTrendPoint]:
    buckets: dict[str, list[int]] = {}
    for item in items:
        if item.state not in DECIDED_REVIEW_STATES:
            continue
        date = _decision_ts(item).date().isoformat()
        adopted, rejected = buckets.setdefault(date, [0, 0])
        if item.state == "rejected":
            buckets[date] = [adopted, rejected + 1]
        else:
            buckets[date] = [adopted + 1, rejected]
    return [
        AdoptionTrendPoint(
            date=date,
            adoption_rate=_rate(adopted, rejected),
            adopted=adopted,
            rejected=rejected,
        )
        for date, (adopted, rejected) in sorted(buckets.items())
    ]


__all__ = ["MetricsService"]