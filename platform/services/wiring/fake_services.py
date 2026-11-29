"""Deterministic control-plane fakes used by the memory stack.

These implement the same protocols as the production adapters used by the
distributor and notifier services, so the end-to-end tests exercise the real
business components with no network dependency.
"""

from __future__ import annotations

from typing import Any

from services.distributor.gitproxy import PushOutcome
from services.runner.artifacts import ReaderLike


class FakeGitHost:
    """In-memory git host; ``conflict`` switches push to non-fast-forward."""

    def __init__(
        self,
        *,
        head_sha: str | None = "base-sha",
        commit_sha: str = "commit-sha-0001",
        mr_url: str = "https://git.example.com/org/repo/-/merge_requests/1",
    ) -> None:
        self.head_sha = head_sha
        self.commit_sha = commit_sha
        self.mr_url = mr_url
        self.conflict = False
        self.pushes: list[dict[str, Any]] = []
        self.merge_requests: list[dict[str, Any]] = []

    async def head(self, *, repo: str, branch: str, secret: Any) -> str | None:
        del repo, branch, secret
        return self.head_sha

    async def push(
        self,
        *,
        repo: str,
        branch: str,
        base_sha: str | None,
        patch: bytes,
        secret: Any,
    ) -> PushOutcome:
        self.pushes.append(
            {
                "repo": repo,
                "branch": branch,
                "base_sha": base_sha,
                "patch": bytes(patch),
                "secret": bytes(secret),
            }
        )
        if self.conflict:
            return PushOutcome(pushed=False, conflict=True)
        return PushOutcome(pushed=True, commit_sha=self.commit_sha)

    async def create_merge_request(
        self,
        *,
        repo: str,
        source_branch: str,
        target_branch: str,
        title: str,
        patch: bytes,
        secret: Any,
    ) -> str:
        self.merge_requests.append(
            {
                "repo": repo,
                "source_branch": source_branch,
                "target_branch": target_branch,
                "title": title,
                "patch": bytes(patch),
                "secret": bytes(secret),
            }
        )
        return self.mr_url


class ArtifactResultSource:
    """Serve distribution payloads from the object-store fake."""

    def __init__(self, reader: ReaderLike) -> None:
        self._reader = reader

    async def get(self, uri: str) -> bytes:
        return await self._reader.get_bytes(uri)


class RecordingChannel:
    """Notification channel that records deliveries instead of sending them."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list[dict[str, Any]] = []

    async def send(
        self,
        uid: str,
        event: str,
        payload: dict[str, Any],
        preference: Any,
    ) -> None:
        self.calls.append(
            {
                "uid": uid,
                "event": event,
                "payload": dict(payload),
                "channels": list(preference.channels),
            }
        )