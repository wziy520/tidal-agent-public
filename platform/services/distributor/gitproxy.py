"""In-process git push proxy.  Credentials never leave this process.

The host adapter contract is intentionally small: read the branch head, push a
patch against that base, and create a merge request.  Requests never carry a
``force`` option; a rejected (non-fast-forward) push falls back to an MR.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from services.distributor.planner import branch_in_scope
from tidal.distribution import DistributionTarget
from tidal.errors import ForbiddenError, UpstreamError, ValidationError
from tidal.models import Task


@dataclass(frozen=True)
class PushOutcome:
    pushed: bool
    commit_sha: str | None = None
    conflict: bool = False
    mr_url: str | None = None


class ResultSource(Protocol):
    async def get(self, uri: str) -> bytes: ...


class GitHost(Protocol):
    async def head(self, *, repo: str, branch: str, secret: Any) -> str | None: ...

    async def push(
        self,
        *,
        repo: str,
        branch: str,
        base_sha: str | None,
        patch: bytes,
        secret: Any,
    ) -> PushOutcome: ...

    async def create_merge_request(
        self,
        *,
        repo: str,
        source_branch: str,
        target_branch: str,
        title: str,
        patch: bytes,
        secret: Any,
    ) -> str: ...


def _secret_text(secret: Any) -> str:
    if not isinstance(secret, (bytes, bytearray)):
        raise ValidationError("git credential must be bytes")
    try:
        return bytes(secret).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError("git credential is not valid UTF-8") from exc


def _repo_path(repo: str) -> str:
    return quote(repo, safe="/")


class HttpGitHost:
    """HTTP git-host adapter used with a fake host in tests (MockTransport)."""

    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 30.0,
        proxy: str = "",
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._owns_client = client is None
        proxy_config = (
            httpx.Proxy(
                proxy,
                headers={
                    "X-Tidal-Uid": "service:distributor",
                    "X-Tidal-Tenant-Id": "platform",
                },
            )
            if proxy
            else None
        )
        self._client = client or httpx.AsyncClient(
            transport=transport, timeout=timeout_s, trust_env=False, proxy=proxy_config
        )

    async def _request(
        self, method: str, path: str, *, body: dict[str, Any] | None, secret: Any
    ) -> httpx.Response:
        headers = {"authorization": f"Bearer {_secret_text(secret)}"}
        try:
            return await self._client.request(
                method, f"{self._base_url}{path}", json=body, headers=headers
            )
        except httpx.HTTPError as exc:
            raise UpstreamError("git host request failed") from exc

    async def head(self, *, repo: str, branch: str, secret: Any) -> str | None:
        path = f"/repos/{_repo_path(repo)}/branches/{quote(branch, safe='')}"
        response = await self._request("GET", path, body=None, secret=secret)
        if response.status_code == 404:
            return None
        if response.status_code >= 300:
            raise UpstreamError(f"git host returned {response.status_code}")
        payload = _json(response)
        head_sha = payload.get("head_sha")
        if head_sha is not None and not isinstance(head_sha, str):
            raise UpstreamError("git host returned an invalid head")
        return head_sha

    async def push(
        self,
        *,
        repo: str,
        branch: str,
        base_sha: str | None,
        patch: bytes,
        secret: Any,
    ) -> PushOutcome:
        body = {
            "branch": branch,
            "base_sha": base_sha,
            "patch_b64": base64.b64encode(patch).decode("ascii"),
        }
        response = await self._request(
            "POST", f"/repos/{_repo_path(repo)}/pushes", body=body, secret=secret
        )
        if response.status_code == 409:
            return PushOutcome(pushed=False, conflict=True)
        if response.status_code >= 300:
            raise UpstreamError(f"git host returned {response.status_code}")
        commit_sha = _json(response).get("commit_sha")
        if not isinstance(commit_sha, str) or not commit_sha:
            raise UpstreamError("git host returned no commit")
        return PushOutcome(pushed=True, commit_sha=commit_sha)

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
        body = {
            "source_branch": source_branch,
            "target_branch": target_branch,
            "title": title,
            "patch_b64": base64.b64encode(patch).decode("ascii"),
        }
        response = await self._request(
            "POST",
            f"/repos/{_repo_path(repo)}/merge_requests",
            body=body,
            secret=secret,
        )
        if response.status_code >= 300:
            raise UpstreamError(f"git host returned {response.status_code}")
        url = _json(response).get("web_url")
        if not isinstance(url, str) or not url:
            raise UpstreamError("git host returned no merge request URL")
        return url

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise UpstreamError("git host returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise UpstreamError("git host returned an invalid payload")
    return payload


class GitPushProxy:
    def __init__(self, host: GitHost, results: ResultSource) -> None:
        self._host = host
        self._results = results

    async def execute(
        self,
        *,
        task: Task,
        target: DistributionTarget,
        credential_scope: Mapping[str, Any],
        secret: Any,
    ) -> PushOutcome:
        _ensure_scope(target, credential_scope)
        edited = getattr(task, "result_override_bytes", None)
        patch = edited() if callable(edited) else None
        if patch is None:
            if not task.result_uri:
                raise ValidationError("task has no result to push")
            patch = await self._results.get(task.result_uri)
        if not patch:
            raise ValidationError("task result is empty")
        base_sha = await self._host.head(
            repo=target.repo or "", branch=target.branch or "", secret=secret
        )
        outcome = await self._host.push(
            repo=target.repo or "",
            branch=target.branch or "",
            base_sha=base_sha,
            patch=patch,
            secret=secret,
        )
        if not outcome.conflict or not target.create_mr:
            return outcome
        source_branch = f"tidal/{task.id[:8]}"
        title = target.mr_title or f"TidalAgent: {task.title}"[:200]
        mr_url = await self._host.create_merge_request(
            repo=target.repo or "",
            source_branch=source_branch,
            target_branch=target.branch or "",
            title=title,
            patch=patch,
            secret=secret,
        )
        return PushOutcome(pushed=False, conflict=True, mr_url=mr_url)


def _ensure_scope(target: DistributionTarget, scope: Mapping[str, Any]) -> None:
    if target.repo != scope.get("repo") or not branch_in_scope(
        target.branch or "", scope
    ):
        raise ForbiddenError("git target is outside credential scope")