"""Production composition root for the runner (spec 10 section 5.2.3).

Everything the runner needs is constructed here from real adapters: PG
repositories, the Kubernetes gateway, Redis, S3 presigning, the informer and
the reconciler.  There is no fallback to memory repositories: a production
assembly with a missing dependency fails at construction time.

E1's namespace pool and policy bundle do not exist yet.  The defaults below are
production-safe bridges: a static namespace mapping (tenant namespace reuse)
and a *fail-closed* policy client, so the runner can never accidentally
"allow because the engine is missing".
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import inspect
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import TracebackType
from typing import Any
from urllib.parse import quote, urlsplit

from services.policy.client import build_client
from services.policy.subjects import resolve_subject
from services.runner.app import RunnerServices
from services.runner.artifacts import ArtifactCollector
from services.runner.auth import TokenValidator
from services.runner.config import RunnerSettings
from services.runner.drain import DrainController
from services.runner.event_fanout import RedisUsagePublisher
from services.runner.gateway import KubernetesGateway
from services.runner.heartbeat import HeartbeatService
from services.runner.informer import JobInformer
from services.runner.jobs import JobControlService
from services.runner.launcher import KubernetesJobLauncher
from services.runner.namespace_pool import (
    KubernetesNamespaceProvisioner,
    NamespacePool,
    PooledNamespacePool,
)
from services.runner.presign import PresignService
from services.runner.reconciler import TaskReconciler
from services.runner.repositories_pg import (
    PgAuditRepo,
    PgQueueRepo,
    PgRunMetadataRepo,
    PgTaskRepo,
    PgUsageRepo,
    build_session_factory,
)
from services.runner.retry import RetryPolicy
from services.runner.review_artifacts import TaskArtifactCacheProducer
from services.runner.sandbox import SandboxPreflight
from services.runner.workflow_engine import WorkflowEngine, WorkflowRunner
from tidal.adapters.pg import PgEventSink
from tidal.adapters.pg_org import PgOrgDirectory
from tidal.adapters.pg_task_approval import PgTaskApprovalStore
from tidal.adapters.s3 import S3CheckpointStore
from tidal.config import TidalSettings
from tidal.errors import AuthError, ForbiddenError, ValidationError
from tidal.task_approval import resolve_approval_approvers
from tidal.tenancy import NamespacePoolConfig

logger = logging.getLogger(__name__)

S3_SERVICE = "s3"
S3_ALGORITHM = "AWS4-HMAC-SHA256"
UNSIGNED_PAYLOAD = "UNSIGNED-PAYLOAD"


class StaticNamespacePool:
    """E1 bridge: reuse the tenant namespace until the pooled pool lands."""

    def namespace_for(self, tenant: Any) -> str:
        return tenant.namespace

    async def acquire(self, tenant: Any) -> str:
        return tenant.namespace

    async def release(self, namespace: str) -> None:  # noqa: ARG002
        return None


class UnavailablePolicyClient:
    """Fail-closed E1 bridge: no policy engine means no placement decision."""

    async def decide(self, request: Any) -> Any:  # noqa: ARG002
        raise ForbiddenError("policy_engine_unavailable")


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode(), hashlib.sha256).digest()


class S3Presigner:
    """Minimal SigV4 query-string presigner for the artifact bucket."""

    def __init__(
        self,
        endpoint: str,
        bucket: str,
        *,
        access_key: str = "",
        secret_key: str = "",
        region: str = "us-east-1",
        ttl_s: int = 900,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not endpoint.startswith(("http://", "https://")):
            raise ValidationError(f"invalid S3 endpoint: {endpoint!r}")
        if not bucket:
            raise ValidationError("artifact bucket must not be empty")
        if ttl_s <= 0:
            raise ValidationError("presign ttl_s must be positive")
        self._endpoint = endpoint.rstrip("/")
        self._bucket = bucket
        self._access_key = access_key
        self._secret_key = secret_key
        self._region = region
        self._ttl_s = ttl_s
        self._clock = clock or (lambda: datetime.now(UTC))

    async def presign_put(self, key: str, size: int, ttl_s: int) -> str:
        del size  # the S3 signature does not bind the content length
        return self._presign("PUT", key, ttl_s)

    async def presign_get(self, key: str, ttl_s: int) -> str:
        return self._presign("GET", key, ttl_s)

    def _presign(self, method: str, key: str, ttl_s: int) -> str:
        ttl = min(ttl_s, self._ttl_s) if ttl_s > 0 else self._ttl_s
        object_key = key.removeprefix(f"{self._bucket}/")
        url = f"{self._endpoint}/{self._bucket}/{quote(object_key, safe='/')}"
        if not (self._access_key and self._secret_key):
            return url
        now = self._clock().astimezone(UTC)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        datestamp = amz_date[:8]
        scope = f"{datestamp}/{self._region}/{S3_SERVICE}/aws4_request"
        parsed = urlsplit(url)
        params = {
            "X-Amz-Algorithm": S3_ALGORITHM,
            "X-Amz-Credential": f"{self._access_key}/{scope}",
            "X-Amz-Date": amz_date,
            "X-Amz-Expires": str(ttl),
            "X-Amz-SignedHeaders": "host",
        }
        query = "&".join(
            f"{quote(name, safe='-_.~')}={quote(value, safe='-_.~')}"
            for name, value in sorted(params.items())
        )
        canonical_request = "\n".join(
            [
                method,
                quote(parsed.path, safe="/~"),
                query,
                f"host:{parsed.netloc}\n",
                "host",
                UNSIGNED_PAYLOAD,
            ]
        )
        string_to_sign = "\n".join(
            [
                S3_ALGORITHM,
                amz_date,
                scope,
                hashlib.sha256(canonical_request.encode()).hexdigest(),
            ]
        )
        key_bytes = _hmac(f"AWS4{self._secret_key}".encode(), datestamp)
        key_bytes = _hmac(key_bytes, self._region)
        key_bytes = _hmac(key_bytes, S3_SERVICE)
        key_bytes = _hmac(key_bytes, "aws4_request")
        signature = hmac.new(
            key_bytes, string_to_sign.encode(), hashlib.sha256
        ).hexdigest()
        return f"{url}?{query}&X-Amz-Signature={signature}"


@dataclass
class ProductionRunner:
    services: RunnerServices
    settings: RunnerSettings
    informer: JobInformer
    reconciler: TaskReconciler
    launcher: KubernetesJobLauncher
    meta_repo: PgRunMetadataRepo
    repositories: Mapping[str, Any] = field(default_factory=dict)
    resources: tuple[Any, ...] = ()
    _informer_task: asyncio.Task[Any] | None = field(default=None, repr=False)
    _stopping: bool = field(default=False, repr=False)

    async def start(self) -> None:
        if self._informer_task is None:
            self._start_informer()

    def _start_informer(self) -> None:
        self._informer_task = asyncio.create_task(
            self.informer.run(), name="runner-informer"
        )
        self._informer_task.add_done_callback(self._supervise_informer)

    def _supervise_informer(self, task: asyncio.Task[Any]) -> None:
        """P1-4: restart the watch if it ever exits unexpectedly."""

        if self._stopping or task.cancelled():
            return
        exc = task.exception()
        logger.error("runner informer exited; restarting", exc_info=exc)
        if self._stopping:
            return
        self._start_informer()

    @property
    def informer_ready(self) -> bool:
        return self._informer_task is not None and not self._informer_task.done()

    def request_stop(self) -> None:
        self._stopping = True
        self.informer.request_stop()

    async def shutdown(self, *, grace_s: float = 0.0) -> None:
        """Stop the watch, drain running Jobs, wait, then close clients."""

        self.request_stop()
        if self._informer_task is not None:
            self._informer_task.cancel()
            await asyncio.gather(self._informer_task, return_exceptions=True)
            self._informer_task = None
        try:
            metas = await self.meta_repo.list_all()
        except Exception:  # noqa: BLE001 - resources must still be released
            logger.warning("runner shutdown metadata read failed", exc_info=True)
            metas = []
        for meta in metas:
            if not meta.job_name:
                continue
            try:
                await self.launcher.signal_drain(meta.job_name)
            except Exception:  # noqa: BLE001 - shutdown never fails on one job
                logger.warning(
                    "runner shutdown drain failed", extra={"task_id": meta.task_id}
                )
        if grace_s > 0:
            await asyncio.sleep(grace_s)
        for resource in self.resources:
            await _close_resource(resource)

    async def __aenter__(self) -> ProductionRunner:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.shutdown()


def build_production_runner(
    settings: RunnerSettings | None = None,
    **dependencies: Any,
) -> RunnerServices:
    """Spec signature: return a fully populated :class:`RunnerServices`."""

    return build_production_runtime(settings, **dependencies).services


def build_production_runtime(  # noqa: PLR0913 - composition root
    settings: RunnerSettings | None = None,
    *,
    tidal: TidalSettings | None = None,
    session_factory: Any | None = None,
    repositories: Mapping[str, Any] | None = None,
    gateway: Any | None = None,
    redis: Any | None = None,
    presigner: Any | None = None,
    artifact_reader: Any | None = None,
    event_sink: Any | None = None,
    namespace_pool: Any | None = None,
    policy_client: Any | None = None,
    terminal_hook: Callable[[Any], Awaitable[None]] | None = None,
    workflow_catalog: Any | None = None,
    workflow_handlers: Mapping[str, Any] | None = None,
    workflow_context_factory: Callable[[Any], Any] | None = None,
    workflow_runner: Any | None = None,
    clock: Callable[[], datetime] | None = None,
) -> ProductionRunner:
    settings = settings or RunnerSettings()
    if settings.mode != "production":
        raise ValidationError("production runner requires TIDAL_RUNNER_MODE=production")
    render_config = settings.render_config()
    tidal = tidal or TidalSettings()
    now = clock or (lambda: datetime.now(UTC))

    task_token_secret = settings.dev_auth_secret or tidal.dev_auth_secret
    if not task_token_secret:
        raise AuthError("runner task token secret is not configured")
    if (
        settings.require_pg
        and repositories is None
        and session_factory is None
        and not tidal.pg_dsn
    ):
        raise ValidationError("production runner requires a PG DSN")

    engine: Any | None = None
    if repositories is None and session_factory is None:
        engine, session_factory = build_session_factory(tidal.pg_dsn)

    if repositories is None:
        repositories = {
            "tasks": PgTaskRepo(session_factory),
            "queue": PgQueueRepo(session_factory),
            "meta": PgRunMetadataRepo(session_factory),
            "audit": PgAuditRepo(session_factory),
            "usage": PgUsageRepo(session_factory),
        }
    else:
        repositories = dict(repositories)
        _reject_memory_repositories(repositories)
        missing = {"tasks", "meta"} - set(repositories)
        if missing:
            raise ValidationError(
                "production runner repositories are incomplete: "
                + ",".join(sorted(missing))
            )
    tasks = repositories["tasks"]
    meta_repo = repositories["meta"]

    gateway = gateway or KubernetesGateway(
        in_cluster=settings.k8s_in_cluster,
        kubeconfig=settings.k8s_kubeconfig or None,
    )
    redis = redis or _redis_client(tidal.redis_url)
    artifact_reader = artifact_reader or S3CheckpointStore(
        tidal.s3_endpoint,
        settings.artifact_bucket,
        access_key=tidal.s3_access_key,
        secret_key=tidal.s3_secret_key,
        region=tidal.s3_region,
        clock=now,
    )
    presigner = presigner or S3Presigner(
        tidal.s3_endpoint,
        settings.artifact_bucket,
        access_key=tidal.s3_access_key,
        secret_key=tidal.s3_secret_key,
        region=tidal.s3_region,
        ttl_s=settings.presign_ttl_s,
        clock=now,
    )
    namespace_pool = namespace_pool or PooledNamespacePool(
        NamespacePool(
            KubernetesNamespaceProvisioner(gateway),
            config=NamespacePoolConfig(
                min_warm=tidal.namespace_pool_min,
                max_namespaces=tidal.namespace_pool_max,
            ),
            clock=now,
        )
    )
    # E1 PEP-2/PEP-3 subjects come from the organisation directory; without a
    # session factory (test fakes) the launcher uses a minimal fail-closed
    # fallback and tests opt into shadow mode explicitly.
    subject_resolver = None
    if session_factory is not None:
        directory = PgOrgDirectory(session_factory, clock=now)

        async def _resolve_runner_subject(uid: str, at: datetime):  # noqa: ANN202
            return await resolve_subject(uid, directory=directory, now=at)

        subject_resolver = _resolve_runner_subject

    # A real in-process policy engine (signed bundle, enforce by default).
    # ``UnavailablePolicyClient`` remains the explicit memory-mode bridge.
    policy_client = policy_client or build_client(tidal, clock=now)
    if event_sink is None:
        if session_factory is None:
            raise ValidationError(
                "production runner requires a session factory or an event sink"
            )
        event_sink = PgEventSink(session_factory)

    namespace_for = getattr(namespace_pool, "namespace_for", None)
    launcher = KubernetesJobLauncher(
        gateway,
        meta_repo,
        render_config,
        SandboxPreflight(gateway),
        clock=now,
        namespace_for=namespace_for,
        policy_client=policy_client,
        namespace_pool=namespace_pool,
        subject_resolver=subject_resolver,
        audit_sink=repositories.get("audit"),
        workflow_catalog=workflow_catalog,
    )
    job_control = JobControlService(launcher, meta_repo)

    def _checkpoint_uri_for(task_id: str, step: int) -> str:
        return (
            f"s3://{settings.artifact_bucket}/checkpoints/"
            f"{task_id}/{step:08d}.bin"
        )

    usage_publisher = RedisUsagePublisher(redis) if redis is not None else None
    heartbeat = HeartbeatService(
        redis,
        meta_repo,
        clock=now,
        ttl_s=settings.heartbeat_ttl_s,
        write_interval_s=settings.heartbeat_interval_s,
        checkpoint_uri_for=_checkpoint_uri_for,
        usage_publisher=(
            usage_publisher.publish_usage if usage_publisher is not None else None
        ),
    )

    # P1-5 / spec 13 §7: the production composition root assembles the shared
    # engine whenever the deployment injects a catalogue + handlers.  The
    # engine's checkpoints use the same tenant-scoped S3 layout as the runtime.
    #
    # Execution host: workflow steps run inside the sandboxed Job
    # (``tidal_runtime.workflow_host``), not in the control plane.  The runner
    # hosts routing + gVisor trust classification.  An in-process
    # ``WorkflowRunner`` is constructed only when the deployment injects a
    # context factory (single-process/embedded hosts and the production e2e).
    workflow_engine: WorkflowEngine | None = None
    if workflow_runner is None and workflow_catalog is not None and workflow_handlers:
        workflow_engine = WorkflowEngine(
            workflow_handlers,
            artifact_reader,
            audit=repositories.get("audit"),
            clock=now,
            checkpoint_latest_uri_for=lambda tenant_id, task_id: (
                f"s3://{settings.artifact_bucket}/artifacts/"
                f"{tenant_id}/{task_id}/checkpoint-latest.json"
            ),
        )
        if workflow_context_factory is not None:
            workflow_runner = WorkflowRunner(
                workflow_catalog,
                workflow_engine,
                context_factory=workflow_context_factory,
            )
        else:
            logger.info(
                "workflow_engine_assembled_sandbox_execution",
                extra={"note": "steps execute inside the agent-runtime Job"},
            )
    drain = DrainController(launcher, meta_repo, redis, clock=now)
    presign = PresignService(
        presigner,
        bucket=settings.artifact_bucket,
        tenant_prefix=settings.object_store_tenant_prefix,
        ttl_s=settings.presign_ttl_s,
        max_file_bytes=settings.artifact_max_bytes,
    )
    async def _release_attempt(task: Any) -> None:
        """P1-6: release the pooled namespace lease whenever an attempt ends."""

        await namespace_pool.release_task(task.id)

    # P0-5 (iteration 7): the runner is the control-plane writer that turns a
    # terminal manifest into the review workbench's artifact cache.  The hook
    # remains best-effort; a Redis/object-store hiccup never rewinds a task.
    cache_producer = (
        TaskArtifactCacheProducer(redis, artifact_reader, clock=now)
        if redis is not None
        else None
    )
    upstream_terminal_hook = terminal_hook

    async def _terminal_hook(task: Any) -> None:
        if cache_producer is not None:
            await cache_producer(task)
        if upstream_terminal_hook is not None:
            await upstream_terminal_hook(task)

    reconciler = TaskReconciler(
        gateway=gateway,
        task_repo=tasks,
        event_sink=event_sink,
        meta_repo=meta_repo,
        launcher=launcher,
        collector=ArtifactCollector(
            artifact_reader,
            bucket=settings.artifact_bucket,
            tenant_prefix=settings.object_store_tenant_prefix,
            clock=now,
        ),
        retry_policy=RetryPolicy(
            base_s=settings.retry_base_s,
            cap_s=settings.retry_cap_s,
            max_attempts=settings.max_attempts,
        ),
        clock=now,
        max_preemptions=settings.max_preemptions,
        terminal_hook=_terminal_hook,
        attempt_hook=_release_attempt,
        workflow_runner=workflow_runner,
        workflow_catalog=workflow_catalog,
    )
    informer = JobInformer(gateway, reconciler)
    # P0-6: approval gates are shared evidence.  The runner persists them and
    # resolves ``role:*`` declarations against the organisation directory so
    # the sandbox never needs control-plane credentials.
    approval_store = (
        PgTaskApprovalStore(session_factory)
        if session_factory is not None
        else None
    )
    approval_resolver = None
    if session_factory is not None:
        approval_directory = PgOrgDirectory(session_factory, clock=now)

        async def _resolve_approval(
            raw: list[str], owner_uid: str, required: int
        ) -> tuple[str, ...]:
            membership = await approval_directory.by_uid(owner_uid)
            members = (
                await approval_directory.list_by_org(membership.org_unit_id)
                if membership is not None
                else []
            )
            return resolve_approval_approvers(
                raw,
                members=members,
                now=now(),
                owner_uid=owner_uid,
                required=required,
            )

        approval_resolver = _resolve_approval
    dependencies: Mapping[str, bool] = {
        "pg": True,
        "redis": True,
        "kubernetes": True,
        "object_store": True,
        "task_token": True,
        "namespace_pool": True,
        "policy": True,
    }
    services = RunnerServices(
        heartbeat=heartbeat,
        token_validator=TokenValidator(
            task_token_secret, audience=settings.token_audience, clock=now
        ),
        drain=drain,
        presign=presign,
        job_control=job_control,
        task_repo=tasks,
        ready_check=lambda: all(dependencies.values()),
        namespace_pool=namespace_pool,
        policy_client=policy_client,
        workflow_runner=workflow_runner,
        workflow_catalog=workflow_catalog,
        workflow_engine=workflow_engine,
        approvals=approval_store,
        approval_resolver=approval_resolver,
        audit=repositories.get("audit"),
        production=True,
        ready_dependencies=dependencies,
    )
    resources: list[Any] = [gateway, redis, artifact_reader]
    if engine is not None:
        resources.append(engine)
    return ProductionRunner(
        services=services,
        settings=settings,
        informer=informer,
        reconciler=reconciler,
        launcher=launcher,
        meta_repo=meta_repo,
        repositories=repositories,
        resources=tuple(resources),
    )


def build_pg_api_bundle(
    settings: Any,
    *,
    session_factory: Any,
    redis: Any,
    clock: Callable[[], datetime] | None = None,
):
    """Assemble the API server's production :class:`RepoBundle` (no memory).

    Domain stores are PostgreSQL repositories, including the review workbench
    (cards/actions/feedback) and the SCIM group table.  The access-layer stores
    that do not have PG tables (templates, idempotency fingerprints, outbox,
    cache, tenant status) use Redis so every replica sees the same state.
    Missing PG or Redis dependencies fail at construction time instead of
    silently degrading to process-local memory.  ``transaction()`` binds the
    PG session to every repository used inside the block, so multi-write
    service operations commit or roll back atomically.
    """

    if session_factory is None:
        raise ValidationError("production API bundle requires a PG session factory")
    if redis is None:
        raise ValidationError("production API bundle requires a Redis client")
    from contextlib import asynccontextmanager

    from services.apiserver.repository.pg_selfservice import (
        PgMcpConfigStore,
        PgPatStore,
    )
    from services.apiserver.repository.protocols import RepoBundle
    from services.apiserver.repository.settlements import (
        PgSettlementRepo,
        SettlementPricing,
    )
    from services.apiserver.services.settlement_service import pricing_from
    from tidal.adapters.pg import (
        PgAuditRepo,
        PgEventSink,
        PgFeedbackStore,
        PgQueueRepo,
        PgReviewActionStore,
        PgReviewItemStore,
        PgScimGroupStore,
        PgTaskRepo,
        PgTenantRepo,
        PgUsageRepo,
    )
    from tidal.adapters.pg_api import (
        PgDistributionRepo,
        PgNotificationPreferenceRepo,
    )
    from tidal.adapters.pg_base import bind_session
    from tidal.adapters.redisx import (
        PgRedisReadiness,
        RedisCache,
        RedisIdempotencyRepo,
        RedisOutboxRepo,
        RedisTemplateRepo,
        RedisTenantMetaRepo,
    )

    now = clock or (lambda: datetime.now(UTC))

    @asynccontextmanager
    async def transaction():  # noqa: ANN202
        async with (
            session_factory() as session,
            session.begin(),
            # Bind the session so every PG repository used by the service joins
            # this transaction (review decision + audit commit/rollback as one).
            bind_session(session),
        ):
            yield

    pricing = pricing_from(settings)
    if not isinstance(pricing, SettlementPricing):  # pragma: no cover - defensive
        raise ValidationError("invalid settlement pricing configuration")
    return RepoBundle(
        tasks=PgTaskRepo(session_factory),
        queue=PgQueueRepo(session_factory),
        tenants=PgTenantRepo(session_factory),
        audits=PgAuditRepo(session_factory),
        usage=PgUsageRepo(session_factory),
        templates=RedisTemplateRepo(redis),
        events=PgEventSink(session_factory),
        outbox=RedisOutboxRepo(redis),
        cache=RedisCache(redis),
        idempotency=RedisIdempotencyRepo(redis),
        tenant_meta=RedisTenantMetaRepo(redis),
        readiness=PgRedisReadiness(session_factory, redis),
        transaction=transaction,
        clock=now,
        settlements=PgSettlementRepo(session_factory, clock=now, pricing=pricing),
        distributions=PgDistributionRepo(session_factory),
        notification_prefs=PgNotificationPreferenceRepo(session_factory),
        pats=PgPatStore(session_factory),
        mcp_configs=PgMcpConfigStore(session_factory),
        review_items=PgReviewItemStore(session_factory),
        review_actions=PgReviewActionStore(session_factory),
        feedback=PgFeedbackStore(session_factory),
        scim_groups=PgScimGroupStore(session_factory),
    )


def _reject_memory_repositories(repositories: Mapping[str, Any]) -> None:
    """The production composition root refuses development repositories."""

    from services.runner.repositories import MemoryRunMetadataRepo
    from tidal.adapters.memory import (
        MemoryAuditRepo,
        MemoryEventSink,
        MemoryQueueRepo,
        MemoryTaskRepo,
        MemoryTenantRepo,
        MemoryUsageRepo,
    )

    forbidden = (
        MemoryRunMetadataRepo,
        MemoryTaskRepo,
        MemoryQueueRepo,
        MemoryTenantRepo,
        MemoryAuditRepo,
        MemoryUsageRepo,
        MemoryEventSink,
    )
    for name, repository in repositories.items():
        if isinstance(repository, forbidden):
            raise ValidationError(
                f"memory repository {name!r} is not allowed in production"
            )


def _redis_client(url: str) -> Any:
    if not url:
        raise ValidationError("production runner requires a Redis URL")
    from redis import asyncio as redis_asyncio

    return redis_asyncio.from_url(url, decode_responses=True)


async def _close_resource(resource: Any) -> None:
    for name in ("aclose", "close", "dispose"):
        method = getattr(resource, name, None)
        if method is None:
            continue
        result = method()
        if inspect.isawaitable(result):
            await result
        return


__all__ = [
    "ProductionRunner",
    "S3Presigner",
    "StaticNamespacePool",
    "UnavailablePolicyClient",
    "build_pg_api_bundle",
    "build_production_runner",
    "build_production_runtime",
]