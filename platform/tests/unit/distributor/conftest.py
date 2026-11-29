"""Fixtures for distributor tests: fixed clock and in-memory stack pieces."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tidal.adapters.memory import MemoryAuditRepo, MemoryTaskRepo
from tidal.adapters.vault import (
    HostPolicy,
    LocalKMS,
    MemoryCredentialStore,
    Vault,
    window_from_task,
)
from tidal.distribution import CredentialPurpose, DistributionTarget
from tidal.models import Task, TaskType
from tidal.statemachine import TaskState

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
KEY = b"\x55" * 32


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now_value = now

    def now(self) -> datetime:
        return self.now_value

    def advance(self, **kwargs: float) -> datetime:
        self.now_value = self.now_value + timedelta(**kwargs)
        return self.now_value


class RecordingMetrics:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    def record(self, event: str, outcome: str) -> None:
        self.events.append((event, outcome))

    def distribution(self, kind: str, state: str) -> None:
        self.events.append((f"distribution:{kind}", state))

    def attempt(self, kind: str) -> None:
        self.events.append(("attempt", kind))

    def notifier_failure(self) -> None:
        self.events.append(("notifier", "failed"))

    def credential_event(self, event: str, outcome: str) -> None:
        self.events.append((event, outcome))


class FakeNotifier:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.fail = fail

    async def notify(self, uid: str, event: str, payload: dict[str, Any]) -> None:
        if self.fail:
            raise RuntimeError("notification failed")
        self.calls.append((uid, event, dict(payload)))


class MemoryResultSource:
    def __init__(self, blobs: dict[str, bytes] | None = None) -> None:
        self.blobs = dict(blobs or {})

    async def get(self, uri: str) -> bytes:
        return self.blobs.get(uri, b"patch-bytes")


class FakeGitHost:
    def __init__(
        self,
        *,
        head_sha: str | None = "base-sha",
        conflict: bool = False,
        mr_url: str = "https://git.example.com/org/repo/-/merge_requests/1",
        failures: int = 0,
        error: Exception | None = None,
    ) -> None:
        self.head_sha = head_sha
        self.conflict = conflict
        self.mr_url = mr_url
        self.failures = failures
        self.error = error
        self.calls: list[tuple] = []

    async def head(self, *, repo: str, branch: str, secret) -> str | None:
        self.calls.append(("head", repo, branch, bytes(secret)))
        return self.head_sha

    async def push(self, *, repo, branch, base_sha, patch, secret):
        from services.distributor.gitproxy import PushOutcome

        self.calls.append(("push", repo, branch, base_sha, bytes(patch), bytes(secret)))
        if self.error is not None:
            raise self.error
        if self.failures:
            self.failures -= 1
            from tidal.errors import UpstreamError

            raise UpstreamError("git host temporary failure")
        if self.conflict:
            return PushOutcome(pushed=False, conflict=True)
        return PushOutcome(pushed=True, commit_sha="new-sha")

    async def create_merge_request(self, *, repo, source_branch, target_branch, title, patch, secret):
        self.calls.append(
            ("mr", repo, source_branch, target_branch, title, bytes(patch), bytes(secret))
        )
        return self.mr_url


class Stack:
    def __init__(
        self,
        *,
        clock: Clock | None = None,
        git: FakeGitHost | None = None,
        minter=None,
    ):
        from services.distributor.executor import DistributionExecutor
        from services.distributor.filesync import FileSyncExecutor, MemoryFileStore
        from services.distributor.gitproxy import GitPushProxy
        from services.distributor.planner import DistributionPlanner
        from services.distributor.service import DistributorService
        from services.distributor.store import MemoryDistributionStore
        from services.distributor.webhook import WebhookSender

        self.clock = clock or Clock()
        self.tasks = MemoryTaskRepo()
        self.audit = MemoryAuditRepo()
        self.store = MemoryDistributionStore()
        self.credentials = MemoryCredentialStore()
        self.results = MemoryResultSource()
        self.git = git or FakeGitHost()
        self.files = MemoryFileStore()
        self.notifier = FakeNotifier()
        self.metrics = RecordingMetrics()
        self.vault = Vault(
            LocalKMS(KEY),
            store=self.credentials,
            audit=self.audit,
            clock=self.clock.now,
            host_policy=HostPolicy(entries=(".example.com",), require=True),
            platform_admins=frozenset({"admin-1"}),
            task_window_lookup=self.window,
            token_minter=minter,
            metrics=self.metrics,
            alert=lambda kind, detail: self.metrics.credential_event("alert", kind),
        )
        self.planner = DistributionPlanner(
            self.store, self.vault, audit=self.audit, clock=self.clock.now
        )
        self.git_proxy = GitPushProxy(self.git, self.results)
        self.file_sync = FileSyncExecutor(self.files, self.results)
        self.webhook_requests: list[httpx.Request] = []

        def webhook_handler(request: httpx.Request) -> httpx.Response:
            self.webhook_requests.append(request)
            return httpx.Response(204)

        self.webhook = WebhookSender(
            host_allowlist=("hooks.example.com",),
            resolver=_public_resolver,
            transport=httpx.MockTransport(webhook_handler),
        )
        self.executor = DistributionExecutor(
            store=self.store,
            tasks=self.tasks,
            vault=self.vault,
            planner=self.planner,
            git=self.git_proxy,
            files=self.file_sync,
            webhooks=self.webhook,
            audit=self.audit,
            notifier=self.notifier,
            metrics=self.metrics,
            clock=self.clock.now,
        )
        self.service = DistributorService(
            self.planner, self.executor, self.tasks, self.store
        )

    async def window(self, task_id: str):
        task = await self.tasks.get(task_id)
        return None if task is None else window_from_task(task, grace_s=3600)

    async def add_task(
        self,
        *,
        task_id: str = "t" * 32,
        owner: str = "u-1",
        state: TaskState = TaskState.SUCCEEDED,
        params: dict[str, Any] | None = None,
        result_uri: str | None = "s3://results/task/patch.diff",
    ) -> Task:
        now = self.clock.now()
        task = Task(
            id=task_id,
            tenant_id="tenant-1",
            owner_uid=owner,
            task_type=TaskType.CODE_DEV,
            title="distribute me",
            params=params or {},
            state=state,
            result_uri=result_uri,
            created_at=now - timedelta(hours=2),
            updated_at=now - timedelta(minutes=1),
            started_at=now - timedelta(hours=1),
            finished_at=now - timedelta(minutes=1) if state in _TERMINAL else None,
        )
        await self.tasks.save(task)
        return task

    async def register_credential(
        self,
        purpose: CredentialPurpose,
        *,
        owner: str = "u-1",
        host: str = "git.example.com",
        scope: dict[str, Any] | None = None,
        ttl: int = 3600,
    ):
        defaults = {
            CredentialPurpose.GIT_PUSH: {"repo": "org/repo", "branch": "feature/*"},
            CredentialPurpose.FILE_SYNC: {"path_prefix": "reports"},
            CredentialPurpose.WEBHOOK: {"path_prefix": "/hooks"},
        }
        return await self.vault.register(
            owner,
            purpose,
            host,
            scope if scope is not None else defaults[purpose],
            b"user-token",
            ttl,
        )


_TERMINAL = {TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED, TaskState.EXPIRED}


async def _public_resolver(host: str, port: int) -> list[str]:
    return ["93.184.216.34"]


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def stack(clock) -> Stack:
    return Stack(clock=clock)


@pytest.fixture
def git_target() -> DistributionTarget:
    return DistributionTarget(
        kind="git_push", host="git.example.com", repo="org/repo", branch="feature/x"
    )