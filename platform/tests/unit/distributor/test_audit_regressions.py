"""Regression tests for the 2026-11-23 gateway logic audit (distributor)."""

from __future__ import annotations

import os
import subprocess

import httpx
import pytest

from services.distributor.config import DistributorSettings
from services.distributor.filesync import FileSyncExecutor, HttpFileSync
from services.distributor.gitlocal import (
    LocalGitHost,
    _is_non_fast_forward,
    _PushRejected,
    validate_patch_paths,
)
from services.distributor.jit import mint_jit_token_owner_bound
from services.distributor.main import resolve_vault_key_ref
from services.distributor.planner import DistributionPlanner
from services.distributor.store import JsonDistributionStore, MemoryDistributionStore
from tidal.authz import Decision, PolicyDeniedError
from tidal.distribution import (
    Credential,
    CredentialPurpose,
    DistributionRecord,
    DistributionTarget,
)
from tidal.errors import ForbiddenError, ValidationError
from tidal.principal import build_principal

from .conftest import NOW, Stack


def _params(target: DistributionTarget) -> dict:
    return {"distribution": [target.model_dump(mode="json")]}


# --- P1-9: a declared external host must actually receive the file ---------


class FakeRemote:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[dict] = []

    async def put(self, *, host, key, blob, secret):
        self.calls.append(
            {"host": host, "key": key, "blob": bytes(blob), "secret": bytes(secret)}
        )
        if self.fail:
            from tidal.errors import UpstreamError

            raise UpstreamError("upload failed")
        return f"https://{host}/{key}"


@pytest.mark.asyncio
async def test_external_file_sync_uses_the_credential_and_remote_host(stack):
    remote = FakeRemote()
    stack.executor._files = FileSyncExecutor(
        stack.files, stack.results, remote=remote
    )
    target = DistributionTarget(
        kind="file_sync", host="files.example.com", path_prefix="reports/2026"
    )
    task = await stack.add_task(params=_params(target))
    await stack.register_credential(
        CredentialPurpose.FILE_SYNC, host="files.example.com"
    )
    record = (await stack.planner.plan(task))[0]
    result = await stack.executor.execute(record.id)
    assert result.state == "delivered"
    assert result.result_ref.startswith("https://files.example.com/tenants/tenant-1/")
    assert remote.calls[0]["secret"] == b"user-token"
    assert remote.calls[0]["key"].startswith("tenants/tenant-1/users/u-1/reports/2026/")


@pytest.mark.asyncio
async def test_external_file_sync_without_adapter_fails_instead_of_faking_delivery(stack):
    target = DistributionTarget(
        kind="file_sync", host="files.example.com", path_prefix="reports/2026"
    )
    task = await stack.add_task(params=_params(target))
    await stack.register_credential(
        CredentialPurpose.FILE_SYNC, host="files.example.com"
    )
    record = (await stack.planner.plan(task))[0]
    result = await stack.executor.execute(record.id)
    assert result.state == "failed"
    assert "adapter is not configured" in (result.error or "")
    assert not stack.files.files


# --- P2-10: JIT minting is bound to the caller's owner ---------------------


class FakeMinter:
    async def exchange(self, *, host, scope, secret, ttl_s):  # noqa: ANN001, ARG002
        return "jit-token"

    async def revoke(self, token: str) -> None:  # noqa: ARG002
        return None


@pytest.mark.asyncio
async def test_jit_mint_requires_the_credential_owner():
    stack = Stack(minter=FakeMinter())
    await stack.add_task(task_id="t" * 32, owner="u-1")
    credential = await stack.register_credential(CredentialPurpose.GIT_PUSH, owner="u-1")

    with pytest.raises(ForbiddenError):
        await mint_jit_token_owner_bound(
            stack.vault,
            credential.id,
            task_id="t" * 32,
            owner_uid="u-2",
            scope={"repo": "org/repo"},
            ttl_s=60,
        )

    token = await mint_jit_token_owner_bound(
        stack.vault,
        credential.id,
        task_id="t" * 32,
        owner_uid="u-1",
        scope={"repo": "org/repo"},
        ttl_s=60,
    )
    assert token == "jit-token"


# --- P2-11: missing scope keys deny instead of allowing --------------------


class StaticVault:
    def __init__(self, credentials: list[Credential]) -> None:
        self._credentials = credentials

    async def list(self, owner_uid: str) -> list[Credential]:  # noqa: ARG002
        return self._credentials


