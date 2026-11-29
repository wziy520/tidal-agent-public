"""Read-only tidal status, headroom and throughput composition.

The console contract is nested: ``{window, headroom, summary, quota}``.  A
missing or invalid cached snapshot only degrades the numeric fields; it never
makes ``data`` null, so dashboards keep rendering and can surface the warning
from ``meta.warning``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from services.apiserver.repository.protocols import RepoBundle
from services.apiserver.services.task_queries import fetch_all_tasks
from services.apiserver.settings import APISettings
from tidal.adapters.memory import GLOBAL_DEPTH_KEY
from tidal.errors import TidalError
from tidal.models import HeadroomSnapshot, Task
from tidal.statemachine import TaskState

MetricWindow = Literal["1h", "6h", "24h"]

_WINDOW_CONFIG: dict[str, tuple[int, timedelta]] = {
    "1h": (60, timedelta(minutes=1)),
    "6h": (72, timedelta(minutes=5)),
    "24h": (96, timedelta(minutes=15)),
}
_TERMINAL_DONE = {TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED}


class StatusService:
    def __init__(self, repos: RepoBundle, settings: APISettings) -> None:
        self._repos = repos
        self._settings = settings

    async def snapshot(self, tenant_id: str) -> dict[str, Any]:
        raw, warning = await self._read_snapshot()
        parsed = self._parse_snapshot(raw)
        if raw is not None and parsed is None and warning is None:
            warning = "snapshot_invalid"
        now = self._repos.clock()
        depth = await self._repos.queue.depth()
        running_global = (
            await self._repos.tasks.list(None, TaskState.RUNNING, 1, 1)
        )[1]
        running_tenant = await self._repos.tasks.count_running(tenant_id)
        tenant = await self._repos.tenants.get(tenant_id)
        today = now.astimezone(UTC).date()
        totals = await self._repos.usage.daily_totals(tenant_id, today)
        tasks = await fetch_all_tasks(self._repos, tenant_id)
        admitted_today = sum(
            1
            for task in tasks
            if task.started_at is not None
            and task.started_at.astimezone(UTC).date() == today
        )
        completed_today = sum(
            1
            for task in tasks
            if task.finished_at is not None
            and task.finished_at.astimezone(UTC).date() == today
            and task.state in _TERMINAL_DONE
        )
        quota = {
            "max_concurrent": tenant.quota.max_concurrent if tenant else 0,
            "daily_cpu_hours_used": round(totals.cpu_seconds / 3600.0, 6),
            "daily_cpu_hours_limit": tenant.quota.daily_cpu_hours if tenant else 0.0,
            "daily_tokens_used": totals.tokens,
            "daily_tokens_limit": tenant.quota.daily_tokens if tenant else 0,
        }
        return {
            "window": self._window(raw, parsed, now),
            "headroom": self._headroom(raw, parsed),
            "summary": {
                "queued": depth.get(tenant_id, 0),
                "running": running_tenant,
                "admitted_today": admitted_today,
                "completed_today": completed_today,
                "queued_global": depth.get(GLOBAL_DEPTH_KEY, 0),
                "running_global": running_global,
            },
            "quota": quota,
            "warning": warning,
        }

    async def headroom(self, tenant_id: str) -> dict[str, Any]:
        snapshot = await self.snapshot(tenant_id)
        return snapshot["headroom"]

    async def metrics(self, tenant_id: str, window: MetricWindow) -> list[dict[str, Any]]:
        points, step = _WINDOW_CONFIG[window]
        now = self._repos.clock()
        tasks = await fetch_all_tasks(self._repos, tenant_id)
        rows: list[dict[str, Any]] = []
        for index in range(points):
            bucket_end = now - step * (points - 1 - index)
            rows.append(
                {
                    "ts": bucket_end.isoformat(),
                    "queued": _queued_at(tasks, bucket_end),
                    "running": _running_at(tasks, bucket_end),
                    "completed": _completed_in(tasks, bucket_end - step, bucket_end),
                }
            )
        return rows

    async def _read_snapshot(self) -> tuple[dict[str, Any] | None, str | None]:
        try:
            raw = await self._repos.cache.get_json(self._settings.status_cache_key)
        except TidalError:
            return None, "cache_unavailable"
        if raw is None:
            return None, "snapshot_unavailable"
        return raw, None

    @staticmethod
    def _parse_snapshot(raw: dict[str, Any] | None) -> HeadroomSnapshot | None:
        if raw is None:
            return None
        payload = {
            key: value
            for key, value in raw.items()
            if key in HeadroomSnapshot.model_fields
        }
        try:
            return HeadroomSnapshot.model_validate(payload)
        except ValueError:
            return None

    @staticmethod
    def _window(
        raw: dict[str, Any] | None,
        parsed: HeadroomSnapshot | None,
        now: datetime,
    ) -> dict[str, Any]:
        source = raw or {}
        state = source.get("window_state") or source.get("state")
        if state not in {"OPEN", "CLOSED", "DRAINING"}:
            if source.get("drain_start"):
                state = "DRAINING"
            elif parsed is not None and parsed.window_open or source.get("window_open") is True:
                state = "OPEN"
            else:
                state = "CLOSED"
        override = source.get("override", "auto")
        if override not in {"auto", "force_open", "force_closed"}:
            override = "auto"
        server_time = parsed.ts if parsed is not None else source.get("ts")
        return {
            "open": state == "OPEN",
            "state": state,
            "override": override,
            "next_transition": source.get("next_transition"),
            "drain_start": source.get("drain_start"),
            "server_time": (
                server_time.isoformat()
                if isinstance(server_time, datetime)
                else server_time or now.isoformat()
            ),
        }

    @staticmethod
    def _headroom(
        raw: dict[str, Any] | None, parsed: HeadroomSnapshot | None
    ) -> dict[str, Any]:
        source = raw or {}
        if parsed is not None:
            return {
                "ts": parsed.ts.isoformat(),
                "margins": dict(parsed.margins),
                "headroom": parsed.headroom,
                "window_open": parsed.window_open,
                "admittable": parsed.admittable,
                "pool_thresholds": dict(parsed.pool_thresholds),
            }
        margins = source.get("margins")
        headroom = source.get("headroom")
        thresholds = source.get("pool_thresholds")
        ts = source.get("ts")
        return {
            "ts": ts.isoformat() if isinstance(ts, datetime) else ts,
            "margins": margins if isinstance(margins, dict) else {},
            "headroom": float(headroom) if isinstance(headroom, (int, float)) else 0.0,
            "window_open": bool(source.get("window_open")),
            "admittable": bool(source.get("admittable")),
            "pool_thresholds": (
                thresholds if isinstance(thresholds, dict) else {}
            ),
        }


def _queued_at(tasks: list[Task], moment: datetime) -> int:
    return sum(
        1
        for task in tasks
        if task.queued_at is not None
        and task.queued_at <= moment
        and (task.started_at is None or task.started_at > moment)
        and (task.finished_at is None or task.finished_at > moment)
    )


def _running_at(tasks: list[Task], moment: datetime) -> int:
    return sum(
        1
        for task in tasks
        if task.started_at is not None
        and task.started_at <= moment
        and (task.finished_at is None or task.finished_at > moment)
    )


def _completed_in(tasks: list[Task], start: datetime, end: datetime) -> int:
    return sum(
        1
        for task in tasks
        if task.finished_at is not None
        and start < task.finished_at <= end
        and task.state in _TERMINAL_DONE
    )