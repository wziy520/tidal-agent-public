"""Review workbench orchestration (Spec 15 §1).

Owner-scoped queue -> artifact preview + AI self-review + risk -> adopt
(triggering distribution/notification/audit) or reject (optional rerun).
Every model update is a frozen copy; the service never mutates stored rows.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import structlog

from services.apiserver.auth.jwt import Principal
from services.apiserver.repository.protocols import OutboxEvent, RepoBundle
from services.apiserver.schemas.review import (
    ReviewDetailRead,
    ReviewQueueItemRead,
    detail_to_read,
    queue_item_to_read,
)
from services.apiserver.services.audit_service import AuditService
from services.apiserver.services.notification_service import NotificationService
from services.apiserver.services.task_inspection import TaskInspectionService
from services.apiserver.services.task_queries import fetch_all_tasks
from services.apiserver.settings import APISettings
from tidal.clearance import (
    can_decide_review,
    can_view_review,
    effective_clearance,
    normalise_adoption_distribution,
)
from tidal.distribution import (
    DistributionTarget,
    distribution_targets_from_params,
)
from tidal.errors import (
    Conflict,
    ForbiddenError,
    NotFound,
    UpstreamError,
    ValidationError,
)
from tidal.models import (
    DECIDED_REVIEW_STATES,
    REVIEW_STATES,
    RISK_LEVELS,
    TITLE_MAX,
    QueueEntry,
    ReviewAction,
    ReviewItem,
    Task,
    TaskType,
)
from tidal.statemachine import TaskState

logger = structlog.get_logger("tidal.apiserver.review")

RISK_ORDER: dict[str, int] = {"high": 0, "medium": 1, "low": 2}
CODE_TASK_TYPES = frozenset(
    {TaskType.CODE_DEV, TaskType.CODE_EVAL, TaskType.REVIEW}
)
FILE_TASK_TYPES = frozenset({TaskType.DOC, TaskType.DATA})
_TYPE_RISK: dict[TaskType, str] = {
    TaskType.CODE_DEV: "medium",
    TaskType.CODE_EVAL: "low",
    TaskType.REVIEW: "medium",
    TaskType.DOC: "low",
    TaskType.DATA: "medium",
}
_SEVERITY_RISK: dict[str, str] = {
    "critical": "high",
    "major": "high",
    "high": "high",
    "medium": "medium",
    "moderate": "medium",
    "minor": "low",
    "low": "low",
    "info": "low",
}


@dataclass(frozen=True)
class ReviewDecision:
    task: Task
    item: ReviewItem
    distribution: list[dict[str, Any]] = field(default_factory=list)
    distribution_receipt: list[dict[str, Any]] = field(default_factory=list)
    notified: bool = False
    rerun_task_id: str | None = None


class ReviewService:
    def __init__(
        self,
        repos: RepoBundle,
        settings: APISettings,
        audit: AuditService,
        *,
        inspection: TaskInspectionService | None = None,
        notification: NotificationService | None = None,
        distributor: Any | None = None,
    ) -> None:
        self._repos = repos
        self._settings = settings
        self._audit = audit
        self._inspection = inspection
        self._notifications = notification
        self._distributor = distributor

    # -- reads -------------------------------------------------------------
    async def list_queue(
        self,
        *,
        principal: Principal,
        state: str = "pending",
        risk: str | None = None,
        page: int = 1,
        limit: int = 20,
    ) -> tuple[list[ReviewQueueItemRead], int]:
        if state != "all" and state not in REVIEW_STATES:
            raise ValidationError("state must be pending/adopted/rejected/adopted_edited/all")
        if risk is not None and risk not in RISK_LEVELS:
            raise ValidationError("risk must be high/medium/low")
        tasks = await fetch_all_tasks(self._repos, None, TaskState.SUCCEEDED)
        items: list[ReviewItem] = []
        previews: dict[str, str | None] = {}
        plans: dict[str, list[dict[str, Any]]] = {}
        receipts: dict[str, list[dict[str, Any]]] = {}
        for task in tasks:
            # High-clearance tasks are visible to their assigned independent
            # reviewer as well as the owner (P0-7).
            if not can_view_review(
                clearance=effective_clearance(
                    clearance=task.clearance,
                    data_level=task.data_level.value,
                ),
                owner_uid=task.owner_uid,
                reviewer_uid=task.reviewer_uid,
                actor_uid=principal.uid,
            ):
                continue
            if not await self._has_artifact(task):
                continue
            items.append(await self._ensure_item(task))
            previews[task.id] = await self._document_preview(task)
            plans[task.id] = self._planned_distribution(task)
            receipts[task.id] = _receipt_from_task(task)
        if state != "all":
            # "adopted" history includes human-edited adoptions so reviewers
            # can revisit every delivered artifact from one tab.
            allowed = {"adopted", "adopted_edited"} if state == "adopted" else {state}
            items = [item for item in items if item.state in allowed]
        if risk is not None:
            items = [item for item in items if item.risk_level == risk]
        items.sort(
            key=lambda item: (
                RISK_ORDER.get(item.risk_level, 9),
                -item.created_at.timestamp(),
                item.task_id,
            )
        )
        total = len(items)
        page_items = items[(page - 1) * limit : page * limit]
        return [
            queue_item_to_read(
                item,
                document_preview=previews.get(item.task_id),
                distribution=plans.get(item.task_id),
                distribution_receipt=receipts.get(item.task_id),
            )
            for item in page_items
        ], total

    async def detail(
        self, *, principal: Principal, task_id: str
    ) -> ReviewDetailRead:
        task = await self._owned_succeeded(principal, task_id)
        item = await self._ensure_item(task)
        artifacts = self._cached_artifacts(await self._artifact_cache(task))
        steps: list[dict[str, Any]] = []
        if self._inspection is not None:
            listing = await self._inspection.artifacts(
                principal=principal,
                tenant_id=task.tenant_id,
                task_id=task.id,
            )
            artifacts = list(listing.get("artifacts") or [])
            events = await self._inspection.events(
                principal=principal,
                tenant_id=task.tenant_id,
                task_id=task.id,
            )
            steps = [event.model_dump(mode="json") for event in events]
        flags = _risk_flags(task, item)
        return detail_to_read(
            item,
            task=task.model_dump(mode="json"),
            artifacts=artifacts,
            steps=steps,
            risk_flags=flags,
            document_preview=await self._document_preview(task),
            distribution=self._planned_distribution(task),
            distribution_receipt=_receipt_from_task(task),
        )

    # -- decisions ---------------------------------------------------------
    async def adopt(
        self,
        *,
        principal: Principal,
        task_id: str,
        request_id: str = "",
        edited_artifact: str | None = None,
    ) -> ReviewDecision:
        task = await self._owned_succeeded(principal, task_id)
        self._require_decider(task, principal)
        item = await self._ensure_item(task)
        self._require_pending(task, item)
        now = self._repos.clock()
        state = "adopted_edited" if edited_artifact is not None else "adopted"
        audit_action = (
            "review.adopted_with_edits"
            if edited_artifact is not None
            else "review.adopted"
        )
        updated = self._normalised_adoption_task(
            task, now, edited_artifact=edited_artifact
        ).with_review(state, now, adopted_at=now)
        decided = item.with_decision(
            state, now, adopted_at=now, edited_artifact=edited_artifact
        )
        await self._record_decision(
            task=updated,
            item=decided,
            principal=principal,
            action="adopt" if edited_artifact is None else "adopt_with_edits",
            audit_action=audit_action,
            request_id=request_id,
            edited_artifact=edited_artifact,
        )
        distribution, receipt = await self._distribute(updated)
        updated = await self._store_receipt(updated, receipt)
        notified = await self._notify(updated, decided, state)
        return ReviewDecision(
            task=updated,
            item=decided,
            distribution=distribution,
            distribution_receipt=receipt,
            notified=notified,
        )

    async def reject(
        self,
        *,
        principal: Principal,
        task_id: str,
        feedback: str = "",
        rerun: bool = False,
        request_id: str = "",
    ) -> ReviewDecision:
        task = await self._owned_succeeded(principal, task_id)
        self._require_decider(task, principal)
        item = await self._ensure_item(task)
        self._require_pending(task, item)
        now = self._repos.clock()
        rejected = task.with_review("rejected", now)
        decided = item.with_decision(
            "rejected", now, rejected_at=now, rejection_feedback=feedback
        )
        rerun_plan = self._rerun_plan(task, principal, feedback, now) if rerun else None
        async with self._repos.transaction():
            await self._repos.tasks.save(rejected)
            await self._save_item(decided)
            await self._append_action(
                action="reject",
                task=rejected,
                principal=principal,
                request_id=request_id,
                feedback=feedback,
                rerun=bool(rerun),
                rerun_task_id=rerun_plan[0].id if rerun_plan else None,
            )
            await self._audit_decision(
                task=rejected,
                item=decided,
                principal=principal,
                action="review.rejected",
                request_id=request_id,
                extra={"feedback": feedback, "rerun": bool(rerun)},
            )
            await self._append_outbox(
                "review.rejected", rejected, principal, now, request_id
            )
            if rerun_plan is not None:
                await self._persist_rerun(
                    rerun_plan, principal, rejected, request_id, now
                )
        return ReviewDecision(
            task=rejected,
            item=decided,
            rerun_task_id=rerun_plan[0].id if rerun_plan else None,
        )

    # -- decision internals ------------------------------------------------
    async def _record_decision(
        self,
        *,
        task: Task,
        item: ReviewItem,
        principal: Principal,
        action: str,
        audit_action: str,
        request_id: str,
        edited_artifact: str | None,
    ) -> None:
        now = task.updated_at
        async with self._repos.transaction():
            await self._repos.tasks.save(task)
            await self._save_item(item)
            await self._append_action(
                action=action,
                task=task,
                principal=principal,
                request_id=request_id,
                edited_artifact=edited_artifact,
            )
            await self._audit_decision(
                task=task,
                item=item,
                principal=principal,
                action=audit_action,
                request_id=request_id,
            )
            await self._append_outbox(
                audit_action, task, principal, now, request_id
            )

    async def _save_item(self, item: ReviewItem) -> None:
        store = self._repos.review_items
        if store is None:
            raise UpstreamError("review item store is not configured")
        await store.save(item)

    async def _append_action(
        self,
        *,
        action: str,
        task: Task,
        principal: Principal,
        request_id: str,
        feedback: str = "",
        rerun: bool = False,
        rerun_task_id: str | None = None,
        edited_artifact: str | None = None,
    ) -> None:
        store = self._repos.review_actions
        if store is None:
            raise UpstreamError("review action store is not configured")
        await store.append(
            ReviewAction(
                id=uuid.uuid4().hex,
                tenant_id=task.tenant_id,
                owner_uid=task.owner_uid,
                task_id=task.id,
                actor_uid=principal.uid,
                action=action,  # type: ignore[arg-type]
                feedback=feedback,
                rerun=rerun,
                rerun_task_id=rerun_task_id,
                edited_artifact=edited_artifact,
                request_id=request_id,
                created_at=task.updated_at,
            )
        )

    async def _audit_decision(
        self,
        *,
        task: Task,
        item: ReviewItem,
        principal: Principal,
        action: str,
        request_id: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "task_id": task.id,
            "owner_uid": task.owner_uid,
            "review_state": task.review_state,
            "risk_level": item.risk_level,
        }
        payload.update(extra or {})
        await self._audit.append(
            tenant_id=task.tenant_id,
            actor=principal.uid,
            action=action,
            resource_type="task",
            resource_id=task.id,
            payload=payload,
            request_id=request_id,
        )

    async def _append_outbox(
        self,
        topic: str,
        task: Task,
        principal: Principal,
        now: datetime,
        request_id: str,
    ) -> None:
        await self._repos.outbox.append(
            OutboxEvent(
                topic=topic,
                tenant_id=task.tenant_id,
                payload={
                    "task_id": task.id,
                    "tenant_id": task.tenant_id,
                    "owner_uid": task.owner_uid,
                    "review_state": task.review_state,
                    "actor": principal.uid,
                    "request_id": request_id,
                    "occurred_at": now.isoformat(),
                },
                created_at=now,
                request_id=request_id,
            )
        )

    # -- rerun -------------------------------------------------------------
    def _rerun_plan(
        self, task: Task, principal: Principal, feedback: str, now: datetime
    ) -> tuple[Task, Any, QueueEntry]:
        params = dict(task.params)
        params["rerun_of"] = task.id
        if feedback:
            params["review_feedback"] = feedback
        title = f"[rerun] {task.title}"[:TITLE_MAX]
        draft = Task(
            id=uuid.uuid4().hex,
            tenant_id=task.tenant_id,
            owner_uid=task.owner_uid,
            task_type=task.task_type,
            title=title,
            params=params,
            priority=task.priority,
            deadline=task.deadline,
            max_attempts=task.max_attempts,
            est_cpu=task.est_cpu,
            est_mem_gb=task.est_mem_gb,
            est_duration_s=task.est_duration_s,
            org_unit_id=task.org_unit_id,
            project_id=task.project_id,
            data_level=task.data_level,
            zone=task.zone,
            created_at=now,
            updated_at=now,
        )
        queued, event = draft.transition(
            TaskState.QUEUED, now, reason="review rerun", actor=principal.uid
        )
        entry = QueueEntry(
            task_id=queued.id,
            tenant_id=queued.tenant_id,
            priority=queued.priority,
            deadline=queued.deadline,
            enqueue_seq=int(now.timestamp()),
            queued_at=now,
            est_cpu=queued.est_cpu,
            est_mem_gb=queued.est_mem_gb,
        )
        return queued, event, entry

    async def _persist_rerun(
        self,
        plan: tuple[Task, Any, QueueEntry],
        principal: Principal,
        rejected: Task,
        request_id: str,
        now: datetime,
    ) -> None:
        rerun, event, entry = plan
        await self._repos.tasks.save(rerun)
        await self._repos.queue.enqueue(entry)
        await self._repos.events.publish(event)
        await self._audit.append(
            tenant_id=rerun.tenant_id,
            actor=principal.uid,
            action="review.rerun_requested",
            resource_type="task",
            resource_id=rerun.id,
            payload={
                "task_id": rerun.id,
                "rerun_of": rejected.id,
                "owner_uid": rerun.owner_uid,
            },
            request_id=request_id,
        )
        await self._repos.outbox.append(
            OutboxEvent(
                topic="task.submitted",
                tenant_id=rerun.tenant_id,
                payload={
                    "task_id": rerun.id,
                    "tenant_id": rerun.tenant_id,
                    "state": rerun.state.value,
                    "rerun_of": rejected.id,
                    "request_id": request_id,
                    "occurred_at": now.isoformat(),
                },
                created_at=now,
                request_id=request_id,
            )
        )

    # -- distribution / notifications --------------------------------------
    def _normalised_adoption_task(
        self,
        task: Task,
        now: datetime,
        *,
        edited_artifact: str | None = None,
    ) -> Task:
        """Force code targets to MR-only; auto-sync file artifacts to user space.

        Review tasks may carry ``adoption_distribution`` so nothing is
        delivered before a human adopts; those targets become the live
        ``distribution`` list at adoption time.  Workflow definitions store
        bare kinds (``["console", "git_push"]``); those are expanded with the
        repository coordinates from the task params.  Code tasks with no
        explicit git target always get a default MR target.

        P1-7: ``adopt-with-edits`` writes the reviewer revision into params so
        the distributor delivers the edited artifact (the original result URI
        stays available for audit/version comparison).
        """

        params = dict(task.params)
        if edited_artifact is not None:
            params["edited_artifact"] = edited_artifact
            if task.result_uri and "original_result_uri" not in params:
                params["original_result_uri"] = task.result_uri
        held_back = params.get("adoption_distribution")
        raw = (
            held_back
            if isinstance(held_back, list) and held_back
            else params.get("distribution")
        )
        coords = _repo_coordinates(params)
        normalised = _normalise_targets(raw, task, coords)
        if task.task_type in CODE_TASK_TYPES and coords is not None:
            has_git = any(target["kind"] == "git_push" for target in normalised)
            if not has_git:
                default = _git_target(coords)
                if default is not None:
                    normalised.append(default)
        # P0-6: the task's clearance decides whether files may be auto-synced.
        # L1/L2 keep the product default; L3 never auto-syncs; L4 cannot export.
        normalised = normalise_adoption_distribution(
            clearance=effective_clearance(
                clearance=task.clearance,
                data_level=task.data_level.value,
            ),
            task_type=task.task_type,
            file_task_types=FILE_TASK_TYPES,
            existing=normalised,
            default_file_prefix=f"adopted/{task.id}",
        )
        if not normalised:
            return task.model_copy(update={"params": params, "updated_at": now})
        params["distribution"] = normalised
        return task.model_copy(update={"params": params, "updated_at": now})

    def _planned_distribution(self, task: Task) -> list[dict[str, Any]]:
        """Read-only view of the targets adoption would deliver to."""

        try:
            normalised = self._normalised_adoption_task(task, task.updated_at)
            targets = distribution_targets_from_params(normalised.params)
        except Exception:  # noqa: BLE001 - malformed targets must not break reads
            return []
        return [target.model_dump(mode="json") for target in targets]

    async def _distribute(
        self, task: Task
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Run distribution and return (raw records, receipt entries).

        Distribution never blocks an already-committed adoption: failures are
        audited and surfaced as a failed receipt so the workbench can show the
        reviewer exactly what was not delivered.
        """

        if self._distributor is None:
            return [], []
        try:
            distribute = getattr(self._distributor, "distribute", None)
            if callable(distribute):
                records = await distribute(task.id)
            else:
                plan = getattr(self._distributor, "plan", None)
                execute = getattr(self._distributor, "execute", None)
                if not callable(plan) or not callable(execute):
                    return [], []
                records = [await execute(record.id) for record in await plan(task)]
            return (
                [_record_dict(record) for record in records],
                [_receipt_entry(record) for record in records],
            )
        except Exception as exc:  # noqa: BLE001 - adoption already committed
            message = str(exc)[:500] or type(exc).__name__
            logger.exception("adoption distribution failed", task_id=task.id)
            await self._audit.append(
                tenant_id=task.tenant_id,
                actor=task.owner_uid,
                action="review.distribution_failed",
                resource_type="task",
                resource_id=task.id,
                payload={
                    "task_id": task.id,
                    "error": type(exc).__name__,
                    "message": message,
                },
            )
            return [], [_failure_receipt(message)]

    async def _store_receipt(
        self, task: Task, receipt: list[dict[str, Any]]
    ) -> Task:
        """Write delivery receipts back onto the task (and thus the review item)."""

        if not receipt:
            return task
        params = dict(task.params)
        params["distribution_receipt"] = receipt
        updated = task.model_copy(update={"params": params})
        try:
            await self._repos.tasks.save(updated)
        except Exception:  # noqa: BLE001 - delivery already happened
            logger.exception("failed to persist distribution receipt", task_id=task.id)
            return task
        return updated

    async def _notify(
        self, task: Task, item: ReviewItem, state: str
    ) -> bool:
        if self._notifications is None:
            return False
        try:
            return await self._notifications.notify_event(
                task.owner_uid,
                f"review.{state}",
                {
                    "task_id": task.id,
                    "tenant_id": task.tenant_id,
                    "task_type": task.task_type.value,
                    "state": state,
                    "review_state": state,
                    "risk_level": item.risk_level,
                },
            )
        except Exception:  # noqa: BLE001 - notifications never block review
            logger.warning("review notification failed", task_id=task.id)
            return False

    # -- guards / materialisation -----------------------------------------
    async def _owned_succeeded(self, principal: Principal, task_id: str) -> Task:
        task = await self._repos.tasks.get(task_id)
        if task is None or not can_view_review(
            clearance=effective_clearance(
                clearance=task.clearance,
                data_level=task.data_level.value,
            ),
            owner_uid=task.owner_uid,
            reviewer_uid=task.reviewer_uid,
            actor_uid=principal.uid,
        ):
            raise NotFound("review item not found")
        if task.state is not TaskState.SUCCEEDED:
            raise NotFound("review item not found")
        return task

    @staticmethod
    def _require_decider(task: Task, principal: Principal) -> None:
        """L3/L4 decisions require the independent reviewer, never the owner."""

        if can_decide_review(
            clearance=effective_clearance(
                clearance=task.clearance,
                data_level=task.data_level.value,
            ),
            owner_uid=task.owner_uid,
            reviewer_uid=task.reviewer_uid,
            actor_uid=principal.uid,
        ):
            return
        raise ForbiddenError(
            "high-clearance review requires the independent reviewer",
            code="REVIEWER_REQUIRED",
        )

    @staticmethod
    def _require_pending(task: Task, item: ReviewItem) -> None:
        if (
            item.state != "pending"
            or task.review_state in DECIDED_REVIEW_STATES
        ):
            raise Conflict(
                "review item has already been decided",
                code="invalid_transition",
            )

    async def _ensure_item(self, task: Task) -> ReviewItem:
        store = self._repos.review_items
        if store is None:
            raise UpstreamError("review item store is not configured")
        existing = await store.get_by_task(task.id)
        if existing is not None:
            return existing
        cache = await self._artifact_cache(task)
        created = task.finished_at or task.updated_at
        item = ReviewItem(
            id=uuid.uuid4().hex,
            tenant_id=task.tenant_id,
            owner_uid=task.owner_uid,
            task_id=task.id,
            task_type=task.task_type,
            title=task.title,
            artifact_uri=task.result_uri,
            diff_summary=_diff_summary(task, cache),
            ai_self_review=_ai_self_review(task, cache),
            risk_level=_risk_level(task),
            state=task.review_state or "pending",
            created_at=created,
            updated_at=created,
        )
        await store.save(item)
        return item

    async def _has_artifact(self, task: Task) -> bool:
        if task.result_uri:
            return True
        return bool(self._cached_artifacts(await self._artifact_cache(task)))

    async def _document_preview(self, task: Task) -> str | None:
        """Preview text for document/data artifacts (code cards get null)."""

        if task.task_type not in FILE_TASK_TYPES:
            return None
        cache = await self._artifact_cache(task)
        if cache is not None:
            for key in ("document_preview", "preview", "content", "text"):
                value = cache.get(key)
                if isinstance(value, str) and value.strip():
                    return value[:10_000]
            for row in self._cached_artifacts(cache):
                for key in ("preview", "content", "document_preview", "text"):
                    value = row.get(key)
                    if isinstance(value, str) and value.strip():
                        return value[:10_000]
        for key in ("document_preview", "preview"):
            value = task.params.get(key)
            if isinstance(value, str) and value.strip():
                return value[:10_000]
        return None

    async def _artifact_cache(self, task: Task) -> dict[str, Any] | None:
        key = f"{self._settings.task_artifact_cache_prefix}{task.id}"
        try:
            cached = await self._repos.cache.get_json(key)
        except Exception:  # noqa: BLE001 - cache outage degrades to task fields
            return None
        return cached if isinstance(cached, dict) else None

    @staticmethod
    def _cached_artifacts(cache: dict[str, Any] | None) -> list[dict[str, Any]]:
        if not cache:
            return []
        rows = cache.get("artifacts")
        if not isinstance(rows, list):
            return []
        return [row for row in rows if isinstance(row, dict)]


