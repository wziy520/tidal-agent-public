"""git_clone: read-only shallow clone with a JIT-scoped token.

The adapter contract deliberately has no push capability: writes go through
``git_push`` (distributor) so credentials stay server-side.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from tidal.workflow import StepDef, StepResult

from tidal_runtime.errors import FatalError, RetryableError
from tidal_runtime.step_handlers.base import (
    context_value,
    failure,
    resolved_inputs,
)

REF_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


class GitCloneAdapter(Protocol):
    async def clone(self, url: str, ref: str, workspace: str) -> str: ...


def validate_repo_url(url: str) -> str:
    candidate = url.strip()
    if "://" not in candidate:
        # 13b RepoRef values use host/path without a scheme; the gateway
        # injects credentials over HTTPS.
        if (
            not candidate
            or candidate.startswith(("/", "-", "."))
            or ".." in candidate
            or "@" in candidate
            or any(char.isspace() for char in candidate)
        ):
            raise FatalError("invalid repository url")
        candidate = f"https://{candidate}"
    parsed = urlsplit(candidate)
    if parsed.scheme not in {"https", "ssh"} or not parsed.hostname:
        raise FatalError("git url must be https:// or ssh:// and carry a host")
    if parsed.username or parsed.password:
        raise FatalError("git url must not embed credentials")
    if parsed.scheme == "ssh" and parsed.username not in {None, "git"}:
        raise FatalError("ssh git url must use the git user")
    return candidate


def validate_ref(ref: str) -> str:
    if not REF_PATTERN.match(ref) or ".." in ref or ref.startswith("-"):
        raise FatalError("invalid git ref")
    return ref


class SubprocessGitCloneAdapter:  # pragma: no cover - real git subprocess adapter
    """Real shallow clone; the token is injected by the gateway, never here."""

    def __init__(self, timeout_s: float = 300.0) -> None:
        self._timeout_s = timeout_s

    async def clone(self, url: str, ref: str, workspace: str) -> str:
        root = Path(workspace)
        digest = hashlib.sha256(f"{url}|{ref}".encode()).hexdigest()[:8]
        destination = root / f"repo-{digest}"
        if (destination / ".git").is_dir():
            return str(destination)
        root.mkdir(parents=True, exist_ok=True)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "LC_ALL": "C",
        }
        git = shutil.which("git")
        if git is None:
            raise FatalError("git is not available in the sandbox")
        process = await asyncio.create_subprocess_exec(
            git,
            "clone",
            "--depth",
            "1",
            "--branch",
            ref,
            "--single-branch",
            "--no-tags",
            "--",
            url,
            str(destination),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            _stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=self._timeout_s
            )
        except TimeoutError as exc:
            process.kill()
            await process.wait()
            raise RetryableError("git clone timed out") from exc
        if process.returncode != 0:
            message = stderr.decode("utf-8", errors="replace")[:500]
            raise RetryableError(f"git clone failed: {message}")
        return str(destination)


class GitCloneHandler:
    name = "git_clone"

    def __init__(self, adapter: GitCloneAdapter | None = None) -> None:
        self._adapter = adapter

    async def execute(self, step: StepDef, ctx: Any) -> StepResult:
        try:
            inputs = resolved_inputs(step, ctx)
            url, ref = self._repo(inputs)
            url = validate_repo_url(url)
            validate_ref(ref)
            workspace = str(
                inputs.get("workspace")
                or getattr(ctx, "workspace", None)
                or context_value(ctx, "workspace", "/workspace")
            )
            adapter = self._adapter or SubprocessGitCloneAdapter()
            destination = await adapter.clone(url, ref, workspace)
            return StepResult.ok(
                {"workspace": destination, "repo": url, "ref": ref},
                detail={"read_only": True},
            )
        except FatalError as exc:
            return failure(exc)
        except Exception as exc:  # noqa: BLE001 - transport failures retry
            return failure(exc) if isinstance(exc, RetryableError) else StepResult.retryable(
                str(exc) or "git clone failed"
            )

    @staticmethod
    def _repo(inputs: Mapping[str, Any]) -> tuple[str, str]:
        repo: Any = None
        for key in ("repo", "repo_ref", "rtl_repo", "repository"):
            if inputs.get(key) is not None:
                repo = inputs[key]
                break
        if repo is None and isinstance(inputs.get("repositories"), (list, tuple)):
            candidates = inputs["repositories"]
            repo = candidates[0] if candidates else None
        ref = inputs.get("ref")
        if isinstance(repo, Mapping):
            url = repo.get("url")
            ref = repo.get("ref", ref)
        else:
            url = repo
        if not isinstance(url, str) or not url:
            raise FatalError("missing required input: repo")
        if not isinstance(ref, str) or not ref:
            ref = "HEAD"
        return url, ref