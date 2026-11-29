"""Distributor process assembly (port 8006)."""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import uvicorn

from services.distributor.app import create_app
from services.distributor.authz_gate import DistributionPolicyGate
from services.distributor.changeset import (
    ArtifactPreviewProvider,
    ChangesetService,
    GitHostChangesetPusher,
    TokenBucketRateLimiter,
)
from services.distributor.config import DistributorSettings
from services.distributor.executor import DistributionExecutor
from services.distributor.fairness import FairnessConfig
from services.distributor.filesync import (
    FileSyncExecutor,
    HttpFileSync,
    ObjectFileStore,
)
from services.distributor.gitlocal import LocalGitHost
from services.distributor.gitproxy import GitPushProxy, HttpGitHost
from services.distributor.jit import (
    DownstreamTokenValidator,
    GitLabProjectTokenMinter,
    OAuth2TokenExchangeMinter,
    RedisTokenRevocationList,
    build_shared_jit_registry,
)
from services.distributor.metrics import DistributorMetrics
from services.distributor.planner import DistributionPlanner
from services.distributor.preview_store import FilePreviewStore
from services.distributor.service import DistributorService
from services.distributor.store import JsonDistributionStore
from services.distributor.webhook import WebhookSender
from services.policy.client import PolicyClient, build_client
from services.policy.subjects import resolve_subject
from tidal.adapters.pg import PgAuditRepo, PgTaskRepo, create_engine, create_session_factory
from tidal.adapters.pg_changeset import PgChangesetStore
from tidal.adapters.pg_lease import PgLeaseRepo
from tidal.adapters.pg_org import PgOrgDirectory
from tidal.adapters.vault import HostPolicy, LocalKMS, Vault, window_from_task
from tidal.config import TidalSettings
from tidal.errors import ValidationError
from tidal.lease import LeaseService

logger = logging.getLogger(__name__)

SERVICE_PORT = 8006


@dataclass
class _Deps:
    settings: DistributorSettings
    tasks: PgTaskRepo
    audit: PgAuditRepo
    vault: Vault
    git_host: Any
    results: Any
    engine: Any
    session_factory: Any
    policy: PolicyClient
    leases: LeaseService
    directory: PgOrgDirectory
    redis: Any = None
    validator: Any = None


def resolve_vault_key_ref(settings, environ=None) -> str:
    """Return the master-key ref or fail fast outside explicit dev mode."""

    environ = os.environ if environ is None else environ
    ref = (settings.vault_master_key_ref or environ.get(
        "TIDAL_VAULT_MASTER_KEY_REF", ""
    )).strip()
    if not ref and not settings.allow_ephemeral_vault_key:
        raise ValidationError(
            "TIDAL_VAULT_MASTER_KEY_REF is required (set "
            "TIDAL_DISTRIBUTOR_ALLOW_EPHEMERAL_VAULT_KEY=true only for dev)"
        )
    return ref


def _build_vault(  # pragma: no cover - wiring
    settings: DistributorSettings,
    tasks: PgTaskRepo,
    audit: PgAuditRepo,
    metrics,
    *,
    policy: PolicyClient,
    leases: LeaseService,
    subject_resolver=None,
    token_registry=None,
) -> Vault:
    ref = resolve_vault_key_ref(settings)
    if ref:
        kms = LocalKMS.from_ref(ref)
    else:
        kms = LocalKMS(os.urandom(32))
        logger.warning("TIDAL_VAULT_MASTER_KEY_REF is empty; using an ephemeral dev key")
    hosts = tuple(settings.git_host_allowlist) + tuple(settings.webhook_allowlist)

    async def lookup(task_id: str):  # noqa: ANN202
        task = await tasks.get(task_id)
        if task is None:
            return None
        return window_from_task(task, grace_s=settings.distribution_grace_s)

    minter = None
    if settings.jit_token_endpoint:
        minter = OAuth2TokenExchangeMinter(
            token_endpoint=settings.jit_token_endpoint,
            client_id=settings.jit_client_id,
            client_secret=settings.jit_client_secret,
            revocation_endpoint=settings.jit_revocation_endpoint,
        )
    elif settings.gitlab_base_url:
        minter = GitLabProjectTokenMinter(base_url=settings.gitlab_base_url)
    return Vault(
        kms,
        audit=audit,
        host_policy=HostPolicy(entries=hosts, require=True),
        task_window_lookup=lookup,
        token_minter=minter,
        metrics=metrics,
        policy_client=policy,
        leases=leases,
        subject_resolver=subject_resolver,
        token_registry=token_registry,
    )


