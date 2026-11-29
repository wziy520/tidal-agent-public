"""Fixtures for multi-repo changeset tests (fake I/O, real domain/service)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from services.distributor.changeset import (
    ChangesetService,
    MemoryChangesetStore,
    PushResult,
)
from tidal.adapters.memory import MemoryAuditRepo, MemoryTaskRepo
from tidal.adapters.vault import (
    HostPolicy,
    LocalKMS,
    MemoryCredentialStore,
    Vault,
    window_from_task,
)
from tidal.changeset import BatchSpec, PlanPreviewEntry
from tidal.distribution import CredentialPurpose
from tidal.errors import UpstreamError
from tidal.models import Task, TaskType
from tidal.statemachine import TaskState

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
KEY = b"\x66" * 32


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value

    def advance(self, **kwargs: float) -> datetime:
        self.value = self.value + timedelta(**kwargs)
        return self.value


class FakePreviewer:
    def __init__(
        self,
        *,
        conflicts: frozenset[str] = frozenset(),
        failing: frozenset[str] = frozenset(),
        files: int = 2,
        insertions: int = 7,
        deletions: int = 1,
    ) -> None:
        self.conflicts = conflicts
        self.failing = failing
        self.files = files
        self.insertions = insertions
        self.deletions = deletions
        self.calls: list[str] = []

    async def summarize(self, *, task: Task, target) -> Any:
        self.calls.append(target.repo)
        if target.repo in self.failing:
            raise UpstreamError("preview backend down")
        return PlanPreviewEntry(
            repo=target.repo,
            base_branch=target.base_branch,
            head_branch=target.head_branch,
            change_hash=target.change_hash,
            files_changed=self.files,
            insertions=self.insertions,
            deletions=self.deletions,
            conflict=target.repo in self.conflicts,
        )


class FakePusher:
    def __init__(
        self,
        *,
        failing: frozenset[str] = frozenset(),
        conflicts: frozenset[str] = frozenset(),
    ) -> None:
        self.failing = set(failing)
        self.conflicts = set(conflicts)
        self.pushes: list[dict[str, Any]] = []

    async def push(self, *, task, target, patch, secret, draft) -> PushResult:
        self.pushes.append(
            {
                "repo": target.repo,
                "base_branch": target.base_branch,
                "head_branch": target.head_branch,
                "patch": bytes(patch),
                "secret": bytes(secret),
                "draft": draft,
            }
        )
        if target.repo in self.failing:
            raise UpstreamError("git host unavailable")
        url = f"https://git.example.com/{target.repo}/-/merge_requests/{len(self.pushes)}"
        if target.repo in self.conflicts:
            return PushResult(conflict=True, pr_url=url)
        return PushResult(commit_sha=f"sha-{len(self.pushes):04d}", pr_url=url)


class FakeGitHost:
    """Records reads vs writes so preview can prove zero remote writes."""

    def __init__(self, *, conflict: bool = False) -> None:
        self.conflict = conflict
        self.calls: list[tuple[str, str]] = []

    async def head(self, *, repo: str, branch: str, secret) -> str | None:
        self.calls.append(("head", repo))
        return "base-sha"

    async def push(self, *, repo, branch, base_sha, patch, secret):
        self.calls.append(("push", repo))
        if self.conflict:
            from services.distributor.gitproxy import PushOutcome

            return PushOutcome(pushed=False, conflict=True)
        from services.distributor.gitproxy import PushOutcome

        return PushOutcome(pushed=True, commit_sha="commit-sha")

    async def create_merge_request(
        self, *, repo, source_branch, target_branch, title, patch, secret
    ) -> str:
        self.calls.append(("merge_request", repo))
        return f"https://git.example.com/{repo}/mr/1"


class MemoryResultSource:
    def __init__(self, patch: bytes | None = None) -> None:
        self.patch = patch or (
            b"diff --git a/a.py b/a.py\n"
            b"--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"
        )
        self.reads: list[str] = []
        self.fail = False

    async def get(self, uri: str) -> bytes:
        self.reads.append(uri)
        if self.fail:
            raise UpstreamError("result store unavailable")
        return self.patch


class FakeNotifier:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def notify(self, uid: str, event: str, payload: dict[str, Any]) -> None:
        self.calls.append((uid, event, dict(payload)))


class Stack:
    def __init__(
        self,
        *,
        repos: tuple[str, ...] = ("org/a", "org/b", "org/c"),
        clock: Clock | None = None,
        pusher: FakePusher | None = None,
        previewer: FakePreviewer | None = None,
        preview_ttl_s: int = 3600,
        status_source: Any = None,
    ) -> None:
        self.clock = clock or Clock()
        self.tasks = MemoryTaskRepo()
        self.audit = MemoryAuditRepo()
        self.store = MemoryChangesetStore()
        self.credentials = MemoryCredentialStore()
        self.results = MemoryResultSource()
        self.vault = Vault(
            LocalKMS(KEY),
            store=self.credentials,
            audit=self.audit,
            clock=self.clock.now,
            host_policy=HostPolicy(entries=(".example.com",), require=True),
            platform_admins=frozenset({"admin"}),
            task_window_lookup=self._window,
        )
        self.pusher = pusher or FakePusher()
        self.previewer = previewer or FakePreviewer()
        self.notifier = FakeNotifier()
        self.repos = repos
        self.service = ChangesetService(
            store=self.store,
            tasks=self.tasks,
            vault=self.vault,
            results=self.results,
            pusher=self.pusher,
            previewer=self.previewer,
            audit=self.audit,
            notifier=self.notifier,
            clock=self.clock.now,
            preview_ttl_s=preview_ttl_s,
            status_source=status_source,
        )

    async def _window(self, task_id: str):
        task = await self.tasks.get(task_id)
        return None if task is None else window_from_task(task, grace_s=3600)

    async def add_task(
        self,
        *,
        task_id: str = "t" * 32,
        owner: str = "u-1",
        state: TaskState = TaskState.SUCCEEDED,
        result_uri: str | None = "s3://results/patch.diff",
    ) -> Task:
        now = self.clock.now()
        task = Task(
            id=task_id,
            tenant_id="tenant-1",
            owner_uid=owner,
            task_type=TaskType.CODE_DEV,
            title="Upgrade dependency across the fleet",
            params={},
            state=state,
            result_uri=result_uri,
            created_at=now - timedelta(hours=2),
            updated_at=now - timedelta(minutes=1),
            started_at=now - timedelta(hours=1),
            finished_at=now - timedelta(minutes=1),
        )
        await self.tasks.save(task)
        return task

    async def register_credential(
        self,
        *,
        owner: str = "u-1",
        scope: dict[str, Any] | None = None,
        ttl: int = 86_400,
    ):
        return await self.vault.register(
            owner,
            CredentialPurpose.GIT_PUSH,
            "git.example.com",
            scope
            or {
                "repo": "org/a",
                "repos": list(self.repos),
                "branch": "tidal/*",
            },
            b"git-secret",
            ttl,
        )

    def spec(self, **overrides: Any) -> BatchSpec:
        data: dict[str, Any] = {
            "repos": self.repos,
            "base_branch": "main",
            "head_branch_template": "tidal/{task_id}/{repo_name}",
            "change_source": "artifact:patch.diff",
            "draft": True,
            "max_targets": 500,
            "rate_limit_per_host": 10,
        }
        data.update(overrides)
        return BatchSpec(**data)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def stack(clock: Clock) -> Stack:
    return Stack(clock=clock)