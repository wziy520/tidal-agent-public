"""Multi-repo changeset orchestration: plan, preview, partial execute, retry.

The distributor stays the only process that talks to code hosts; this module is
the service layer behind the ``/api/v1/distribution-plans`` API.  Preview is
strictly read-only (a :class:`PreviewProvider` has no write capability), every
changeset executes and retries independently, and the plan converges to
``delivered`` / ``partial`` / ``failed``.
"""

from __future__ import annotations

import asyncio
import fnmatch
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from services.distributor.batchspec import (
    credential_repo_patterns,
    require_head_branch_prefix,
)
from services.distributor.changeset_io import (
    ArtifactPreviewProvider,
    ChangesetMetrics,
    ChangesetPusher,
    GitHostChangesetPusher,
    HostRateLimiter,
    MergeRequestFailed,
    NullChangesetMetrics,
    NullRateLimiter,
    PreviewProvider,
    PushResult,
    TokenBucketRateLimiter,
    preview_entry,
)
from services.distributor.changeset_store import MemoryChangesetStore
from services.distributor.reconcile import ChangesetStatusSource
from tidal.adapters.vault_crypto import append_audit
from tidal.changeset import (
    MAX_BATCH_TARGETS,
    MAX_CHANGESET_ATTEMPTS,
    SUCCESS_STATES,
    BatchSpec,
    Changeset,
    ChangesetRepo,
    ChangesetState,
    ChangesetTarget,
    DistributionPlan,
    PlanPreview,
    PlanPreviewEntry,
    PlanState,
    build_targets,
    changeset_id_for,
    plan_id_for,
)
from tidal.distribution import Credential
from tidal.errors import (
    Conflict,
    ForbiddenError,
    NotFound,
    TidalError,
    ValidationError,
)
from tidal.models import Task, require_aware
from tidal.ports import AuditRepo, CredentialVault, Notifier, TaskRepo

logger = logging.getLogger(__name__)

@dataclass(frozen=True)
class ExecutionReport:
    plan: DistributionPlan
    changesets: tuple[Changeset, ...]
    succeeded: int = 0
    failed: int = 0
    skipped: int = 0


