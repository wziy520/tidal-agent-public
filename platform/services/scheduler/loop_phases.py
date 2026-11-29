"""Phase implementations for the scheduler cycle (admission/expiry/drain).

Split out of ``loop.py`` to keep both modules small.  ``LoopPhases`` is a
mixin: it expects the dependency attributes initialised by ``SchedulerLoop``.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from typing import Any, TypeVar

from services.scheduler.admission import (
    AdmissionPlan,
    build_usage,
    choose_batch,
    compute_admission_quota,
    compute_exclusions,
    group_candidates,
)
from services.scheduler.dispatch import select_drain_candidates
from services.scheduler.loop_types import (
    LIST_PAGE_SIZE,
    MAX_CANDIDATES,
    MAX_OVERSAMPLE_FACTOR,
    MAX_TENANT_PAGES,
    PER_TENANT_CAP,
    TENANT_PAGE_SIZE,
    CycleState,
    LeadershipLost,
)
from services.scheduler.policy import (
    per_tenant_max_picks,
    resolve_band_weights,
    select_band_preemption_victims,
    select_pause_drain_targets,
    tenant_weights,
)
from services.scheduler.ports import CapacitySnapshot
from services.scheduler.preemption import job_name_for
from services.scheduler.window_state import WindowDecision, WindowPhase
from tidal.adapters._const import GLOBAL_DEPTH_KEY
from tidal.calendar import TidalCalendar
from tidal.scheduling_policy import SchedulingPolicy
from tidal.scheduling_policy import compute_slots as compute_policy_slots
from tidal.statemachine import TaskState

logger = logging.getLogger(__name__)

T = TypeVar("T")
MAX_EXPIRY_BATCHES = 10


class LoopPhases:
    async def _counts(self, state: CycleState, now: datetime) -> tuple[int, int]:
        del now

        async def _load() -> tuple[int, int]:
            _, running = await self._repos.tasks.list(None, TaskState.RUNNING, 1, 1)
            _, admitted = await self._repos.tasks.list(None, TaskState.ADMITTED, 1, 1)
            return running, admitted

        result = await self._safe(state, "observe", _load)
        return result if result is not None else (0, 0)

    async def _admission(
        self,
        state: CycleState,
        now: datetime,
        decision: WindowDecision,
        plan: AdmissionPlan,
        admittable: bool,
        stale: bool,
        capacity: CapacitySnapshot,
        *,
        policy: SchedulingPolicy | None = None,
    ) -> None:
        if decision.phase is not WindowPhase.OPEN or stale or not admittable:
            return
        if plan.batch_size <= 0:
            return
        tenants = await self._load_tenants()
        # ADMITTED-but-not-yet-RUNNING tasks consume a concurrency slot too;
        # counting only RUNNING oversells max_concurrent.
        running_counts = await self._count_active_by_tenant(tenants)
        # P1-8: daily CPU/token hard quotas are enforced before admission.
        usage_records = await self._tenant_usage(tenants, now)
        exclusions = compute_exclusions(tenants, running_counts, usage=usage_records)
        if policy is not None:
            exclusions = exclusions | self._policy_exclusions(
                policy, tenants, running_counts
            )
        if self._quota_exclusions is not None:
            # E1-T2: hierarchical ancestor-min quota also gates admission.
            exclusions = exclusions | await self._quota_exclusions(tenants, now)
        # P1-2: a tenant with 19/20 active may receive at most one pick this
        # cycle; never sell the same slot repeatedly inside one batch.
        max_picks = self._per_tenant_picks(policy, tenants, running_counts)
        exclusions = exclusions | frozenset(
            tenant_id for tenant_id, picks in max_picks.items() if picks <= 0
        )
        limit = min(plan.batch_size * MAX_OVERSAMPLE_FACTOR, MAX_CANDIDATES)
        lease_owner = self._fence.token  # type: ignore[attr-defined]
        candidates = await self._repos.queue.dequeue_batch(
            limit=limit, exclude_tenants=exclusions, lease_owner=lease_owner
        )
        await self._safe_metric("set_queue_claimed", len(candidates))
        # P0-2: every claimed row must end up either dispatched or requeued,
        # even when selection or dispatch raises mid-batch.
        processed: set[str] = set()
        try:
            usage = build_usage(
                running_counts,
                capacity,
                now,
                ref_cpu_per_agent=self._settings.ref_cpu_per_agent,
            )
            band_weights: dict[str, float] | None = None
            if policy is not None:
                weights = tenant_weights(policy, tenants)
                tasks = await self._tasks_for(candidates)
                band_weights = resolve_band_weights(
                    policy,
                    candidates,
                    tasks,
                    {tenant.id: tenant for tenant in tenants},
                )
            else:
                weights = {tenant.id: tenant.quota.weight for tenant in tenants}
            selected = choose_batch(
                group_candidates(candidates, PER_TENANT_CAP, band_weights=band_weights),
                usage,
                weights,
                plan.batch_size,
                per_tenant_cap=PER_TENANT_CAP,
                alpha=self._settings.aging_alpha,
                t_ref_s=self._settings.aging_t_ref_s,
                band_weights=band_weights,
                max_picks=max_picks,
            )
            await self._safe_metric("set_admission_batch", len(selected))
            reserved_cpu = (
                sum(running_counts.values()) * self._settings.ref_cpu_per_agent
            )
            remaining_cpu = max(0.0, capacity.agent_cpu_budget - reserved_cpu)
            report = await self._dispatcher.dispatch(
                selected, now, remaining_cpu=remaining_cpu
            )
            state.dispatched.extend(report.admitted)
            if getattr(report, "leadership_lost", False):
                state.leadership_lost = True
            processed = set(report.admitted) | set(report.expired) | set(report.failed)
        finally:
            await self._dispatcher.requeue_unselected(
                candidates, processed, now, lease_owner=lease_owner
            )

    async def _reclaim_claims(self, state: CycleState) -> int:
        """P0-2: recover CLAIMED queue rows whose lease expired."""

        reclaim = getattr(self._repos.queue, "reclaim_expired", None)
        if reclaim is None:  # pragma: no cover - protocol provides it
            return 0
        count = int(await reclaim())
        await self._safe_metric("set_queue_reclaimed", count)
        if count:
            logger.warning("reclaimed expired queue claims", extra={"count": count})
        del state
        return count

    def _per_tenant_picks(
        self,
        policy: SchedulingPolicy | None,
        tenants: list[Any],
        running_counts: dict[str, int],
    ) -> dict[str, int]:
        """P1-2: per-cycle pick cap limited by remaining concurrency."""

        picks: dict[str, int] = (
            per_tenant_max_picks(policy, tenants) if policy is not None else {}
        )
        for tenant in tenants:
            cap = (
                policy.volume.tenant_concurrency_cap(
                    tenant.id, tenant.quota.max_concurrent
                )
                if policy is not None
                else tenant.quota.max_concurrent
            )
            remaining = max(0, int(cap) - int(running_counts.get(tenant.id, 0)))
            current = picks.get(tenant.id)
            picks[tenant.id] = (
                remaining if current is None else min(current, remaining)
            )
        return picks

    async def _count_active_by_tenant(
        self, tenants: list[Any]
    ) -> dict[str, int]:
        """P2-7: one grouped query instead of N per-tenant counts."""

        ids = [tenant.id for tenant in tenants]
        batch = getattr(self._repos.tasks, "count_active_by_tenant", None)
        if batch is not None:
            counts = await batch(ids)
            return {tenant.id: int(counts.get(tenant.id, 0)) for tenant in tenants}
        return {tenant.id: await self._count_active(tenant.id) for tenant in tenants}

    async def _tenant_usage(
        self, tenants: list[Any], now: datetime
    ) -> Mapping[str, Any]:
        """P1-8: today's per-tenant usage for daily hard quotas."""

        loader = getattr(self._repos.tasks, "usage_today", None)
        if loader is None:
            return {}
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        try:
            return await loader([tenant.id for tenant in tenants], day_start, now)
        except Exception:  # noqa: BLE001 - usage read must not block admission
            logger.warning("tenant usage read failed", exc_info=True)
            return {}

    async def _expire(self, state: CycleState, now: datetime) -> None:
        # Predicate query (deadline < now), not the first list page: expired
        # rows must never hide behind newer non-expired ones.
        seen: set[str] = set()
        for _ in range(MAX_EXPIRY_BATCHES):
            tasks = await self._list_expired(now)
            progressed = 0
            for task in tasks:
                if task.id in seen:
                    continue
                seen.add(task.id)
                result = await self._repos.tasks.cas_transition(
                    task.id,
                    TaskState.QUEUED,
                    TaskState.EXPIRED,
                    now,
                    reason="deadline_passed",
                    lease_owner=self._fence.token,  # type: ignore[attr-defined]
                )
                if result is None:
                    continue
                progressed += 1
                await self._publish_event(result[1])
                await self._repos.queue.complete(task.id)
                state.expired.append(task.id)
            if progressed == 0 or len(tasks) < LIST_PAGE_SIZE:
                break

    async def _drain(
        self, state: CycleState, calendar: TidalCalendar, now: datetime
    ) -> None:
        window_end = calendar.window_end(now)
        drain_at = calendar.drain_start(now)
        if window_end is None or drain_at is None or now < drain_at:
            return
        running = await self._all_tasks(TaskState.RUNNING)
        # P2-1: drop ids for tasks that already left RUNNING so the set stays
        # bounded and a re-run task is considered again next window.
        self._drained.intersection_update({task.id for task in running})
        candidates = select_drain_candidates(
            running,
            now=now,
            window_end=window_end,
            drain_lead=self._settings.drain_lead,
            exclude=frozenset(self._drained),
        )
        for task_id in candidates:
            try:
                await self._launcher.signal_drain(job_name_for(task_id))
            except Exception:
                logger.warning("drain signal failed", extra={"task_id": task_id}, exc_info=True)
                state.errors.append(f"drain:{task_id}")
                continue
            self._drained.add(task_id)
            state.drained.append(task_id)
            # P1-9: window drains are tracked by the preemption executor so a
            # non-compliant agent is cancelled and requeued after the timeout.
            self._track_preemption(task_id, now)

    async def _compensate(self, state: CycleState, now: datetime) -> None:
        if self._preemption is None:
            return
        state.preempted = int(await self._preemption.compensate_timeouts(now))  # type: ignore[attr-defined]

    async def _poll_events(self, state: CycleState, now: datetime) -> None:
        if self._events is None or self._stream is None:
            return
        batch = await self._events.poll(self._stream, now)  # type: ignore[attr-defined]
        state.events = int(batch.processed)
        self._drained.update(batch.victims)

    async def _publish_snapshot(
        self,
        state: CycleState,
        now: datetime,
        decision: WindowDecision,
        plan: AdmissionPlan | None,
        headroom: float,
        running: int,
        stale: bool,
    ) -> None:
        del state, stale
        if self._status is None:
            return
        snapshot = await self._status.build_snapshot(
            now,
            phase=decision.phase,
            window_open=decision.window_open,
            headroom=headroom,
            running=running,
            capacity_slots=plan.capacity_slots if plan else 0,
        )
        await self._status.publish_snapshot(snapshot)
        for tenant, depth in snapshot.depths.items():
            await self._safe_metric("set_queue_depth", tenant, depth)

    # -- helpers ------------------------------------------------------------
    def _plan(
        self,
        calendar: TidalCalendar,
        now: datetime,
        headroom: float,
        running: int,
        admitted: int,
        capacity: CapacitySnapshot,
        *,
        policy: SchedulingPolicy | None = None,
    ) -> AdmissionPlan:
        density = (
            policy.volume.density_cap_per_node
            if policy is not None
            else self._settings.density_cap_per_node
        )
        batch_max = (
            policy.volume.batch_max if policy is not None else self._settings.batch_max
        )
        plan = compute_admission_quota(
            headroom,
            node_count=capacity.node_count,
            running=running,
            admitted_not_started=admitted,
            now=now,
            window_opened_at=self._window_opened_at,
            density_cap_per_node=density,
            ref_cpu_per_agent=self._settings.ref_cpu_per_agent,
            agent_cpu_budget=capacity.agent_cpu_budget,
            beta=self._settings.admission_beta,
            batch_max=batch_max,
            ramp_up_s=self._settings.ramp_up_s,
            window_end=calendar.window_end(now),
            drain_lead_s=self._settings.drain_lead.total_seconds(),
        )
        if policy is None or plan.reason == "draining":
            return plan
        slots = compute_policy_slots(
            policy.volume,
            headroom_slots=plan.target_concurrency,
            active=running + admitted,
        )
        return AdmissionPlan(
            capacity_slots=plan.capacity_slots,
            target_concurrency=plan.target_concurrency,
            gap=plan.gap,
            batch_size=slots.slots,
            ramp_factor=plan.ramp_factor,
            reason=slots.limiting,
            policy_slots=slots.slots,
            limiting=slots.limiting,
        )

    @staticmethod
    def _policy_exclusions(
        policy: SchedulingPolicy,
        tenants: list[Any],
        running_counts: dict[str, int],
    ) -> frozenset[str]:
        excluded: set[str] = set()
        if policy.volume.global_paused:
            return frozenset(tenant.id for tenant in tenants)
        for tenant in tenants:
            if policy.volume.is_paused(tenant.id):
                excluded.add(tenant.id)
                continue
            cap = policy.volume.tenant_concurrency_cap(
                tenant.id, tenant.quota.max_concurrent
            )
            if running_counts.get(tenant.id, 0) >= cap:
                excluded.add(tenant.id)
        return frozenset(excluded)

    async def _tasks_for(self, candidates: list[Any]) -> dict[str, Any]:
        """P2-7: batch fetch instead of one ``get`` per candidate."""

        ids = [entry.task_id for entry in candidates]
        loader = getattr(self._repos.tasks, "get_many", None)
        if loader is not None:
            return await loader(ids)
        tasks: dict[str, Any] = {}
        for entry in candidates:
            task = await self._repos.tasks.get(entry.task_id)
            if task is not None:
                tasks[entry.task_id] = task
        return tasks

    async def _policy_actions(
        self,
        state: CycleState,
        now: datetime,
        policy: SchedulingPolicy | None,
        decision: WindowDecision,
        admittable: bool,
        stale: bool,
    ) -> None:
        if policy is None:
            return
        running: list[Any] | None = None
        volume = policy.volume
        if volume.drain_on_pause and (
            volume.global_paused or volume.paused_tenants
        ):
            running = await self._all_tasks(TaskState.RUNNING)
            exclude = frozenset(self._drained) | frozenset(
                getattr(self, "_band_drained", set())
            )
            for task_id in select_pause_drain_targets(
                policy, running=running, exclude=exclude
            ):
                await self._signal_drain(state, task_id, self._drained, now)
        if volume.global_paused:
            return
        if not any(band.preempt_lower for band in policy.priority_bands):
            return
        if (
            decision.phase is not WindowPhase.OPEN
            or stale
            or not admittable
        ):
            return
        queued = await self._all_tasks(TaskState.QUEUED)
        if not queued:
            return
        if running is None:
            running = await self._all_tasks(TaskState.RUNNING)
        tenants = await self._load_tenants()
        tenant_bu = {tenant.id: tenant.bu for tenant in tenants}
        band_drained = getattr(self, "_band_drained", None)
        if band_drained is None:
            band_drained = set()
            self._band_drained = band_drained
        plan = select_band_preemption_victims(
            policy,
            queued=queued,
            running=running,
            tenant_bu=tenant_bu,
            now=now,
            exclude=frozenset(self._drained) | frozenset(band_drained),
            max_batch=self._settings.preempt_batch_max,
        )
        for task_id in plan.victims:
            await self._signal_drain(state, task_id, band_drained, now)
        # P2-1: an id that is no longer RUNNING (completed/preempted away)
        # must not block the next band-preemption decision.
        band_drained.intersection_update({task.id for task in running})

    async def _signal_drain(
        self, state: CycleState, task_id: str, tracked: set[str], now: datetime
    ) -> None:
        try:
            await self._launcher.signal_drain(job_name_for(task_id))
        except Exception:
            logger.warning(
                "policy drain signal failed", extra={"task_id": task_id}, exc_info=True
            )
            state.errors.append(f"drain:{task_id}")
            return
        tracked.add(task_id)
        state.drained.append(task_id)
        self._track_preemption(task_id, now)

    def _track_preemption(self, task_id: str, now: datetime) -> None:
        track = getattr(self._preemption, "track", None)
        if track is not None:
            track(task_id, now)

    async def _publish_live(
        self,
        now: datetime,
        decision: WindowDecision,
        plan: AdmissionPlan | None,
        headroom: float,
        policy: SchedulingPolicy | None,
    ) -> None:
        if self._live_store is None:
            return
        depths = await self._repos.queue.depth()
        # Snapshot post-cycle state so the live view does not lag one interval.
        _running, running = await self._repos.tasks.list(
            None, TaskState.RUNNING, 1, 1
        )
        _admitted, admitted = await self._repos.tasks.list(
            None, TaskState.ADMITTED, 1, 1
        )
        global_depth = depths.get(
            GLOBAL_DEPTH_KEY,
            sum(value for key, value in depths.items() if key != GLOBAL_DEPTH_KEY),
        )
        tenants = await self._load_tenants()
        per_tenant_running = await self._count_running_by_tenant(tenants)
        paused = bool(policy and policy.volume.global_paused)
        paused_tenants = list(policy.volume.paused_tenants) if policy else []
        slot_base = (
            plan.policy_slots
            if plan is not None and plan.limiting
            else (plan.capacity_slots if plan else 0)
        )
        available_slots = max(0, slot_base - (running + admitted))
        await self._live_store.write(
            {
                "ts": now.isoformat(),
                "phase": decision.phase.value,
                "window_open": decision.window_open,
                "running": running,
                "admitted": admitted,
                "queue_depth": int(global_depth),
                "depths": {key: int(value) for key, value in depths.items()},
                "headroom": headroom,
                "capacity_slots": plan.capacity_slots if plan else 0,
                # P3-3: report remaining capacity, not this cycle's batch.
                "available_slots": available_slots,
                "limiting": plan.limiting if plan else "",
                "per_tenant_running": per_tenant_running,
                "paused": paused,
                "paused_tenants": paused_tenants,
                "policy_version": 0 if policy is None else policy.version,
            }
        )
        await self._safe_metric(
            "set_policy_version", 0 if policy is None else policy.version
        )
        await self._safe_metric("set_available_slots", available_slots)

    async def _count_running_by_tenant(self, tenants: list[Any]) -> dict[str, int]:
        """P2-7: one grouped query instead of N per-tenant counts."""

        ids = [tenant.id for tenant in tenants]
        batch = getattr(self._repos.tasks, "count_running_by_tenant", None)
        if batch is not None:
            counts = await batch(ids)
            return {tenant.id: int(counts.get(tenant.id, 0)) for tenant in tenants}
        return {tenant.id: await self._count_running(tenant.id) for tenant in tenants}

    async def _count_running(self, tenant_id: str) -> int:
        counter = getattr(self._repos.tasks, "count_running", None)
        if counter is None:  # pragma: no cover - protocol requires it
            return 0
        return await counter(tenant_id)

    def _is_stale(self, gate: object | None, now: datetime) -> bool:
        if gate is None:
            return True
        snapshot = getattr(gate, "snapshot", None)
        if snapshot is None:
            return True
        return (now - snapshot.ts).total_seconds() > 2 * self._settings.watchdog_interval_s

    async def _list_expired(self, now: datetime) -> list[Any]:
        finder = getattr(self._repos.tasks, "list_expired", None)
        if finder is not None:
            return await finder(now, LIST_PAGE_SIZE)
        # Backward-compatible path for duck-typed stores: scan all pages.
        queued = await self._all_tasks(TaskState.QUEUED)
        expired = [
            task
            for task in queued
            if task.deadline is not None and task.deadline < now
        ]
        expired.sort(key=lambda task: (task.deadline, task.id))
        return expired[:LIST_PAGE_SIZE]

    async def _count_active(self, tenant_id: str) -> int:
        counter = getattr(self._repos.tasks, "count_active", None)
        if counter is None:  # pragma: no cover - backward-compatible stores
            return await self._repos.tasks.count_running(tenant_id)
        return await counter(tenant_id)

    async def _all_tasks(self, state: TaskState) -> list[Any]:
        """Page through every task in ``state`` (never just the first page)."""

        collected: list[Any] = []
        page = 1
        while page <= MAX_TENANT_PAGES:
            batch, total = await self._repos.tasks.list(
                None, state, page, LIST_PAGE_SIZE
            )
            collected.extend(batch)
            if not batch or len(collected) >= total:
                break
            page += 1
        return collected

    async def _load_tenants(self) -> list[Any]:
        collected: list[Any] = []
        page = 1
        while page <= MAX_TENANT_PAGES:
            batch, total = await self._repos.tenants.list(page, TENANT_PAGE_SIZE)
            collected.extend(batch)
            if not batch or len(collected) >= total:
                break
            page += 1
        return collected

    async def _safe(
        self, state: CycleState, name: str, action: Callable[[], Awaitable[T]]
    ) -> T | None:
        try:
            return await action()
        except asyncio.CancelledError:
            raise
        except LeadershipLost:
            state.leadership_lost = True
            return None
        except Exception:
            logger.exception("scheduler phase failed", extra={"phase": name})
            state.errors.append(name)
            await self._safe_metric("cycle_error")
            return None

    async def _publish_event(self, event: object) -> None:
        try:
            await self._repos.event_sink.publish(event)  # type: ignore[arg-type]
        except Exception:
            logger.warning("event publish failed", exc_info=True)
            await self._safe_metric("event_publish_failure")

    async def _safe_metric(self, name: str, *args: object) -> None:
        recorder = getattr(self._metrics, name, None)
        if recorder is None:
            return
        try:
            result = recorder(*args)
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.warning("metric recorder failed", extra={"metric": name}, exc_info=True)