def build_dependencies(  # pragma: no cover - wiring
    settings: DistributorSettings, metrics: DistributorMetrics
) -> _Deps:
    shared = TidalSettings()
    engine = create_engine(shared.pg_dsn)
    session_factory = create_session_factory(engine)
    tasks = PgTaskRepo(session_factory)
    audit = PgAuditRepo(session_factory)
    policy = build_client(shared)

    async def lookup(task_id: str):  # noqa: ANN202
        task = await tasks.get(task_id)
        if task is None:
            return None
        return window_from_task(task, grace_s=settings.distribution_grace_s)

    directory = PgOrgDirectory(session_factory)

    async def _resolve_subject(uid: str, now):  # noqa: ANN202
        return await resolve_subject(uid, directory=directory, now=now)

    leases = LeaseService(
        PgLeaseRepo(session_factory),
        task_window_lookup=lookup,
        policy=policy,
        audit=audit,
        max_ttl_s=86_400,
        subject_resolver=_resolve_subject,
    )
    # P2-8/P1-5: JIT bindings are shared through Redis so a token minted by one
    # replica (or by the apiserver) is revocable by every replica.
    redis = None
    token_registry = None
    if shared.redis_url:
        from redis import asyncio as redis_asyncio

        redis = redis_asyncio.from_url(shared.redis_url, decode_responses=True)
        token_registry = build_shared_jit_registry(redis)
    vault = _build_vault(
        settings,
        tasks,
        audit,
        metrics,
        policy=policy,
        leases=leases,
        subject_resolver=_resolve_subject,
        token_registry=token_registry,
    )
    validator = DownstreamTokenValidator(
        static_token=settings.service_token,
        jwt_secret=settings.service_jwt_secret,
        audience=settings.service_jwt_audience,
        issuer=settings.service_jwt_issuer,
        revoked=RedisTokenRevocationList(redis) if redis is not None else None,
    )
    git_host: Any = (
        LocalGitHost(settings.git_local_root, timeout_s=settings.git_timeout_s)
        if settings.git_local_root
        else HttpGitHost(
            settings.git_base_url,
            timeout_s=settings.git_timeout_s,
            proxy=settings.egress_proxy_url,
        )
    )
    return _Deps(
        settings=settings,
        tasks=tasks,
        audit=audit,
        vault=vault,
        git_host=git_host,
        results=_ResultStore(shared),
        engine=engine,
        session_factory=session_factory,
        policy=policy,
        leases=leases,
        directory=directory,
        redis=redis,
        validator=validator,
    )


def build_service(  # pragma: no cover - wiring
    settings: DistributorSettings,
    metrics: DistributorMetrics,
    deps: _Deps | None = None,
) -> DistributorService:
    deps = deps or build_dependencies(settings, metrics)
    state_dir = Path(settings.state_dir)
    store = JsonDistributionStore(state_dir / "distributions.json")
    planner = DistributionPlanner(
        store, deps.vault, audit=deps.audit, max_targets=settings.max_targets
    )
    webhooks = WebhookSender(
        host_allowlist=tuple(settings.webhook_allowlist),
        allow_http=settings.allow_http,
        timeout_s=settings.webhook_timeout_s,
    )
    executor = DistributionExecutor(
        store=store,
        tasks=deps.tasks,
        vault=deps.vault,
        planner=planner,
        git=GitPushProxy(deps.git_host, deps.results),
        files=FileSyncExecutor(
            ObjectFileStore(deps.results.put_blob),
            deps.results,
            remote=HttpFileSync(scheme=settings.file_sync_url_scheme),
        ),
        webhooks=webhooks,
        audit=deps.audit,
        metrics=metrics,
    )

    async def _db_ready() -> bool:
        from sqlalchemy import text

        async with deps.engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        return True

    return DistributorService(
        planner,
        executor,
        deps.tasks,
        store,
        policy_gate=DistributionPolicyGate(deps.policy),
        directory=deps.directory,
        fairness=FairnessConfig(
            per_owner_rate=settings.owner_rate_per_min,
            window_s=settings.fair_window_s,
            max_batch=settings.fair_max_batch,
        ),
        owner_weights=dict(settings.owner_weights),
        readiness_checks=[_db_ready],
    )


def build_changeset_service(  # pragma: no cover - wiring
    settings: DistributorSettings,
    metrics: DistributorMetrics,
    deps: _Deps | None = None,
) -> ChangesetService:
    deps = deps or build_dependencies(settings, metrics)
    return ChangesetService(
        store=PgChangesetStore(deps.session_factory),
        tasks=deps.tasks,
        vault=deps.vault,
        results=deps.results,
        pusher=GitHostChangesetPusher(deps.git_host),
        previewer=ArtifactPreviewProvider(deps.results),
        audit=deps.audit,
        metrics=metrics,
        preview_ttl_s=settings.preview_ttl_s,
        max_targets=settings.max_plan_targets,
        rate_limiter=TokenBucketRateLimiter(
            rate_per_host=settings.rate_limit_per_host
        ),
        preview_repo=FilePreviewStore(
            Path(settings.state_dir) / "previews.json"
        ),
    )


class _ResultStore:  # pragma: no cover - wiring
    def __init__(self, settings: TidalSettings) -> None:
        from tidal.adapters.s3 import S3CheckpointStore

        self._store = S3CheckpointStore(
            settings.s3_endpoint,
            settings.s3_bucket,
            access_key=settings.s3_access_key,
            secret_key=settings.s3_secret_key,
            region=settings.s3_region,
        )

    async def get(self, uri: str) -> bytes:
        return await self._store.get(uri)

    async def put_blob(self, key: str, blob: bytes) -> str:
        """Write an arbitrary object key (file_sync artifacts)."""

        return await self._store._put_key(key, blob)  # noqa: SLF001 - same package adapter


async def main() -> None:  # pragma: no cover - process entrypoint
    logging.basicConfig(level=logging.INFO)
    settings = DistributorSettings()
    metrics = DistributorMetrics()
    deps = build_dependencies(settings, metrics)
    service = build_service(settings, metrics, deps)
    changesets = build_changeset_service(settings, metrics, deps)
    app = create_app(
        service, settings, metrics, changesets, validator=deps.validator
    )
    server = uvicorn.Server(
        uvicorn.Config(app, host="0.0.0.0", port=SERVICE_PORT, log_level="info")
    )
    try:
        await server.serve()
    finally:
        await deps.git_host.aclose()
        await deps.engine.dispose()
        if deps.redis is not None:
            await deps.redis.aclose()


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(main())