class ChangesetService:
    def __init__(
        self,
        *,
        store: ChangesetRepo,
        tasks: TaskRepo,
        vault: CredentialVault,
        results: Any,
        pusher: ChangesetPusher,
        previewer: PreviewProvider | None = None,
        audit: AuditRepo | None = None,
        notifier: Notifier | None = None,
        metrics: ChangesetMetrics | None = None,
        clock: Callable[[], datetime] | None = None,
        preview_ttl_s: int = 3600,
        max_targets: int = MAX_BATCH_TARGETS,
        rate_limiter: HostRateLimiter | None = None,
        status_source: ChangesetStatusSource | None = None,
        stale_after_s: int = 86_400,
        preview_repo: Any | None = None,
    ) -> None:
        if preview_ttl_s <= 0:
            raise ValidationError("preview_ttl_s must be positive")
        self._store = store
        self._tasks = tasks
        self._vault = vault
        self._results = results
        self._pusher = pusher
        self._previewer = previewer or ArtifactPreviewProvider(results)
        self._audit = audit
        self._notifier = notifier
        self._metrics = metrics or NullChangesetMetrics()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._preview_ttl_s = preview_ttl_s
        self._max_targets = max_targets
        self._limiter = rate_limiter or NullRateLimiter()
        self._status_source = status_source
        self._stale_after_s = stale_after_s
        self._previews: dict[str, PlanPreview] = {}
        self._preview_repo = preview_repo
        self._plan_locks: dict[str, asyncio.Lock] = {}

    def _plan_lock(self, plan_id: str) -> asyncio.Lock:
        lock = self._plan_locks.get(plan_id)
        if lock is None:
            lock = asyncio.Lock()
            self._plan_locks[plan_id] = lock
        return lock

    def _now(self) -> datetime:
        return require_aware(self._clock())

    # -- plan creation ------------------------------------------------------
    async def create_plan(
        self,
        *,
        task: Task,
        owner_uid: str,
        spec: BatchSpec,
        allowed_repos: Sequence[str] | None = None,
    ) -> DistributionPlan:
        if owner_uid != task.owner_uid:
            raise ForbiddenError("distribution owner does not match task owner")
        if len(spec.repos) > self._max_targets:
            raise ValidationError("batch spec exceeds the configured target limit")
        require_head_branch_prefix(spec.head_branch_template)
        credentials = await self._vault.list(owner_uid)
        if allowed_repos is None:
            allowed_repos = credential_repo_patterns(credentials) or None
        if allowed_repos is not None:
            _check_allowlist(spec, allowed_repos)
        targets = build_targets(task_id=task.id, spec=spec, title=task.title)
        _check_branch_authorisation(targets, credentials, self._now())
        plan_id = plan_id_for(task.id, targets)
        existing = await self._store.get_plan(plan_id)
        if existing is not None:
            return existing
        now = self._now()
        plan = DistributionPlan(
            plan_id=plan_id,
            task_id=task.id,
            owner_uid=owner_uid,
            targets=targets,
            rate_limit_per_host=spec.rate_limit_per_host,
            created_at=now,
            updated_at=now,
        )
        await self._store.save_plan(plan)
        await self._audit_event(
            "distribution.plan_created",
            owner_uid,
            {"plan_id": plan_id, "task_id": task.id, "targets": len(targets)},
            now,
        )
        self._metrics.plan_state(plan.state.value)
        return plan

    # -- preview ------------------------------------------------------------
    async def preview(
        self, plan_id: str, *, owner_uid: str | None = None
    ) -> PlanPreview:
        started = time.monotonic()
        plan = await self.get_plan(plan_id, owner_uid=owner_uid)
        stateful = plan.state in {PlanState.DRAFT, PlanState.PREVIEWED}
        if not stateful and plan.state not in {PlanState.PARTIAL, PlanState.FAILED}:
            raise Conflict("plan is not previewable")
        task = await self._require_task(plan)
        now = self._now()
        previewing = plan
        if stateful:
            previewing = plan.transition(PlanState.PREVIEWING, now)
            await self._store.save_plan(previewing)
        credentials = await self._vault.list(plan.owner_uid)
        entries = await asyncio.gather(
            *(
                self._preview_entry(task, target, credentials, now)
                for target in plan.targets
            )
        )
        generated = self._now()
        preview = PlanPreview(
            plan_id=plan.plan_id,
            generated_at=generated,
            expires_at=generated + timedelta(seconds=self._preview_ttl_s),
            entries=tuple(entries),
            expected_prs=sum(1 for entry in entries if entry.error is None),
            conflicts=sum(1 for entry in entries if entry.conflict),
            errors=sum(1 for entry in entries if entry.error is not None),
            estimated_seconds=len(entries) / plan.rate_limit_per_host,
        )
        if stateful:
            previewed = previewing.transition(PlanState.PREVIEWED, generated)
            await self._store.save_plan(previewed)
        else:
            previewed = plan
        self._previews[plan.plan_id] = preview
        await self._persist_preview(preview)
        await self._audit_event(
            "changeset.previewed",
            plan.owner_uid,
            {
                "plan_id": plan.plan_id,
                "task_id": plan.task_id,
                "targets": len(entries),
                "expected_prs": preview.expected_prs,
                "conflicts": preview.conflicts,
                "errors": preview.errors,
            },
            generated,
        )
        self._metrics.preview_duration(time.monotonic() - started)
        self._metrics.plan_state(previewed.state.value)
        return preview

    async def _preview_entry(
        self,
        task: Task,
        target: ChangesetTarget,
        credentials: list[Credential],
        now: datetime,
    ) -> PlanPreviewEntry:
        credential, repo_covered = _credential_for_target(credentials, target, now)
        if credential is None:
            return preview_entry(
                target,
                error="outside_credential_scope" if repo_covered else "no_credential",
            )
        try:
            return await self._previewer.summarize(task=task, target=target)
        except Exception:  # noqa: BLE001 - one repo never fails the preview
            logger.warning("changeset preview failed", extra={"repo": target.repo})
            return preview_entry(target, error="preview_failed")

    # -- execute ------------------------------------------------------------
    async def execute(
        self, plan_id: str, *, owner_uid: str | None = None
    ) -> ExecutionReport:
        # One executor per plan: concurrent calls re-read the plan inside the
        # lock, so the loser observes EXECUTING/DELIVERED and never re-pushes.
        async with self._plan_lock(plan_id):
            plan = await self.get_plan(plan_id, owner_uid=owner_uid)
            return await self._execute_locked(plan)

    async def _execute_locked(self, plan: DistributionPlan) -> ExecutionReport:
        if plan.state not in {
            PlanState.PREVIEWED,
            PlanState.PARTIAL,
            PlanState.FAILED,
        }:
            raise Conflict("plan must be previewed before execution")
        preview = await self._load_preview(plan.plan_id)
        if preview is None:
            raise Conflict("preview_required")
        if preview.expired(self._now()):
            await self._drop_preview(plan.plan_id)
            raise Conflict("preview_expired")
        if preview.errors:
            raise Conflict("preview_has_permission_errors")
        task = await self._require_task(plan)
        now = self._now()
        plan = plan.transition(PlanState.EXECUTING, now)
        await self._store.save_plan(plan)
        self._metrics.plan_state(plan.state.value)

        credentials = await self._vault.list(plan.owner_uid)
        patch, patch_error = await self._load_patch(task)
        existing = {
            (cs.repo, cs.base_branch, cs.head_branch): cs
            for cs in await self._store.changesets(plan.plan_id)
        }
        results: list[Changeset] = []
        succeeded = failed = skipped = 0
        for target in plan.targets:
            key = (target.repo, target.base_branch, target.head_branch)
            cs = existing.get(key)
            if cs is None:
                cs = Changeset(
                    changeset_id=changeset_id_for(
                        plan.plan_id, target.repo, target.base_branch, target.change_hash
                    ),
                    plan_id=plan.plan_id,
                    repo=target.repo,
                    base_branch=target.base_branch,
                    head_branch=target.head_branch,
                    updated_at=self._now(),
                )
                await self._store.save_changeset(cs)
            cs, outcome = await self._execute_one(
                plan, task, target, cs, credentials, patch, patch_error
            )
            results.append(cs)
            succeeded += outcome == "succeeded"
            failed += outcome == "failed"
            skipped += outcome == "skipped"
        final = await self._converge(plan, results)
        await self._notify(final, results)
        return ExecutionReport(
            plan=final,
            changesets=tuple(results),
            succeeded=succeeded,
            failed=failed,
            skipped=skipped,
        )

    async def _execute_one(
        self,
        plan: DistributionPlan,
        task: Task,
        target: ChangesetTarget,
        cs: Changeset,
        credentials: list[Credential],
        patch: bytes | None,
        patch_error: str | None,
    ) -> tuple[Changeset, str]:
        if cs.state in SUCCESS_STATES:
            return cs, "skipped"
        if cs.state is ChangesetState.FAILED and cs.attempts >= MAX_CHANGESET_ATTEMPTS:
            return cs, "skipped"
        if cs.state not in {
            ChangesetState.PENDING,
            ChangesetState.PREVIEWED,
            ChangesetState.QUEUED,
            ChangesetState.FAILED,
        }:
            return cs, "skipped"
        now = self._now()
        if cs.state is not ChangesetState.QUEUED:
            cs = cs.transition(ChangesetState.QUEUED, now)
            await self._store.save_changeset(cs)
        credential, repo_covered = _credential_for_target(credentials, target, now)
        if credential is None:
            reason = "outside_credential_scope" if repo_covered else "no_credential"
            return await self._fail(plan, cs, reason), "failed"
        # Defence in depth: never reach the network for an out-of-scope branch.
        if not _target_in_scope(credential.scope, target):
            return await self._fail(plan, cs, "outside_credential_scope"), "failed"
        if patch is None:
            return await self._fail(
                plan, cs, patch_error or "task has no result"
            ), "failed"
        resume = getattr(self._pusher, "resume_merge_request", None)
        if (
            cs.state in {ChangesetState.FAILED, ChangesetState.QUEUED}
            and cs.commit_sha
            and resume is not None
        ):
            return await self._resume_mr(
                plan, task, target, cs, credential, patch, resume
            )
        await self._limiter.acquire(credential.host)
        now = self._now()
        cs = cs.transition(ChangesetState.EXECUTING, now)
        await self._store.save_changeset(cs)
        self._metrics.changeset_state(cs.state.value)
        try:
            async with self._vault.use(
                credential.id, task_id=task.id, owner_uid=task.owner_uid
            ) as secret:
                result = await self._pusher.push(
                    task=task,
                    target=target,
                    patch=patch,
                    secret=secret,
                    draft=target.draft,
                )
        except MergeRequestFailed as exc:
            # The branch already landed; retry must not re-push it.
            failed = cs.transition(
                ChangesetState.FAILED,
                self._now(),
                error="merge_request_failed",
                commit_sha=exc.commit_sha,
            )
            await self._store.save_changeset(failed)
            await self._audit_event(
                "changeset.failed",
                plan.owner_uid,
                {
                    "plan_id": failed.plan_id,
                    "changeset_id": failed.changeset_id,
                    "repo": failed.repo,
                    "state": failed.state.value,
                    "attempts": failed.attempts,
                    "reason": "merge_request_failed",
                    "commit_sha": exc.commit_sha,
                },
                self._now(),
            )
            self._metrics.changeset_state(failed.state.value)
            return failed, "failed"
        except TidalError as exc:
            return await self._fail(plan, cs, exc.message or exc.code), "failed"
        except Exception:  # noqa: BLE001 - never leak internals into the plan
            logger.exception("changeset push failed", extra={"repo": target.repo})
            return await self._fail(plan, cs, "changeset push failed"), "failed"
        if result.pr_url is None and result.commit_sha is None:
            return await self._fail(plan, cs, "changeset produced no result"), "failed"
        opened = cs.transition(
            ChangesetState.OPEN,
            self._now(),
            commit_sha=result.commit_sha,
            pr_url=result.pr_url,
        )
        await self._store.save_changeset(opened)
        await self._audit_event(
            "changeset.opened",
            plan.owner_uid,
            {
                "plan_id": plan.plan_id,
                "changeset_id": opened.changeset_id,
                "task_id": plan.task_id,
                "repo": opened.repo,
                "state": opened.state.value,
                "attempts": opened.attempts,
                "conflict": result.conflict,
                "pr_url": opened.pr_url,
            },
            self._now(),
        )
        self._metrics.changeset_state(opened.state.value)
        return opened, "succeeded"

    async def _resume_mr(
        self,
        plan: DistributionPlan,
        task: Task,
        target: ChangesetTarget,
        cs: Changeset,
        credential: Credential,
        patch: bytes,
        resume,
    ) -> tuple[Changeset, str]:
        """Retry only merge-request creation for an already-pushed branch."""

        await self._limiter.acquire(credential.host)
        executing = cs.transition(ChangesetState.EXECUTING, self._now())
        await self._store.save_changeset(executing)
        self._metrics.changeset_state(executing.state.value)
        try:
            async with self._vault.use(
                credential.id, task_id=task.id, owner_uid=task.owner_uid
            ) as secret:
                result = await resume(
                    task=task,
                    target=target,
                    patch=patch,
                    secret=secret,
                    draft=target.draft,
                )
        except TidalError as exc:
            return await self._fail(plan, executing, exc.message or exc.code), "failed"
        except Exception:  # noqa: BLE001 - never leak internals into the plan
            logger.exception("merge request retry failed", extra={"repo": target.repo})
            return await self._fail(
                plan, executing, "merge request retry failed"
            ), "failed"
        if result.pr_url is None:
            return await self._fail(
                plan, executing, "merge request produced no result"
            ), "failed"
        opened = executing.transition(
            ChangesetState.OPEN,
            self._now(),
            commit_sha=cs.commit_sha,
            pr_url=result.pr_url,
        )
        await self._store.save_changeset(opened)
        await self._audit_event(
            "changeset.opened",
            plan.owner_uid,
            {
                "plan_id": plan.plan_id,
                "changeset_id": opened.changeset_id,
                "task_id": plan.task_id,
                "repo": opened.repo,
                "state": opened.state.value,
                "attempts": opened.attempts,
                "resumed_merge_request": True,
                "pr_url": opened.pr_url,
            },
            self._now(),
        )
        self._metrics.changeset_state(opened.state.value)
        return opened, "succeeded"

    async def _fail(
        self, plan: DistributionPlan, cs: Changeset, error: str
    ) -> Changeset:
        failed = cs.transition(ChangesetState.FAILED, self._now(), error=error)
        await self._store.save_changeset(failed)
        await self._audit_event(
            "changeset.failed",
            plan.owner_uid,
            {
                "plan_id": failed.plan_id,
                "changeset_id": failed.changeset_id,
                "repo": failed.repo,
                "state": failed.state.value,
                "attempts": failed.attempts,
                "reason": error,
            },
            self._now(),
        )
        self._metrics.changeset_state(failed.state.value)
        return failed

    async def _converge(
        self, plan: DistributionPlan, changesets: list[Changeset]
    ) -> DistributionPlan:
        final = _plan_state_for(changesets)
        now = self._now()
        if plan.state is final:
            return plan
        converged = plan.transition(final, now)
        await self._store.save_plan(converged)
        await self._audit_event(
            f"distribution.{final.value}",
            plan.owner_uid,
            {
                "plan_id": plan.plan_id,
                "task_id": plan.task_id,
                "state": final.value,
                "succeeded": sum(1 for cs in changesets if cs.state in SUCCESS_STATES),
                "failed": sum(
                    1 for cs in changesets if cs.state is ChangesetState.FAILED
                ),
            },
            now,
        )
        self._metrics.plan_state(final.value)
        return converged

    # -- retry / cancel -----------------------------------------------------
    async def retry_changeset(
        self, changeset_id: str, *, owner_uid: str | None = None
    ) -> Changeset:
        cs = await self._store.get_changeset(changeset_id)
        if cs is None:
            raise NotFound("changeset not found")
        plan = await self.get_plan(cs.plan_id, owner_uid=owner_uid)
        if plan.state in {PlanState.CANCELLED, PlanState.DELIVERED}:
            raise Conflict("plan is not retryable")
        if cs.state is not ChangesetState.FAILED:
            raise Conflict("only failed changesets can be retried")
        if cs.attempts >= MAX_CHANGESET_ATTEMPTS:
            raise Conflict("changeset retry budget exhausted")
        task = await self._require_task(plan)
        target = next(
            (
                t
                for t in plan.targets
                if t.repo == cs.repo
                and t.base_branch == cs.base_branch
                and t.head_branch == cs.head_branch
            ),
            None,
        )
        if target is None:
            raise ValidationError("changeset target is no longer in the plan")
        now = self._now()
        queued = cs.transition(ChangesetState.QUEUED, now)
        await self._store.save_changeset(queued)
        await self._audit_event(
            "changeset.retried",
            plan.owner_uid,
            {"plan_id": plan.plan_id, "changeset_id": queued.changeset_id,
             "repo": queued.repo, "attempts": queued.attempts},
            now,
        )
        self._metrics.retry(queued.repo)
        credentials = await self._vault.list(plan.owner_uid)
        patch, patch_error = await self._load_patch(task)
        retried, _outcome = await self._execute_one(
            plan, task, target, queued, credentials, patch, patch_error
        )
        if plan.state in {PlanState.PARTIAL, PlanState.FAILED}:
            executing = plan.transition(PlanState.EXECUTING, self._now())
            await self._store.save_plan(executing)
            all_changesets = await self._store.changesets(plan.plan_id)
            await self._converge(executing, all_changesets)
        return retried

    async def cancel(
        self, plan_id: str, *, owner_uid: str | None = None
    ) -> DistributionPlan:
        plan = await self.get_plan(plan_id, owner_uid=owner_uid)
        if plan.state in {PlanState.EXECUTING, PlanState.DELIVERED, PlanState.CANCELLED}:
            raise Conflict("plan cannot be cancelled in its current state")
        now = self._now()
        for cs in await self._store.changesets(plan_id):
            if cs.state in {
                ChangesetState.PENDING,
                ChangesetState.PREVIEWING,
                ChangesetState.PREVIEWED,
                ChangesetState.QUEUED,
                ChangesetState.FAILED,
            }:
                skipped = cs.transition(ChangesetState.SKIPPED, now)
                await self._store.save_changeset(skipped)
                await self._audit_event(
                    "changeset.skipped",
                    plan.owner_uid,
                    {"plan_id": plan_id, "changeset_id": cs.changeset_id,
                     "repo": cs.repo},
                    now,
                )
                self._metrics.changeset_state(skipped.state.value)
        cancelled = plan.transition(PlanState.CANCELLED, now)
        await self._store.save_plan(cancelled)
        await self._drop_preview(plan_id)
        await self._audit_event(
            "distribution.cancelled",
            plan.owner_uid,
            {"plan_id": plan_id, "task_id": plan.task_id},
            now,
        )
        self._metrics.plan_state(cancelled.state.value)
        return cancelled

    # -- reads / reconcile --------------------------------------------------
    async def get_plan(
        self, plan_id: str, *, owner_uid: str | None = None
    ) -> DistributionPlan:
        plan = await self._store.get_plan(plan_id)
        if plan is None:
            raise NotFound("distribution plan not found")
        if owner_uid is not None and plan.owner_uid != owner_uid:
            raise ForbiddenError("distribution plan is bound to another owner")
        return plan

    async def changesets(
        self, plan_id: str, *, owner_uid: str | None = None
    ) -> list[Changeset]:
        await self.get_plan(plan_id, owner_uid=owner_uid)
        return await self._store.changesets(plan_id)

    async def load_task(self, task_id: str) -> Task:
        task = await self._tasks.get(task_id)
        if task is None:
            raise NotFound("task not found")
        return task

    def cached_preview(self, plan_id: str) -> PlanPreview | None:
        return self._previews.get(plan_id)

    async def _persist_preview(self, preview: PlanPreview) -> None:
        if self._preview_repo is None:
            return
        try:
            await self._preview_repo.save_preview(preview)
        except Exception:  # noqa: BLE001 - preview remains usable in-process
            logger.warning(
                "preview persistence failed", extra={"plan_id": preview.plan_id}
            )

    async def _load_preview(self, plan_id: str) -> PlanPreview | None:
        preview = self._previews.get(plan_id)
        if preview is not None or self._preview_repo is None:
            return preview
        try:
            preview = await self._preview_repo.get_preview(plan_id)
        except Exception:  # noqa: BLE001 - treated as missing
            logger.warning("preview load failed", extra={"plan_id": plan_id})
            return None
        if preview is not None:
            self._previews[plan_id] = preview
        return preview

    async def _drop_preview(self, plan_id: str) -> None:
        self._previews.pop(plan_id, None)
        if self._preview_repo is None:
            return
        try:
            await self._preview_repo.delete_preview(plan_id)
        except Exception:  # noqa: BLE001 - expiry still enforced in memory
            logger.warning("preview delete failed", extra={"plan_id": plan_id})

    async def reconcile(self, plan_id: str) -> Any:
        if self._status_source is None:
            raise ValidationError("changeset status source is not configured")
        from services.distributor.reconcile import ChangesetReconciler

        reconciler = ChangesetReconciler(
            self._store,
            self._status_source,
            clock=self._clock,
            notifier=self._notifier,
            audit=self._audit,
            stale_after_s=self._stale_after_s,
        )
        return await reconciler.reconcile_plan(plan_id)

    # -- helpers ------------------------------------------------------------
    async def _require_task(self, plan: DistributionPlan) -> Task:
        task = await self._tasks.get(plan.task_id)
        if task is None:
            raise NotFound("task not found")
        if task.owner_uid != plan.owner_uid:
            raise ForbiddenError("distribution owner does not match task owner")
        if not task.is_terminal:
            raise Conflict("task is not terminal")
        return task

    async def _load_patch(self, task: Task) -> tuple[bytes | None, str | None]:
        override = getattr(task, "result_override_bytes", None)
        edited = override() if callable(override) else None
        if edited is not None:
            return edited, None
        if not task.result_uri:
            return None, "task has no result"
        try:
            return await self._results.get(task.result_uri), None
        except Exception:  # noqa: BLE001 - reported per changeset, never raised
            logger.exception("distribution result read failed", extra={"task_id": task.id})
            return None, "task result unavailable"

    async def _notify(
        self, plan: DistributionPlan, changesets: list[Changeset]
    ) -> None:
        if self._notifier is None:
            return
        teams: dict[str, dict[str, int]] = {}
        for cs in changesets:
            team = teams.setdefault(
                cs.repo.split("/", 1)[0], {"succeeded": 0, "failed": 0, "skipped": 0}
            )
            if cs.state in SUCCESS_STATES:
                team["succeeded"] += 1
            elif cs.state is ChangesetState.FAILED:
                team["failed"] += 1
            else:
                team["skipped"] += 1
        payload = {
            "plan_id": plan.plan_id,
            "task_id": plan.task_id,
            "state": plan.state.value,
            "teams": teams,
        }
        try:
            await self._notifier.notify(
                plan.owner_uid, f"changeset.{plan.state.value}", payload
            )
        except Exception:  # noqa: BLE001 - notifications never block delivery
            logger.warning(
                "changeset notification failed", extra={"plan_id": plan.plan_id}
            )

    async def _audit_event(
        self, action: str, actor: str, payload: dict[str, Any], now: datetime
    ) -> None:
        await append_audit(self._audit, action, actor, payload, now=now)


