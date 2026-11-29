"""Code-host I/O for multi-repo changesets: preview providers, pushers, limits.

Kept separate from :mod:`services.distributor.changeset` so the orchestration
module stays readable and the preview path has *no* write capability at all:
a :class:`PreviewProvider` only returns summaries, while a
:class:`ChangesetPusher` is only reachable from ``execute``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from services.distributor.gitproxy import GitHost, PushOutcome
from tidal.changeset import ChangesetTarget, PlanPreviewEntry
from tidal.errors import UpstreamError, ValidationError
from tidal.models import Task

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PushResult:
    commit_sha: str | None = None
    pr_url: str | None = None
    conflict: bool = False


class MergeRequestFailed(UpstreamError):
    """Push succeeded but MR creation failed; the commit is recoverable."""

    def __init__(self, message: str, *, commit_sha: str) -> None:
        super().__init__(message)
        self.commit_sha = commit_sha


class ChangesetPusher(Protocol):
    async def push(
        self,
        *,
        task: Task,
        target: ChangesetTarget,
        patch: bytes,
        secret: Any,
        draft: bool,
    ) -> PushResult: ...


class PreviewProvider(Protocol):
    async def summarize(
        self, *, task: Task, target: ChangesetTarget
    ) -> PlanPreviewEntry: ...


class HostRateLimiter(Protocol):
    async def acquire(self, host: str) -> None: ...


class ChangesetMetrics(Protocol):
    def plan_state(self, state: str) -> None: ...

    def changeset_state(self, state: str) -> None: ...

    def retry(self, repo: str) -> None: ...

    def preview_duration(self, seconds: float) -> None: ...


class NullChangesetMetrics:
    def plan_state(self, state: str) -> None:  # noqa: ARG002
        return None

    def changeset_state(self, state: str) -> None:  # noqa: ARG002
        return None

    def retry(self, repo: str) -> None:  # noqa: ARG002
        return None

    def preview_duration(self, seconds: float) -> None:  # noqa: ARG002
        return None


class NullRateLimiter:
    async def acquire(self, host: str) -> None:  # noqa: ARG002
        return None


class TokenBucketRateLimiter:
    """Per-host token bucket; the code host never sees a burst above the rate."""

    def __init__(
        self,
        *,
        rate_per_host: int,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        if rate_per_host < 1:
            raise ValidationError("rate_per_host must be positive")
        self._rate = float(rate_per_host)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._sleep = sleep or asyncio.sleep
        self._buckets: dict[str, tuple[float, datetime]] = {}

    async def acquire(self, host: str) -> None:
        while True:
            now = self._clock()
            tokens, last = self._buckets.get(host, (self._rate, now))
            elapsed = max(0.0, (now - last).total_seconds())
            tokens = min(self._rate, tokens + elapsed * self._rate)
            if tokens >= 1.0:
                self._buckets[host] = (tokens - 1.0, now)
                return
            self._buckets[host] = (tokens, now)
            await self._sleep((1.0 - tokens) / self._rate)


class ArtifactPreviewProvider:
    """Read-only diff summary derived from the task's result artifact."""

    def __init__(self, results: Any) -> None:
        self._results = results

    async def summarize(
        self, *, task: Task, target: ChangesetTarget
    ) -> PlanPreviewEntry:
        edited = getattr(task, "result_override_bytes", None)
        patch = edited() if callable(edited) else None
        if patch is None:
            if not task.result_uri:
                return preview_entry(target, error="task has no result")
            try:
                patch = await self._results.get(task.result_uri)
            except Exception:  # noqa: BLE001 - preview must never fail the request
                logger.warning(
                    "preview result read failed", extra={"repo": target.repo}
                )
                return preview_entry(target, error="result_unavailable")
        return preview_entry(target, patch=patch)


def preview_entry(
    target: ChangesetTarget, *, patch: bytes | None = None, error: str | None = None
) -> PlanPreviewEntry:
    files = insertions = deletions = 0
    if patch:
        lines = patch.decode("utf-8", errors="replace").splitlines()
        files = len({line[6:] for line in lines if line.startswith("+++ b/")})
        insertions = sum(
            1 for line in lines if line.startswith("+") and not line.startswith("+++")
        )
        deletions = sum(
            1 for line in lines if line.startswith("-") and not line.startswith("---")
        )
    return PlanPreviewEntry(
        repo=target.repo,
        base_branch=target.base_branch,
        head_branch=target.head_branch,
        change_hash=target.change_hash,
        files_changed=files,
        insertions=insertions,
        deletions=deletions,
        error=error,
        pr_expected=error is None,
    )


class GitHostChangesetPusher:
    """Push one patch and open a merge request (draft preferred)."""

    def __init__(self, host: GitHost) -> None:
        self._host = host

    async def push(
        self,
        *,
        task: Task,
        target: ChangesetTarget,
        patch: bytes,
        secret: Any,
        draft: bool,
    ) -> PushResult:
        base_sha = await self._host.head(
            repo=target.repo, branch=target.base_branch, secret=secret
        )
        outcome: PushOutcome = await self._host.push(
            repo=target.repo,
            branch=target.head_branch,
            base_sha=base_sha,
            patch=patch,
            secret=secret,
        )
        title = target.title or f"TidalAgent: {getattr(task, 'title', 'change')}"
        title = title[:200]
        if draft:
            title = f"[Draft] {title}"[:200]
        if outcome.conflict:
            mr_url = await self._create_mr(
                target=target, title=title, patch=patch, secret=secret,
                commit_sha=None,
            )
            return PushResult(conflict=True, pr_url=mr_url)
        if not outcome.pushed or not outcome.commit_sha:
            raise UpstreamError("git push returned no commit")
        # The branch is already on the host at this point.  Surface MR failure
        # with the commit so the changeset can retry *only* the MR.
        mr_url = await self._create_mr(
            target=target,
            title=title,
            patch=patch,
            secret=secret,
            commit_sha=outcome.commit_sha,
        )
        return PushResult(commit_sha=outcome.commit_sha, pr_url=mr_url)

    async def resume_merge_request(
        self,
        *,
        task: Task,
        target: ChangesetTarget,
        patch: bytes,
        secret: Any,
        draft: bool,
    ) -> PushResult:
        """Create only the merge request (the branch was already pushed)."""

        title = target.title or f"TidalAgent: {getattr(task, 'title', 'change')}"
        title = title[:200]
        if draft:
            title = f"[Draft] {title}"[:200]
        mr_url = await self._host.create_merge_request(
            repo=target.repo,
            source_branch=target.head_branch,
            target_branch=target.base_branch,
            title=title,
            patch=patch,
            secret=secret,
        )
        return PushResult(pr_url=mr_url)

    async def _create_mr(
        self,
        *,
        target: ChangesetTarget,
        title: str,
        patch: bytes,
        secret: Any,
        commit_sha: str | None,
    ) -> str:
        try:
            return await self._host.create_merge_request(
                repo=target.repo,
                source_branch=target.head_branch,
                target_branch=target.base_branch,
                title=title,
                patch=patch,
                secret=secret,
            )
        except UpstreamError as exc:
            if commit_sha is None:
                raise
            raise MergeRequestFailed(
                "merge request creation failed", commit_sha=commit_sha
            ) from exc


__all__ = [
    "ArtifactPreviewProvider",
    "ChangesetMetrics",
    "ChangesetPusher",
    "GitHostChangesetPusher",
    "HostRateLimiter",
    "MergeRequestFailed",
    "NullChangesetMetrics",
    "NullRateLimiter",
    "PreviewProvider",
    "PushResult",
    "TokenBucketRateLimiter",
    "preview_entry",
]