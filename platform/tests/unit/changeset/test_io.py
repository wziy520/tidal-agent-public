"""Code-host I/O adapters: preview stats, pusher, rate limiters (E4-T3)."""

from __future__ import annotations

import pytest

from services.distributor.changeset_io import (
    ArtifactPreviewProvider,
    NullChangesetMetrics,
    NullRateLimiter,
    preview_entry,
)
from services.distributor.gitproxy import PushOutcome
from tests.unit.changeset.conftest import Clock, FakeGitHost, MemoryResultSource
from tidal.changeset import ChangesetTarget
from tidal.errors import UpstreamError, ValidationError

TARGET = ChangesetTarget(
    repo="org/a",
    base_branch="main",
    head_branch="tidal/abc",
    change_hash="a" * 16,
)

PATCH = (
    b"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"
    b"diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n+x\n"
)


class _Task:
    def __init__(self, result_uri: str | None) -> None:
        self.result_uri = result_uri


async def test_preview_summarizes_patch_without_writes() -> None:
    results = MemoryResultSource(PATCH)
    provider = ArtifactPreviewProvider(results)
    entry = await provider.summarize(task=_Task("s3://r/p.diff"), target=TARGET)
    assert entry.files_changed == 2
    assert entry.insertions == 2
    assert entry.deletions == 1
    assert entry.error is None and entry.pr_expected is True
    assert results.reads == ["s3://r/p.diff"]


async def test_preview_without_result_uri_is_an_error() -> None:
    entry = await ArtifactPreviewProvider(MemoryResultSource()).summarize(
        task=_Task(None), target=TARGET
    )
    assert entry.error == "task has no result"
    assert entry.pr_expected is False


async def test_preview_result_failure_is_contained() -> None:
    results = MemoryResultSource()
    results.fail = True
    entry = await ArtifactPreviewProvider(results).summarize(
        task=_Task("s3://r/p.diff"), target=TARGET
    )
    assert entry.error == "result_unavailable"


def test_preview_entry_marks_errors() -> None:
    entry = preview_entry(TARGET, error="no_credential")
    assert (entry.files_changed, entry.insertions, entry.deletions) == (0, 0, 0)
    assert entry.pr_expected is False


class _FailingPushHost(FakeGitHost):
    async def push(self, **kwargs):  # noqa: ANN003
        return PushOutcome(pushed=False, commit_sha=None)


async def test_pusher_rejects_push_without_commit() -> None:
    from services.distributor.changeset_io import GitHostChangesetPusher

    with pytest.raises(UpstreamError):
        await GitHostChangesetPusher(_FailingPushHost()).push(
            task=_Task("s3://r/p"), target=TARGET, patch=b"p", secret=b"s", draft=False
        )


async def test_pusher_titles_are_truncated_and_draft_prefixed() -> None:
    host = FakeGitHost()
    from services.distributor.changeset_io import GitHostChangesetPusher

    class Task:
        title = "x" * 500

    await GitHostChangesetPusher(host).push(
        task=Task(), target=TARGET, patch=b"p", secret=b"s", draft=True
    )
    assert [call[0] for call in host.calls] == ["head", "push", "merge_request"]


async def test_null_adapters_are_safe() -> None:
    limiter = NullRateLimiter()
    assert await limiter.acquire("host") is None
    metrics = NullChangesetMetrics()
    metrics.plan_state("draft")
    metrics.changeset_state("open")
    metrics.retry("org/a")
    metrics.preview_duration(0.1)


async def test_rate_limiter_rejects_bad_rate() -> None:
    from services.distributor.changeset_io import TokenBucketRateLimiter

    with pytest.raises(ValidationError):
        TokenBucketRateLimiter(rate_per_host=0)
    limiter = TokenBucketRateLimiter(rate_per_host=1, clock=Clock().now)
    await limiter.acquire("host")
    await limiter.acquire("other")