def _plan_state_for(changesets: list[Changeset]) -> PlanState:
    if not changesets:
        return PlanState.FAILED
    succeeded = sum(1 for cs in changesets if cs.state in SUCCESS_STATES)
    if succeeded == len(changesets):
        return PlanState.DELIVERED
    if succeeded == 0:
        return PlanState.FAILED
    return PlanState.PARTIAL


def _check_allowlist(spec: BatchSpec, allowed_repos: Sequence[str]) -> None:
    patterns = tuple(p.strip() for p in allowed_repos if p and p.strip())
    for repo in spec.repos:
        if not any(fnmatch.fnmatchcase(repo, pattern) for pattern in patterns):
            raise ForbiddenError(f"repository is not allowed by owner credentials: {repo}")


def _patterns_match(branch: str, value: Any) -> bool:
    if isinstance(value, str):
        return fnmatch.fnmatchcase(branch, value)
    if isinstance(value, (list, tuple)):
        return any(
            isinstance(pattern, str) and fnmatch.fnmatchcase(branch, pattern)
            for pattern in value
        )
    return False


def _head_in_scope(scope: dict[str, Any], branch: str) -> bool:
    return _patterns_match(branch, scope.get("branch")) or _patterns_match(
        branch, scope.get("branches")
    )


def _base_in_scope(scope: dict[str, Any], branch: str) -> bool:
    if "base_branch" not in scope and "base_branches" not in scope:
        return True
    return _patterns_match(branch, scope.get("base_branch")) or _patterns_match(
        branch, scope.get("base_branches")
    )


