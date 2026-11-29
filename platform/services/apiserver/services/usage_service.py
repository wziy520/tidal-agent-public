"""Daily showback aggregation and CSV export (US-018)."""

from __future__ import annotations

import csv
import io
from datetime import UTC, date, timedelta
from typing import Any

from services.apiserver.repository.protocols import RepoBundle
from services.apiserver.schemas.audit import UsageDailyRow
from services.apiserver.services.task_service import fetch_all_tasks
from services.apiserver.settings import APISettings
from tidal.errors import ValidationError
from tidal.statemachine import TaskState

CSV_COLUMNS = [
    "date",
    "tenant_id",
    "task_count",
    "succeeded",
    "failed",
    "success_rate",
    "tokens_in",
    "tokens_out",
    "cpu_hours",
    "cost_estimate",
]


class UsageService:
    def __init__(self, repos: RepoBundle, settings: APISettings) -> None:
        self._repos = repos
        self._settings = settings

    def resolve_range(self, start: date | None, end: date | None) -> tuple[date, date]:
        today = self._repos.clock().astimezone(UTC).date()
        final_end = end or today
        final_start = start or (final_end - timedelta(days=self._settings.usage_default_days - 1))
        if final_start > final_end:
            raise ValidationError("from must be on or before to")
        if (final_end - final_start).days + 1 > self._settings.usage_max_days:
            raise ValidationError("date range exceeds the maximum window")
        return final_start, final_end

    async def daily_rows(
        self,
        *,
        tenant_id: str | None,
        start: date,
        end: date,
        page: int,
        limit: int,
    ) -> tuple[list[UsageDailyRow], int]:
        tenant_ids = await self._tenant_ids(tenant_id)
        rows: list[UsageDailyRow] = []
        day = start
        while day <= end:
            for current in tenant_ids:
                rows.append(await self._row(current, day))
            day += timedelta(days=1)
        rows.sort(key=lambda row: (row.date, row.tenant_id))
        total = len(rows)
        offset = (page - 1) * limit
        return rows[offset : offset + limit], total

    async def top(
        self,
        *,
        tenant_id: str | None,
        limit: int,
        days: int | None = None,
    ) -> list[dict[str, Any]]:
        """Aggregate period usage per tenant for the dashboard Top-N."""

        today = self._repos.clock().astimezone(UTC).date()
        span = days or min(self._settings.usage_default_days, 30)
        start = today - timedelta(days=span - 1)
        if tenant_id is not None:
            tenants = [await self._repos.tenants.get(tenant_id)]
        else:
            tenants, _total = await self._repos.tenants.list(1, 100_000)
        rows: list[dict[str, Any]] = []
        for tenant in tenants:
            if tenant is None:
                continue
            tasks = await fetch_all_tasks(self._repos, tenant.id)
            task_count = sum(
                1
                for task in tasks
                if task.created_at.astimezone(UTC).date() >= start
            )
            tokens = 0
            cpu_seconds = 0.0
            day = start
            while day <= today:
                totals = await self._repos.usage.daily_totals(tenant.id, day)
                tokens += totals.tokens
                cpu_seconds += totals.cpu_seconds
                day += timedelta(days=1)
            rows.append(
                {
                    "tenant_id": tenant.id,
                    "display_name": tenant.display_name,
                    "tasks": task_count,
                    "cpu_hours": round(cpu_seconds / 3600.0, 6),
                    "tokens": tokens,
                }
            )
        rows.sort(key=lambda row: (-row["cpu_hours"], -row["tokens"], row["tenant_id"]))
        return rows[:limit]

    async def _tenant_ids(self, tenant_id: str | None) -> list[str]:
        if tenant_id is not None:
            return [tenant_id]
        tenants, total = await self._repos.tenants.list(1, 100_000)
        return [tenant.id for tenant in tenants] if total else []

    async def _row(self, tenant_id: str, day: date) -> UsageDailyRow:
        tasks = await fetch_all_tasks(self._repos, tenant_id)
        finished = [
            task
            for task in tasks
            if task.finished_at is not None
            and task.finished_at.astimezone(UTC).date() == day
        ]
        succeeded = sum(1 for task in finished if task.state is TaskState.SUCCEEDED)
        failed = sum(1 for task in finished if task.state is TaskState.FAILED)
        task_count = len(finished)
        totals = await self._repos.usage.daily_totals(tenant_id, day)
        cpu_hours = totals.cpu_seconds / 3600.0
        tokens_in = totals.tokens_in
        tokens_out = totals.tokens_out
        cost = (
            cpu_hours * self._settings.cost_cpu_hour
            + tokens_in / 1000.0 * self._settings.cost_per_1k_tokens
            + tokens_out / 1000.0 * self._completion_price()
        )
        return UsageDailyRow(
            date=day,
            tenant_id=tenant_id,
            task_count=task_count,
            succeeded=succeeded,
            failed=failed,
            success_rate=(succeeded / task_count) if task_count else 0.0,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cpu_hours=cpu_hours,
            cost_estimate=cost,
        )

    def _completion_price(self) -> float:
        price = self._settings.cost_per_1k_completion_tokens
        return self._settings.cost_per_1k_tokens if price is None else price

    @staticmethod
    def to_csv(rows: list[UsageDailyRow]) -> bytes:
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(CSV_COLUMNS)
        for row in rows:
            writer.writerow(
                [
                    row.date.isoformat(),
                    row.tenant_id,
                    row.task_count,
                    row.succeeded,
                    row.failed,
                    f"{row.success_rate:.6f}",
                    row.tokens_in,
                    row.tokens_out,
                    f"{row.cpu_hours:.6f}",
                    f"{row.cost_estimate:.6f}",
                ]
            )
        return ("\ufeff" + buffer.getvalue()).encode()