def _parse_repo_url(value: str) -> tuple[str, str] | None:
    """Extract (host, repo path) from https or scp-style git URLs."""

    text = value.strip()
    if text.startswith("git@") and ":" in text:
        host, _, path = text[4:].partition(":")
    elif "://" in text:
        parsed = urlsplit(text)
        host, path = parsed.hostname or "", parsed.path.lstrip("/")
    else:
        return None
    path = path.strip().strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if not host or not path:
        return None
    return host, path


def _param_sources(params: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    """Business params plus the pre-adaptation legacy snapshot.

    Legacy submissions persist the runtime handler shape (``repo``/``targets``)
    after ``adapt_task_params``; the original typed fields live under
    ``original_params`` so review/distribution keep their semantics.
    """

    original = params.get("original_params")
    if isinstance(original, dict):
        return (params, original)
    return (params,)


def _first_value(sources: tuple[dict[str, Any], ...], *keys: str) -> Any:
    for source in sources:
        for key in keys:
            value = source.get(key)
            if value not in (None, "", [], {}):
                return value
    return None


def _repo_coordinates(params: dict[str, Any]) -> tuple[str, str, str] | None:
    """Repository coordinates from code task params (used for default MR)."""

    sources = _param_sources(params)
    host = _first_value(sources, "git_host", "host")
    repo = _first_value(sources, "repo_path", "repository")
    branch = _first_value(sources, "branch", "ref")
    repo_url = _first_value(sources, "repo_url")
    if isinstance(repo_url, str) and repo_url.strip():
        parsed = _parse_repo_url(repo_url)
        if parsed is not None:
            host = host if isinstance(host, str) and host.strip() else parsed[0]
            repo = repo if isinstance(repo, str) and repo.strip() else parsed[1]
    if not isinstance(host, str) or not host.strip():
        return None
    if not isinstance(repo, str) or not repo.strip():
        return None
    selected = branch if isinstance(branch, str) and branch.strip() else "main"
    return host.strip(), repo.strip(), selected.strip()


def _git_target(coords: tuple[str, str, str] | None) -> dict[str, Any] | None:
    if coords is None:
        return None
    host, repo, branch = coords
    try:
        target = DistributionTarget(
            kind="git_push",
            host=host,
            repo=repo,
            branch=branch,
            create_mr=True,
        )
    except Exception:  # noqa: BLE001 - invalid repo coordinates are not deliverable
        return None
    return target.model_dump(mode="json")


def _normalise_targets(
    raw: Any, task: Task, coords: tuple[str, str, str] | None
) -> list[dict[str, Any]]:
    """Expand workflow bare kinds and force MR-only for git targets."""

    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValidationError("distribution must be a list of targets")
    normalised: list[dict[str, Any]] = []
    for item in raw:
        bare = isinstance(item, str)
        if bare:
            kind = item.strip()
            if not kind:
                continue
            item = {"kind": kind}
            if kind == "file_sync":
                item["path_prefix"] = f"adopted/{task.id}"
        if not isinstance(item, dict):
            raise ValidationError("invalid distribution target")
        candidate = dict(item)
        if candidate.get("kind") == "git_push":
            candidate["create_mr"] = True
            if coords is not None:
                for key, value in zip(("host", "repo", "branch"), coords, strict=True):
                    if not candidate.get(key):
                        candidate[key] = value
        try:
            target = DistributionTarget.model_validate(candidate)
        except Exception as exc:  # noqa: BLE001 - pydantic wraps ValidationError
            if bare:
                # Workflow definitions may declare kinds the tenant cannot
                # deliver (e.g. webhook without a URL); skip those silently.
                continue
            raise ValidationError(f"invalid distribution target: {exc}") from exc
        normalised.append(target.model_dump(mode="json"))
    return normalised


def _receipt_from_task(task: Task) -> list[dict[str, Any]]:
    raw = task.params.get("distribution_receipt")
    if not isinstance(raw, list):
        return []
    return [dict(row) for row in raw if isinstance(row, dict)]


def _receipt_entry(record: Any) -> dict[str, Any]:
    """Project a DistributionRecord into the workbench receipt shape."""

    target = getattr(record, "target", None)
    kind = getattr(target, "kind", None)
    state = str(getattr(record, "state", ""))
    result_ref = getattr(record, "result_ref", None)
    entry: dict[str, Any] = {
        "distribution_id": getattr(record, "id", None),
        "kind": kind,
        "state": state,
        "result_ref": result_ref,
        "target": target.model_dump(mode="json") if target is not None else None,
        "attempts": getattr(record, "attempts", 0),
        "error": getattr(record, "error", None),
        "mr_url": None,
        "commit": None,
        "uri": None,
    }
    if kind == "git_push":
        if state == "conflict_mr":
            entry["mr_url"] = result_ref
        elif state == "delivered":
            entry["commit"] = result_ref
    elif state in {"delivered", "conflict_mr"}:
        entry["uri"] = result_ref
    return entry


def _failure_receipt(message: str) -> dict[str, Any]:
    return {
        "distribution_id": None,
        "kind": None,
        "state": "failed",
        "result_ref": None,
        "target": None,
        "attempts": 0,
        "error": message,
        "mr_url": None,
        "commit": None,
        "uri": None,
    }


def _risk_level(task: Task) -> str:
    # An explicitly declared risk (task params or workflow severity) is the
    # reviewer's signal of intent and takes precedence over derived defaults.
    explicit: list[str] = []
    for key in ("risk_level", "risk", "severity"):
        raw = task.params.get(key)
        if isinstance(raw, str):
            mapped = _SEVERITY_RISK.get(raw.strip().lower())
            if mapped is not None:
                explicit.append(mapped)
    if explicit:
        return sorted(explicit, key=RISK_ORDER.get)[0]
    data_level = getattr(task.data_level, "value", str(task.data_level))
    derived = {"L1": "low", "L2": "medium", "L3": "high", "L4": "high"}.get(
        data_level, "medium"
    )
    return sorted(
        [derived, _TYPE_RISK.get(task.task_type, "medium")],
        key=RISK_ORDER.get,
    )[0]


def _diff_summary(task: Task, cache: dict[str, Any] | None) -> str:
    if cache is not None:
        for key in ("diff_summary", "change_summary", "diff", "patch"):
            value = cache.get(key)
            if isinstance(value, str) and value.strip():
                return value[:10_000]
        # Patch/diff content may be attached to individual artifacts.
        for row in ReviewService._cached_artifacts(cache):
            for key in ("diff", "patch", "preview", "content"):
                value = row.get(key)
                if isinstance(value, str) and value.strip():
                    return value[:10_000]
    for key in ("diff_summary", "change_summary", "diff", "patch"):
        value = task.params.get(key)
        if isinstance(value, str) and value.strip():
            return value[:10_000]
    value = _first_value(_param_sources(task.params), "instruction")
    if isinstance(value, str) and value.strip():
        return value[:10_000]
    rows = cache.get("artifacts") if cache else None
    artifacts = (
        [row for row in rows if isinstance(row, dict)]
        if isinstance(rows, list)
        else []
    )
    if artifacts:
        names = [str(row.get("name") or row.get("path") or "artifact") for row in artifacts]
        return f"{len(artifacts)} artifact(s): {', '.join(names[:3])}"[:10_000]
    if task.result_uri:
        return f"result at {task.result_uri}"[:10_000]
    return "no artifact produced"


def _ai_self_review(task: Task, cache: dict[str, Any] | None) -> str:
    if cache is not None:
        for key in (
            "ai_self_review",
            "self_review",
            "review_summary",
            "review",
            "summary",
        ):
            value = cache.get(key)
            if isinstance(value, str) and value.strip():
                return value[:10_000]
        # Review/report artifacts often carry the AI summary as preview text.
        for row in ReviewService._cached_artifacts(cache):
            for key in ("ai_self_review", "self_review", "summary"):
                value = row.get(key)
                if isinstance(value, str) and value.strip():
                    return value[:10_000]
            name = str(row.get("name") or row.get("path") or "").lower()
            if "review" not in name and "report" not in name:
                continue
            for key in ("preview", "content", "text"):
                value = row.get(key)
                if isinstance(value, str) and value.strip():
                    return value[:10_000]
    for key in ("ai_self_review", "self_review", "review_summary"):
        value = task.params.get(key)
        if isinstance(value, str) and value.strip():
            return value[:10_000]
    return (
        f"AI completed a {task.task_type.value} task; "
        "human confirmation is required before sharing."
    )


def _risk_flags(task: Task, item: ReviewItem) -> list[dict[str, Any]]:
    flags: list[dict[str, Any]] = []
    data_level = getattr(task.data_level, "value", str(task.data_level))
    if data_level in {"L3", "L4"}:
        flags.append(
            {
                "code": "data_level",
                "level": "high",
                "message": f"task data level is {data_level}",
            }
        )
    if task.task_type in CODE_TASK_TYPES:
        flags.append(
            {
                "code": "code_change",
                "level": item.risk_level,
                "message": "code artifacts require a human merge decision",
            }
        )
    if task.error:
        flags.append(
            {"code": "task_error", "level": "medium", "message": task.error[:300]}
        )
    if not task.result_uri:
        flags.append(
            {
                "code": "missing_result",
                "level": "medium",
                "message": "task has no result_uri; verify cached artifacts",
            }
        )
    return flags


def _record_dict(record: Any) -> dict[str, Any]:
    dump = getattr(record, "model_dump", None)
    if callable(dump):
        return dump(mode="json")
    if isinstance(record, dict):
        return dict(record)
    return {"value": str(record)}


__all__ = ["ReviewDecision", "ReviewService"]