"""Local bare-repository git host (D10 real git adapter).

``HttpGitHost`` speaks a JSON host API; unit tests exercised it with
``MockTransport``, so no real git object was ever created.  This adapter uses
the git CLI against a directory of **bare repositories** and performs a real
clone -> patch apply -> commit -> push cycle.  It is intended for air-gapped
deployments and for integration tests that must prove real git semantics
without a gitea/GitLab container.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path
from typing import Any

from services.distributor.gitproxy import PushOutcome, _secret_text
from tidal.errors import ForbiddenError, UpstreamError, ValidationError

COMMIT_MESSAGE = "tidal: apply distributed result"
_FORBIDDEN_SEGMENTS = frozenset({".git"})


class _PushRejected(Exception):
    """The remote rejected the update (typically non-fast-forward)."""


def _is_non_fast_forward(stderr: str) -> bool:
    lowered = stderr.lower()
    return "non-fast-forward" in lowered or "fetch first" in lowered


def _safe_patch_path(raw: str) -> str:
    path = raw.strip()
    if len(path) >= 2 and path[0] == path[-1] == '"':
        raise ValidationError("quoted patch paths are not supported")
    if not path or path.startswith("/") or "\\" in path or "\x00" in path:
        raise ValidationError("patch path must be a relative UTF-8 path")
    segments = path.split("/")
    if any(segment in {"", ".", ".."} for segment in segments):
        raise ValidationError("patch path must not contain empty, '.' or '..' segments")
    if any(segment in _FORBIDDEN_SEGMENTS for segment in segments):
        raise ValidationError("patch path must not touch .git")
    return path


def validate_patch_paths(patch: bytes) -> None:
    """Reject patches that escape the work tree or create symlinks.

    ``git apply`` already refuses ``.git/`` targets, but the distributor runs
    next to the vault master key; this is defence in depth for arbitrary
    workspace paths and symlink payloads.
    """

    text = patch.decode("utf-8", errors="replace")
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(
            ("new file mode 120000", "new mode 120000", "old mode 120000")
        ) or "file mode 120000" in stripped:
            raise ValidationError("patch must not create symbolic links")
        if line.startswith("diff --git "):
            for token in line[len("diff --git ") :].split(" "):
                if token.startswith(("a/", "b/")):
                    _safe_patch_path(token[2:])
            continue
        for prefix in ("+++ ", "--- ", "rename from ", "rename to ", "copy from ", "copy to "):
            if not line.startswith(prefix):
                continue
            raw = line[len(prefix) :].split("\t", 1)[0]
            if raw == "/dev/null":
                break
            if prefix in {"+++ ", "--- "}:
                if not raw.startswith(("a/", "b/")):
                    raise ValidationError("patch paths must use the a/ or b/ prefix")
                raw = raw[2:]
            _safe_patch_path(raw)
            break


class LocalGitHost:
    """GitHost implementation backed by bare repositories under ``root``."""

    def __init__(
        self,
        root: str | Path,
        *,
        timeout_s: float = 30.0,
        committer_name: str = "TidalAgent",
        committer_email: str = "tidal@localhost",
    ) -> None:
        self._root = Path(root).expanduser().resolve()
        if not self._root.is_dir():
            raise ValidationError(f"git local root does not exist: {self._root}")
        self._timeout_s = timeout_s
        self._committer = (committer_name, committer_email)
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, repo: str) -> asyncio.Lock:
        lock = self._locks.get(repo)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[repo] = lock
        return lock

    def _repo_dir(self, repo: str) -> Path:
        if not repo or repo.startswith("/"):
            raise ForbiddenError("invalid git repository name")
        candidate = (self._root / repo).resolve()
        if candidate != self._root and self._root not in candidate.parents:
            raise ForbiddenError("git repository escapes the local root")
        if not (candidate / "HEAD").is_file():
            raise UpstreamError(f"unknown local repository: {repo}")
        return candidate

    async def _git(
        self,
        *args: str,
        cwd: Path | None = None,
        check: bool = True,
    ) -> tuple[int, str, str]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "LC_ALL": "C",
        }
        process = await asyncio.create_subprocess_exec(
            "git",
            *args,
            cwd=None if cwd is None else str(cwd),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=self._timeout_s
            )
        except TimeoutError as exc:
            process.kill()
            await process.wait()
            raise UpstreamError("local git command timed out") from exc
        out = stdout.decode("utf-8", "replace").strip()
        err = stderr.decode("utf-8", "replace").strip()
        if check and process.returncode != 0:
            raise UpstreamError(f"git {' '.join(args[:2])} failed: {err[:300]}")
        return process.returncode, out, err

    @staticmethod
    async def _valid_branch(branch: str) -> str:
        if not branch or branch.startswith("-"):
            raise ValidationError("invalid git branch name")
        process = await asyncio.create_subprocess_exec(
            "git",
            "check-ref-format",
            "--branch",
            branch,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        if await process.wait() != 0:
            raise ValidationError(f"invalid git branch name: {branch!r}")
        return branch

    async def head(self, *, repo: str, branch: str, secret: Any) -> str | None:
        _secret_text(secret)
        repo_dir = self._repo_dir(repo)
        await self._valid_branch(branch)
        code, out, _err = await self._git(
            "--git-dir",
            str(repo_dir),
            "rev-parse",
            "--verify",
            "--quiet",
            f"refs/heads/{branch}",
            check=False,
        )
        if code != 0 or not out:
            return None
        return out

    async def push(
        self,
        *,
        repo: str,
        branch: str,
        base_sha: str | None,
        patch: bytes,
        secret: Any,
    ) -> PushOutcome:
        _secret_text(secret)
        if not patch:
            raise ValidationError("git patch is empty")
        repo_dir = self._repo_dir(repo)
        await self._valid_branch(branch)
        async with self._lock(repo):
            current = await self.head(repo=repo, branch=branch, secret=secret)
            if base_sha is not None and current is not None and current != base_sha:
                return PushOutcome(pushed=False, conflict=True)
            try:
                commit_sha = await self._apply_and_push(
                    repo_dir=repo_dir,
                    local_branch=branch,
                    push_ref=f"refs/heads/{branch}",
                    patch=patch,
                    start_ref=base_sha or "HEAD",
                )
            except _PushRejected:
                # Branch appeared/changed between head() and push(): fall
                # back to a merge request instead of failing the changeset.
                return PushOutcome(pushed=False, conflict=True)
        return PushOutcome(pushed=True, commit_sha=commit_sha)

    async def _apply_and_push(
        self,
        *,
        repo_dir: Path,
        local_branch: str,
        push_ref: str,
        patch: bytes,
        start_ref: str,
    ) -> str:
        validate_patch_paths(patch)
        with tempfile.TemporaryDirectory(prefix="tidal-git-") as tmp:
            work = Path(tmp) / "work"
            patch_path = Path(tmp) / "change.patch"
            patch_path.write_bytes(patch)
            await self._git("clone", "--quiet", "--no-local", str(repo_dir), str(work))
            await self._git(
                "checkout", "--quiet", "-B", local_branch, start_ref, cwd=work
            )
            await self._git(
                "apply",
                "--index",
                "--whitespace=nowarn",
                str(patch_path),
                cwd=work,
            )
            name, email = self._committer
            await self._git(
                "-c",
                f"user.name={name}",
                "-c",
                f"user.email={email}",
                "commit",
                "--quiet",
                "-m",
                COMMIT_MESSAGE,
                cwd=work,
            )
            _code, commit_sha, _err = await self._git(
                "rev-parse", "HEAD", cwd=work
            )
            if not commit_sha:
                raise UpstreamError("git commit produced no sha")
            code, _out, err = await self._git(
                "push",
                "--quiet",
                "origin",
                f"HEAD:{push_ref}",
                cwd=work,
                check=False,
            )
            if code != 0:
                if _is_non_fast_forward(err):
                    raise _PushRejected(err)
                raise UpstreamError(f"git push failed: {err[:300]}")
        _code, stored, _err = await self._git(
            "--git-dir",
            str(repo_dir),
            "rev-parse",
            "--verify",
            push_ref,
        )
        if stored != commit_sha:
            raise UpstreamError("git push did not update the local ref")
        return commit_sha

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
        _secret_text(secret)
        repo_dir = self._repo_dir(repo)
        await self._valid_branch(source_branch)
        await self._valid_branch(target_branch)
        async with self._lock(repo):
            target_sha = await self.head(
                repo=repo, branch=target_branch, secret=secret
            )
            ref = f"refs/tidal/merge-requests/{source_branch}"
            local_branch = f"tidal-mr-{source_branch.replace('/', '-')}"[:200]
            try:
                commit_sha = await self._apply_and_push(
                    repo_dir=repo_dir,
                    local_branch=local_branch,
                    push_ref=ref,
                    patch=patch,
                    start_ref=target_sha or "HEAD",
                )
            except _PushRejected as exc:
                raise UpstreamError("merge request ref update was rejected") from exc
        del title
        return f"file://{repo_dir}#{ref}@{commit_sha}"

    async def aclose(self) -> None:
        """Symmetry with ``HttpGitHost.aclose``; no client to close."""

    @property
    def root(self) -> Path:
        return self._root