@pytest.mark.asyncio
async def test_file_sync_without_scope_key_is_denied(stack):
    credential = Credential(
        id="cred-1",
        owner_uid="u-1",
        purpose=CredentialPurpose.FILE_SYNC,
        host="files.example.com",
        scope={},
        created_at=NOW,
    )
    planner = DistributionPlanner(
        MemoryDistributionStore(), StaticVault([credential]), clock=lambda: NOW
    )
    target = DistributionTarget(
        kind="file_sync", host="files.example.com", path_prefix="reports/2026"
    )
    task = await stack.add_task(params=_params(target))
    with pytest.raises(ValidationError):
        await planner.plan(task)


# --- P2-12: retry re-runs the ABAC gate -----------------------------------


class DenyGate:
    def __init__(self) -> None:
        self.calls = 0

    async def check(self, **_kwargs):  # noqa: ANN003
        self.calls += 1
        return Decision(allowed=False, reason="default_deny")


@pytest.mark.asyncio
async def test_retry_is_blocked_by_policy_gate_before_execution(stack):
    target = DistributionTarget(
        kind="git_push", host="git.example.com", repo="org/repo", branch="feature/x"
    )
    task = await stack.add_task(params=_params(target))
    await stack.register_credential(CredentialPurpose.GIT_PUSH)
    record = (await stack.planner.plan(task))[0]

    gate = DenyGate()
    stack.service._gate = gate

    async def _subject(uid: str):
        return build_principal(uid=uid, now=stack.clock.now(), role=None)

    stack.service._subject_resolver = _subject
    with pytest.raises(PolicyDeniedError):
        await stack.service.retry(record.id)
    assert gate.calls == 1
    stored = await stack.store.get(record.id)
    assert stored.state == "pending"  # executor never ran
    assert not stack.git.calls


# --- P3-8: per-record locks are reclaimed --------------------------------


@pytest.mark.asyncio
async def test_executor_does_not_leak_per_record_locks(stack):
    target = DistributionTarget(kind="console")
    task = await stack.add_task(params=_params(target))
    record = (await stack.planner.plan(task))[0]
    await stack.executor.execute(record.id)
    assert stack.executor._locks == {}
    assert stack.executor._lock_users == {}


# --- P3-9: readiness probes are real checks ------------------------------


@pytest.mark.asyncio
async def test_readiness_reflects_dependency_probes(stack):  # noqa: ARG001
    from services.distributor.service import DistributorService

    async def ok() -> bool:
        return True

    async def bad() -> bool:
        return False

    async def boom() -> bool:
        raise RuntimeError("down")

    service = DistributorService.__new__(DistributorService)
    service._readiness_checks = (ok,)
    assert await service.ready() is True
    service._readiness_checks = (ok, bad)
    assert await service.ready() is False
    service._readiness_checks = (boom,)
    assert await service.ready() is False


# --- P3-12 / P2-15: patch path and non-fast-forward guards ----------------


@pytest.mark.parametrize(
    "patch",
    [
        b"--- a/x\n+++ b/../evil\n@@ -1 +1 @@\n-a\n+b\n",
        b"--- a/x\n+++ b/.git/config\n@@ -1 +1 @@\n-a\n+b\n",
        b"--- a/x\n+++ /abs/path\n@@ -1 +1 @@\n-a\n+b\n",
        b"new file mode 120000\n--- /dev/null\n+++ b/link\n",
        b'--- "a/x y"\n+++ "b/x y"\n',
    ],
)
def test_dangerous_patch_paths_are_rejected(patch):
    with pytest.raises(ValidationError):
        validate_patch_paths(patch)


def test_normal_patch_paths_are_accepted():
    validate_patch_paths(
        b"diff --git a/pkg/a.py b/pkg/a.py\n"
        b"--- a/pkg/a.py\n+++ b/pkg/a.py\n@@ -1 +1 @@\n-old\n+new\n"
    )


def test_non_fast_forward_detection():
    assert _is_non_fast_forward("! [rejected] main -> main (non-fast-forward)")
    assert _is_non_fast_forward("! [rejected] main -> main (fetch first)")
    assert not _is_non_fast_forward("remote: permission denied")


PATCH = (
    b"diff --git a/a.txt b/a.txt\n"
    b"--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-old\n+new\n"
)


