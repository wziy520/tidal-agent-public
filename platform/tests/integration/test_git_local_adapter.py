"""D10: real git adapter integration test (bare repo + clone/apply/push).

No fake host and no container: a real bare repository, a real ``git clone``,
``git apply``, ``git commit`` and ``git push``.  The pushed file is then read
back through a second clone, proving the object exists in the repository.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from services.distributor.gitlocal import LocalGitHost
from services.distributor.gitproxy import GitPushProxy
from tests.conftest import make_task
from tidal.distribution import DistributionTarget
from tidal.errors import ForbiddenError, UpstreamError

REPO = "org/service-a.git"
BRANCH = "main"
PATCH = (
    "diff --git a/results/report.txt b/results/report.txt\n"
    "new file mode 100644\n"
    "index 0000000..e69de29\n"
    "--- /dev/null\n"
    "+++ b/results/report.txt\n"
    "@@ -0,0 +1,2 @@\n"
    "+agent result\n"
    "+second line\n"
)


def _git(*args: str, cwd: Path | None = None) -> str:
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "HOME": str(cwd or Path.home()),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "LC_ALL": "C",
    }
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


@pytest.fixture
def bare_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repos"
    bare = root / REPO
    bare.parent.mkdir(parents=True)
    _git("init", "--bare", str(bare))
    work = tmp_path / "seed"
    work.mkdir()
    _git("init", str(work))
    _git("checkout", "-b", BRANCH, cwd=work)
    (work / "README.md").write_text("seed\n")
    _git("add", "README.md", cwd=work)
    _git(
        "-c",
        "user.name=Seed",
        "-c",
        "user.email=seed@localhost",
        "commit",
        "-m",
        "seed",
        cwd=work,
    )
    _git("remote", "add", "origin", str(bare), cwd=work)
    _git("push", "--quiet", "origin", f"HEAD:refs/heads/{BRANCH}", cwd=work)
    _git("--git-dir", str(bare), "symbolic-ref", "HEAD", f"refs/heads/{BRANCH}")
    return root


class _PatchSource:
    async def get(self, uri: str) -> bytes:
        del uri
        return PATCH.encode()


async def test_real_clone_apply_commit_push(bare_repo: Path) -> None:
    host = LocalGitHost(bare_repo)
    base_sha = await host.head(repo=REPO, branch=BRANCH, secret=b"pat")
    assert base_sha is not None

    task = make_task(result_uri="s3://artifacts/task/report.patch")
    proxy = GitPushProxy(host, _PatchSource())
    outcome = await proxy.execute(
        task=task,
        target=DistributionTarget(
            kind="git_push", host="local", repo=REPO, branch=BRANCH
        ),
        credential_scope={"repo": REPO, "branch": BRANCH},
        secret=b"pat",
    )
    assert outcome.pushed and outcome.commit_sha
    assert outcome.commit_sha != base_sha

    # The ref really moved and the blob is readable from a fresh clone.
    assert await host.head(repo=REPO, branch=BRANCH, secret=b"pat") == (
        outcome.commit_sha
    )
    verify = bare_repo.parent / "verify"
    _git("clone", "--quiet", str(bare_repo / REPO), str(verify))
    assert (verify / "results" / "report.txt").read_text() == (
        "agent result\nsecond line\n"
    )
    log = _git("log", "-1", "--format=%s", cwd=verify)
    assert log == "tidal: apply distributed result"

    await host.aclose()


async def test_stale_base_reports_conflict_and_mr_ref_is_real(
    bare_repo: Path,
) -> None:
    host = LocalGitHost(bare_repo)
    stale = await host.head(repo=REPO, branch=BRANCH, secret=b"pat")
    assert stale is not None

    # Simulate a concurrent writer: advance the branch first.
    work = bare_repo.parent / "racer"
    _git("clone", "--quiet", str(bare_repo / REPO), str(work))
    (work / "racer.txt").write_text("race\n")
    _git("add", "racer.txt", cwd=work)
    _git(
        "-c",
        "user.name=Racer",
        "-c",
        "user.email=racer@localhost",
        "commit",
        "-m",
        "race",
        cwd=work,
    )
    _git("push", "--quiet", "origin", f"HEAD:{BRANCH}", cwd=work)

    conflict = await host.push(
        repo=REPO,
        branch=BRANCH,
        base_sha=stale,
        patch=PATCH.encode(),
        secret=b"pat",
    )
    assert conflict.pushed is False and conflict.conflict is True

    mr_url = await host.create_merge_request(
        repo=REPO,
        source_branch="tidal/abc12345",
        target_branch=BRANCH,
        title="MR",
        patch=PATCH.encode(),
        secret=b"pat",
    )
    assert mr_url.startswith(f"file://{bare_repo / REPO}#refs/tidal/merge-requests/")
    ref, sha = mr_url.rsplit("#", 1)[1].split("@", 1)
    assert _git("--git-dir", str(bare_repo / REPO), "rev-parse", ref) == sha


async def test_repository_scope_is_enforced(bare_repo: Path) -> None:
    host = LocalGitHost(bare_repo)
    with pytest.raises(ForbiddenError):
        await host.head(repo="../escape.git", branch=BRANCH, secret=b"pat")
    with pytest.raises(UpstreamError):
        await host.head(repo="org/missing.git", branch=BRANCH, secret=b"pat")