"""Soft/hard quota enforcement (US-018).

Soft quotas never reject: they lower the effective priority and leave an audit
trail.  Hard quotas (tenant suspension, submit rate, queue depth, per-task
resources) return 429/403 with stable codes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import structlog

from services.apiserver.metrics import ApiMetrics
from services.apiserver.repository.protocols import RepoBundle
from services.apiserver.services.audit_service import AuditService
from services.apiserver.settings import APISettings
from tidal.adapters.memory import GLOBAL_DEPTH_KEY
from tidal.errors import ForbiddenError, QuotaExceeded, TidalError
from tidal.models import Tenant

logger = structlog.get_logger("tidal.apiserver.quota")


@dataclass(frozen=True)
class SoftQuotaState:
    exceeded: bool = False
    metric: str | None = None
    quota: float | int | None = None
    used: float | int | None = None

    @property
    def header_value(self) -> str | None:
        return "soft_exceeded" if self.exceeded else None


class QuotaService:
    def __init__(
        self,
        repos: RepoBundle,
        settings: APISettings,
        audit: AuditService,
        metrics: ApiMetrics | None = None,
    ) -> None:
        self._repos = repos
        self._settings = settings
        self._audit = audit
        self._metrics = metrics

    async def check_hard(
        self,
        tenant: Tenant,
        *,
        est_cpu: float,
        est_mem_gb: float,
        actor: str,
        request_id: str = "",
    ) -> None:
        status = await self._repos.tenant_meta.get_status(tenant.id)
        if status == "suspended":
            raise ForbiddenError("tenant is suspended")
        await self.check_task_resources(
            tenant.id,
            est_cpu=est_cpu,
            est_mem_gb=est_mem_gb,
            actor=actor,
            request_id=request_id,
        )
        await self._check_rate(tenant.id, actor, request_id)
        depth = await self._repos.queue.depth()
        observed = depth.get(tenant.id, 0)
        if observed >= self._settings.max_queue_depth_per_tenant:
            await self._reject(
                tenant.id,
                "queue_depth",
                self._settings.max_queue_depth_per_tenant,
                observed,
                actor,
                request_id,
            )
            raise QuotaExceeded(
                "tenant queue depth limit exceeded", code="queue_backpressure"
            )

    async def check_task_resources(
        self,
        tenant_id: str,
        *,
        est_cpu: float,
        est_mem_gb: float,
        actor: str,
        request_id: str = "",
    ) -> None:
        if est_cpu > self._settings.max_task_cpu:
            await self._reject(
                tenant_id, "max_task_cpu", self._settings.max_task_cpu, est_cpu, actor, request_id
            )
            raise QuotaExceeded("task CPU request exceeds the platform limit")
        if est_mem_gb > self._settings.max_task_mem_gb:
            await self._reject(
                tenant_id,
                "max_task_mem_gb",
                self._settings.max_task_mem_gb,
                est_mem_gb,
                actor,
                request_id,
            )
            raise QuotaExceeded("task memory request exceeds the platform limit")

    async def check_soft(self, tenant: Tenant, now: datetime) -> SoftQuotaState:
        totals = await self._repos.usage.daily_totals(tenant.id, now.date())
        cpu_hours = totals.cpu_seconds / 3600.0
        if cpu_hours >= tenant.quota.daily_cpu_hours:
            return SoftQuotaState(
                True, "daily_cpu_hours", tenant.quota.daily_cpu_hours, cpu_hours
            )
        if totals.tokens >= tenant.quota.daily_tokens:
            return SoftQuotaState(
                True, "daily_tokens", tenant.quota.daily_tokens, totals.tokens
            )
        return SoftQuotaState()

    async def _check_rate(self, tenant_id: str, actor: str, request_id: str) -> None:
        minute = int(self._repos.clock().timestamp() // 60)
        key = f"rl:submit:{tenant_id}:{minute}"
        try:
            count = await self._repos.cache.incr_window(
                key, self._settings.rate_limit_window_s
            )
        except TidalError as exc:
            logger.warning("ratelimit_degraded", tenant_id=tenant_id, error=str(exc))
            if self._metrics is not None:
                self._metrics.ratelimit_degraded.inc()
            await self._audit_safe(
                tenant_id, actor, "ratelimit.degraded", {"tenant_id": tenant_id}, request_id
            )
            return
        if count > self._settings.submit_rate_per_min:
            await self._reject(
                tenant_id,
                "submit_rate_per_min",
                self._settings.submit_rate_per_min,
                count,
                actor,
                request_id,
            )
            raise QuotaExceeded("submit rate limit exceeded", code="rate_limited")

    async def _reject(
        self,
        tenant_id: str,
        reason: str,
        limit: float | int,
        observed: float | int,
        actor: str,
        request_id: str,
    ) -> None:
        await self._audit_safe(
            tenant_id,
            actor,
            "quota.rejected",
            {"reason": reason, "limit": limit, "observed": observed},
            request_id,
        )

    async def _audit_safe(
        self,
        tenant_id: str,
        actor: str,
        action: str,
        payload: dict,
        request_id: str,
    ) -> None:
        try:
            await self._audit.append(
                tenant_id=tenant_id,
                actor=actor,
                action=action,
                resource_type="quota",
                resource_id=tenant_id,
                payload=payload,
                request_id=request_id,
            )
        except Exception as exc:  # noqa: BLE001 - auditing must not mask the 429
            logger.error("audit_write_failed", action=action, error=str(exc))


__all__ = ["GLOBAL_DEPTH_KEY", "QuotaService", "SoftQuotaState"]