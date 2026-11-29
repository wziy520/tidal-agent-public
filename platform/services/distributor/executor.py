"""Distribution executor: state machine, retries, owner binding and audit."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.parse import urlsplit

from services.distributor.filesync import FileSyncExecutor
from services.distributor.gitproxy import GitPushProxy
from services.distributor.planner import DistributionPlanner
from services.distributor.store import DistributionStore
from services.distributor.webhook import WebhookSender
from tidal.adapters.vault_crypto import append_audit
from tidal.distribution import (
    MAX_DISTRIBUTION_ATTEMPTS,
    Credential,
    CredentialPurpose,
    DistributionRecord,
)
from tidal.errors import Conflict, ForbiddenError, NotFound, TidalError, UpstreamError
from tidal.models import Task, require_aware
from tidal.ports import AuditRepo, CredentialVault, Notifier, TaskRepo

logger = logging.getLogger(__name__)

WEBHOOK_EVENT = "distribution.webhook"


class DistributionMetrics(Protocol):
    def distribution(self, kind: str, state: str) -> None: ...
    def attempt(self, kind: str) -> None: ...
    def notifier_failure(self) -> None: ...


class NullDistributionMetrics:
    def distribution(self, kind: str, state: str) -> None:  # noqa: ARG002
        return None

    def attempt(self, kind: str) -> None:  # noqa: ARG002
        return None

    def notifier_failure(self) -> None:
        return None


class DistributionExecutor:
    def __init__(
        self,
        *,
        store: DistributionStore,
        tasks: TaskRepo,
        vault: CredentialVault,
        planner: DistributionPlanner,
        git: GitPushProxy,
        files: FileSyncExecutor,
        webhooks: WebhookSender,
        audit: AuditRepo | None = None,
        notifier: Notifier | None = None,
        metrics: DistributionMetrics | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._tasks = tasks
        self._vault = vault
        self._planner = planner
        self._git = git
        self._files = files
        self._webhooks = webhooks
        self._audit = audit
        self._notifier = notifier
        self._metrics = metrics or NullDistributionMetrics()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._locks: dict[str, asyncio.Lock] = {}
        self._lock_users: dict[str, int] = {}
        self._locks_guard = asyncio.Lock()

    def _now(self) -> datetime:
        return require_aware(self._clock())

    async def _lock_for(self, record_id: str) -> asyncio.Lock:
        async with self._locks_guard:
            lock = self._locks.get(record_id)
            if lock is None:
                lock = asyncio.Lock()
                self._locks[record_id] = lock
            self._lock_users[record_id] = self._lock_users.get(record_id, 0) + 1
            return lock

    async def _release_lock(self, record_id: str, lock: asyncio.Lock) -> None:
        async with self._locks_guard:
            remaining = self._lock_users.get(record_id, 1) - 1
            if remaining <= 0:
                self._lock_users.pop(record_id, None)
                if not lock.locked():
                    self._locks.pop(record_id, None)
            else:
                self._lock_users[record_id] = remaining

    async def execute(self, record_id: str) -> DistributionRecord:
        if await self._store.get(record_id) is None:
            raise NotFound("distribution not found")
        lock = await self._lock_for(record_id)
        try:
            async with lock:
                return await self._execute_locked(record_id)
        finally:
            await self._release_lock(record_id, lock)

    async def _execute_locked(self, record_id: str) -> DistributionRecord:
        record = await self._store.get(record_id)
        if record is None:
            raise NotFound("distribution not found")
        if record.state in {"delivered", "conflict_mr"}:
            return record
        if record.state == "distributing":
            raise Conflict("distribution is already in progress")
        if (
            record.state == "failed"
            and record.attempts >= MAX_DISTRIBUTION_ATTEMPTS
        ):
            raise Conflict("distribution retry budget exhausted")
        task = await self._tasks.get(record.task_id)
        if task is not None and not task.is_terminal:
            raise Conflict("task is not terminal")
        started = record.transition("distributing", self._now())
        await self._audit_record("distribution.started", started)
        await self._store.save(started)
        self._metrics.attempt(started.target.kind)
        if task is None:
            return await self._fail(
                started, "task not found", {"owner_bind_verified": False}
            )
        if task.owner_uid != started.owner_uid:
            return await self._fail(
                started,
                "owner binding mismatch",
                {"owner_bind_verified": False},
            )
        try:
            state, result_ref, details = await self._dispatch(task, started)
        except TidalError as exc:
            return await self._fail(started, exc.message or exc.code)
        except Exception:  # noqa: BLE001 - never leak internals
            logger.exception(
                "distribution failed", extra={"distribution_id": started.id}
            )
            return await self._fail(started, "distribution failed")
        return await self._finish(started, state, result_ref, details)

    async def distribute_task(self, task_id: str) -> list[DistributionRecord]:
        task = await self._tasks.get(task_id)
        if task is None:
            raise NotFound("task not found")
        if not task.is_terminal:
            raise Conflict("task is not terminal")
        results: list[DistributionRecord] = []
        try:
            records = await self._planner.plan(task)
            for record in records:
                results.append(await self.execute(record.id))
        finally:
            revoke = getattr(self._vault, "revoke_jit_tokens", None)
            if revoke is not None:
                await revoke(task_id)
        return results

    async def _dispatch(
        self, task: Task, record: DistributionRecord
    ) -> tuple[str, str, dict[str, Any]]:
        target = record.target
        if target.kind == "console":
            return (
                "delivered",
                task.result_uri or f"console://tasks/{task.id}",
                {"owner_bind_verified": True},
            )
        if target.kind == "git_push":
            return await self._git_dispatch(task, record)
        if target.kind == "file_sync":
            return await self._file_dispatch(task, record)
        return await self._webhook_dispatch(task, record)

    @staticmethod
    def _credential_details(
        credential: Credential, *, verified: bool = True
    ) -> dict[str, Any]:
        return {
            "credential_id": credential.id,
            "host": credential.host,
            "scope": dict(credential.scope),
            "owner_bind_verified": verified,
        }

    async def _git_dispatch(
        self, task: Task, record: DistributionRecord
    ) -> tuple[str, str, dict[str, Any]]:
        credential = await self._credential(task, CredentialPurpose.GIT_PUSH, record.target.host)
        if credential is None:
            raise ForbiddenError("no git credential for host")
        details = self._credential_details(credential)
        async with self._vault.use(
            credential.id, task_id=task.id, owner_uid=task.owner_uid
        ) as secret:
            outcome = await self._git.execute(
                task=task,
                target=record.target,
                credential_scope=credential.scope,
                secret=secret,
            )
        if outcome.conflict:
            if outcome.mr_url:
                return "conflict_mr", outcome.mr_url, details
            raise UpstreamError("non-fast-forward without merge request")
        if not outcome.pushed or not outcome.commit_sha:
            raise UpstreamError("git push returned no commit")
        return "delivered", outcome.commit_sha, details

    async def _file_dispatch(
        self, task: Task, record: DistributionRecord
    ) -> tuple[str, str, dict[str, Any]]:
        if record.target.host is None:
            uri = await self._files.execute(task=task, target=record.target)
            return "delivered", uri, {"owner_bind_verified": True}
        credential = await self._credential(
            task, CredentialPurpose.FILE_SYNC, record.target.host
        )
        if credential is None:
            raise ForbiddenError("no file credential for host")
        details = self._credential_details(credential)
        async with self._vault.use(
            credential.id, task_id=task.id, owner_uid=task.owner_uid
        ) as secret:
            uri = await self._files.execute(
                task=task, target=record.target, secret=secret
            )
        return "delivered", uri, details

    async def _webhook_dispatch(
        self, task: Task, record: DistributionRecord
    ) -> tuple[str, str, dict[str, Any]]:
        url = record.target.webhook_url or ""
        host = (urlsplit(url).hostname or "").lower()
        credential = await self._credential(task, CredentialPurpose.WEBHOOK, host)
        if credential is None:
            raise ForbiddenError("no webhook credential for host")
        details = self._credential_details(credential)
        payload = {
            "task_id": task.id,
            "distribution_id": record.id,
            "result_uri": task.result_uri,
        }
        async with self._vault.use(
            credential.id, task_id=task.id, owner_uid=task.owner_uid
        ) as secret:
            await self._webhooks.send(
                url=url, event=WEBHOOK_EVENT, payload=payload, secret=secret
            )
        return "delivered", url, details

    async def _credential(
        self, task: Task, purpose: CredentialPurpose, host: str | None
    ) -> Credential | None:
        now = self._now()
        credentials = await self._vault.list(task.owner_uid)
        for credential in credentials:
            if credential.owner_uid != task.owner_uid:
                continue
            if credential.purpose != purpose or credential.status != "active":
                continue
            if credential.expires_at is not None and credential.expires_at <= now:
                continue
            if host is not None and credential.host != host:
                continue
            return credential
        return None

    async def _fail(
        self,
        record: DistributionRecord,
        error: str,
        details: dict[str, Any] | None = None,
    ) -> DistributionRecord:
        failed = record.transition("failed", self._now(), error=error)
        await self._store.save(failed)
        await self._audit_record(
            "distribution.failed", failed, reason=error, details=details
        )
        self._metrics.distribution(failed.target.kind, "failed")
        await self._notify(failed, "distribution.failed")
        return failed

    async def _finish(
        self,
        record: DistributionRecord,
        state: str,
        result_ref: str,
        details: dict[str, Any] | None = None,
    ) -> DistributionRecord:
        final = record.transition(state, self._now(), result_ref=result_ref)
        await self._store.save(final)
        await self._audit_record(f"distribution.{state}", final, details=details)
        self._metrics.distribution(final.target.kind, state)
        await self._notify(final, f"distribution.{state}")
        return final

    async def _audit_record(
        self,
        action: str,
        record: DistributionRecord,
        *,
        reason: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = dict(details or {})
        payload.update(
            {
                "distribution_id": record.id,
                "task_id": record.task_id,
                "owner_uid": record.owner_uid,
                "kind": record.target.kind,
                "state": record.state,
            }
        )
        payload.setdefault("owner_bind_verified", True)
        if record.result_ref:
            payload["result_ref"] = record.result_ref
        if reason:
            payload["reason"] = reason
        await append_audit(
            self._audit, action, record.owner_uid, payload, now=self._now()
        )

    async def _notify(self, record: DistributionRecord, event: str) -> None:
        if self._notifier is None:
            return
        payload = {
            "distribution_id": record.id,
            "task_id": record.task_id,
            "kind": record.target.kind,
            "state": record.state,
            "result_ref": record.result_ref,
            "error": record.error,
        }
        try:
            await self._notifier.notify(record.owner_uid, event, payload)
        except Exception:  # noqa: BLE001 - notifications never block delivery
            logger.warning(
                "notification failed", extra={"distribution_id": record.id, "event": event}
            )
            self._metrics.notifier_failure()