def _target_in_scope(scope: dict[str, Any], target: ChangesetTarget) -> bool:
    return _head_in_scope(scope, target.head_branch) and _base_in_scope(
        scope, target.base_branch
    )


def _repo_covered(scope: dict[str, Any], repo: str) -> bool:
    return _patterns_match(repo, scope.get("repo")) or _patterns_match(
        repo, scope.get("repos")
    )


def _eligible_credentials(
    credentials: list[Credential], repo: str, now: datetime
) -> list[Credential]:
    candidates = [
        credential
        for credential in credentials
        if credential.purpose.value == "git_push"
        and credential.status == "active"
        and (credential.expires_at is None or credential.expires_at > now)
        and _repo_covered(credential.scope, repo)
    ]
    candidates.sort(key=lambda item: (item.created_at, item.id))
    return candidates


def _credential_for_target(
    credentials: list[Credential], target: ChangesetTarget, now: datetime
) -> tuple[Credential | None, bool]:
    """Return ``(credential, repo_covered)`` where branch scope is enforced."""

    candidates = _eligible_credentials(credentials, target.repo, now)
    for credential in candidates:
        if _target_in_scope(credential.scope, target):
            return credential, True
    return None, bool(candidates)


def _check_branch_authorisation(
    targets: Sequence[ChangesetTarget],
    credentials: list[Credential],
    now: datetime,
) -> None:
    """Fail closed at plan time when a repo credential exists but branches do not.

    Plans with no credential at all are still created so the preview can
    report ``no_credential`` per target; execution re-checks both repo and
    branch scope before any network call.
    """

    for target in targets:
        candidates = _eligible_credentials(credentials, target.repo, now)
        if candidates and not any(
            _target_in_scope(credential.scope, target) for credential in candidates
        ):
            raise ForbiddenError(
                f"target {target.repo}@{target.head_branch} is outside the "
                "credential branch scope"
            )


__all__ = [
    "ArtifactPreviewProvider",
    "ChangesetMetrics",
    "ChangesetPusher",
    "ChangesetService",
    "ChangesetStatusSource",
    "ExecutionReport",
    "GitHostChangesetPusher",
    "HostRateLimiter",
    "MemoryChangesetStore",
    "NullChangesetMetrics",
    "NullRateLimiter",
    "PreviewProvider",
    "PushResult",
    "TokenBucketRateLimiter",
]