def _git(*args: str, cwd=None) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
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
def local_repo(tmp_path):
    root = tmp_path / "repos"
    bare = root / "org" / "demo"
    bare.mkdir(parents=True)
    _git("init", "--bare", str(bare))
    work = tmp_path / "work"
    _git("clone", str(bare), str(work))
    _git("checkout", "-b", "main", cwd=work)
    (work / "a.txt").write_text("old\n")
    _git("add", "a.txt", cwd=work)
    _git("commit", "-m", "init", cwd=work)
    _git("push", "origin", "main", cwd=work)
    return root, bare, work


@pytest.mark.asyncio
async def test_local_git_host_push_conflict_and_merge_request(local_repo):
    root, _bare, work = local_repo
    host = LocalGitHost(root, timeout_s=30)
    base_sha = await host.head(repo="org/demo", branch="main", secret=b"x")
    assert base_sha

    outcome = await host.push(
        repo="org/demo",
        branch="tidal/change",
        base_sha=base_sha,
        patch=PATCH,
        secret=b"x",
    )
    assert outcome.pushed is True
    assert await host.head(repo="org/demo", branch="tidal/change", secret=b"x") == (
        outcome.commit_sha
    )

    stale = await host.push(
        repo="org/demo",
        branch="tidal/change",
        base_sha=base_sha,
        patch=PATCH,
        secret=b"x",
    )
    assert stale.conflict is True

    mr = await host.create_merge_request(
        repo="org/demo",
        source_branch="tidal/mr",
        target_branch="main",
        title="change",
        patch=PATCH,
        secret=b"x",
    )
    assert mr.startswith("file://")

    # Race: push a stale commit directly to a branch that has since advanced.
    (work / "b.txt").write_text("moved\n")
    _git("add", "b.txt", cwd=work)
    _git("commit", "-m", "move", cwd=work)
    _git("push", "origin", "main", cwd=work)
    with pytest.raises(_PushRejected):
        await host._apply_and_push(
            repo_dir=host._repo_dir("org/demo"),
            local_branch="main",
            push_ref="refs/heads/main",
            patch=PATCH,
            start_ref=base_sha,
        )


@pytest.mark.asyncio
async def test_http_file_sync_uploads_with_the_credential():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(204)

    remote = HttpFileSync(
        scheme="https", transport=httpx.MockTransport(handler)
    )
    url = await remote.put(
        host="files.example.com",
        key="tenants/t/users/u/reports/a.bin",
        blob=b"data",
        secret=b"token",
    )
    assert url == "https://files.example.com/tenants/t/users/u/reports/a.bin"
    assert requests[0].headers["authorization"] == "Bearer token"
    assert requests[0].content == b"data"
    await remote.aclose()

    failing = HttpFileSync(
        scheme="https",
        transport=httpx.MockTransport(lambda _r: httpx.Response(500)),
    )
    from tidal.errors import UpstreamError

    with pytest.raises(UpstreamError):
        await failing.put(host="h", key="k", blob=b"d", secret=b"s")
    await failing.aclose()


# --- P1-8: durable state and fail-fast vault key --------------------------


@pytest.mark.asyncio
async def test_json_distribution_store_survives_restart(tmp_path):
    path = tmp_path / "distributions.json"
    store = JsonDistributionStore(path)
    record = DistributionRecord(
        id="d-1",
        task_id="t-1",
        owner_uid="u-1",
        target=DistributionTarget(kind="console"),
        created_at=NOW,
        updated_at=NOW,
    )
    await store.save(record)
    reopened = JsonDistributionStore(path)
    assert (await reopened.get("d-1")) == record


def test_webhook_client_ignores_environment_proxies_and_redirects():
    from services.distributor.webhook import WebhookSender

    sender = WebhookSender(
        host_allowlist=("hooks.example.com",),
        transport=httpx.MockTransport(lambda _request: httpx.Response(204)),
    )
    assert sender._client.trust_env is False
    assert sender._client.follow_redirects is False


def test_vault_key_ref_fails_fast_without_ephemeral_opt_in():
    settings = DistributorSettings(vault_master_key_ref="")
    with pytest.raises(ValidationError):
        resolve_vault_key_ref(settings, {})
    dev = DistributorSettings(
        vault_master_key_ref="", allow_ephemeral_vault_key=True
    )
    assert resolve_vault_key_ref(dev, {}) == ""