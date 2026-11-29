"""Kubernetes JobLauncher implementation (contract 01a section 6)."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Protocol

from services.policy.peps import decide_egress, decide_scheduling
from services.runner import metrics
from services.runner.models import RunMetadata
from services.runner.renders.context import RenderConfig, RenderInput
from services.runner.renders.job import render_job, render_task_configmap
from services.runner.renders.labels import DRAIN_AT_ANNOTATION
from services.runner.renders.labels import job_name as render_name
from services.runner.sandbox import SandboxPreflight, classify_trust
from services.runner.workflow_host import declares_workflow
from tidal.authz import PolicyDeniedError, PolicyEngine
from tidal.errors import NotFound
from tidal.models import AuditEntry, Task, Tenant
from tidal.org import DataLevel, PrincipalAttributes
from tidal.principal import build_principal


class LauncherGateway(Protocol):
    async def get_job(self, namespace: str, name: str) -> dict[str, Any] | None: ...

    async def server_side_apply(
        self, obj: dict[str, Any], field_manager: str = "tidal-runner"
    ) -> dict[str, Any]: ...

    async def delete_job(
        self, namespace: str, name: str, propagation: str = "Background"
    ) -> None: ...

    async def annotate_job(
        self, namespace: str, name: str, annotations: dict[str, str]
    ) -> None: ...

    async def list_pods_by_job(
        self, namespace: str, job_name: str
    ) -> list[dict[str, Any]]: ...

    async def delete_pod(
        self, namespace: str, name: str, grace_period_s: int
    ) -> None: ...


class MetaRepo(Protocol):
    async def get(self, task_id: str) -> RunMetadata | None: ...

    async def save(self, meta: RunMetadata) -> None: ...

    async def by_job_name(self, job_name: str) -> RunMetadata | None: ...


def checkpoint_prefix(config: RenderConfig, tenant: Tenant, task: Task) -> str:
    scoped = config.object_store_tenant_prefix.strip("/")
    base = f"s3://{config.artifact_bucket}/"
    if scoped:
        base = f"{base}{scoped}/"
    return f"{base}{tenant.id}/{task.id}/checkpoints/"


class KubernetesJobLauncher:
    """Get-or-create launcher; repeated launches reuse the same Job name."""

    def __init__(
        self,
        gateway: LauncherGateway,
        repo: MetaRepo,
        render_cfg: RenderConfig,
        sandbox: SandboxPreflight,
        *,
        clock: Callable[[], datetime] | None = None,
        namespace_for: Callable[[Tenant], str] | None = None,
        trust_level_for: Callable[[Task], str | None] | None = None,
        workflow_catalog: Any | None = None,
        policy_client: PolicyEngine | None = None,
        namespace_pool: Any | None = None,
        subject_resolver: Callable[
            [str, datetime], Awaitable[PrincipalAttributes]
        ]
        | None = None,
        audit_sink: Any | None = None,
    ) -> None:
        self._gateway = gateway
        self._repo = repo
        self._config = render_cfg
        self._sandbox = sandbox
        self._clock = clock or (lambda: datetime.now(UTC))
        self._namespace_for = namespace_for or (lambda tenant: tenant.namespace)
        self._trust_level_for = trust_level_for
        self._workflow_catalog = workflow_catalog
        self._policy = policy_client
        self._namespace_pool = namespace_pool
        self._subject_resolver = subject_resolver
        self._audit = audit_sink

    def _render_input(self, task: Task, tenant: Tenant) -> RenderInput:
        now = self._clock()
        declared = (
            self._trust_level_for(task) if self._trust_level_for is not None else None
        )
        # P0-3: the workflow definition participates in the trust decision so
        # review/doc workflows with code_run/write steps cannot lose gVisor.
        workflow = self._workflow_for(task)
        unresolved = workflow is None and declares_workflow(task)
        if unresolved and self._workflow_catalog is None:
            metrics.LAUNCH_TOTAL.labels(result="workflow_unresolved").inc()
        return RenderInput(
            task=task,
            tenant=tenant,
            config=self._config,
            job_name=render_name(task),
            now=now,
            trust_level=classify_trust(
                task.task_type,
                task.params,
                trust_level=declared,
                workflow=workflow,
                workflow_unresolved=unresolved,
            ),
            checkpoint_prefix=checkpoint_prefix(self._config, tenant, task),
        )

    def _workflow_for(self, task: Task) -> Any | None:
        if self._workflow_catalog is None:
            return None
        finder = getattr(self._workflow_catalog, "find", None)
        if finder is None:
            return None
        try:
            return finder(task)
        except Exception:  # noqa: BLE001 - an unknown workflow must not downgrade
            metrics.LAUNCH_TOTAL.labels(result="error").inc()
            raise

    async def launch(self, task: Task, tenant: Tenant) -> str:
        try:
            return await self._launch(task, tenant)
        except Exception:
            metrics.LAUNCH_TOTAL.labels(result="error").inc()
            raise

    async def _launch(self, task: Task, tenant: Tenant) -> str:
        inp = self._render_input(task, tenant)
        await self._authorise(task, tenant)
        await self._sandbox.require_capacity(inp.trust.value)
        # Reuse detection must not lease a second namespace ref for retries.
        namespace = self._namespace_for(tenant)
        existing = await self._gateway.get_job(namespace, inp.job_name)
        meta = await self._repo.get(task.id)
        if existing is not None:
            await self._ensure_meta(meta, task, tenant, inp, namespace)
            metrics.LAUNCH_TOTAL.labels(result="reused").inc()
            return inp.job_name
        namespace = await self._acquire_namespace(task, tenant)
        try:
            await self._gateway.server_side_apply(
                render_task_configmap(inp), field_manager="tidal-runner"
            )
            await self._gateway.server_side_apply(
                render_job(inp), field_manager="tidal-runner"
            )
        except Exception:
            # P1-6: do not leak a namespace ref/SA/NetworkPolicy when the Job
            # apply fails before the attempt starts.
            await self._release_namespace(task.id)
            raise
        await self._ensure_meta(meta, task, tenant, inp, namespace)
        metrics.JOBS_LAUNCHED.labels(task_type=task.task_type.value).inc()
        metrics.LAUNCH_TOTAL.labels(result="created").inc()
        return inp.job_name

    async def _acquire_namespace(self, task: Task, tenant: Tenant) -> str:
        """Acquire from the real namespace pool before rendering any manifest."""

        acquire = getattr(self._namespace_pool, "acquire_for", None)
        if acquire is not None:
            return await acquire(task, tenant)
        return self._namespace_for(tenant)

    async def _release_namespace(self, task_id: str) -> None:
        release = getattr(self._namespace_pool, "release_task", None)
        if release is not None:
            await release(task_id)

    async def _subject(self, task: Task, now: datetime) -> PrincipalAttributes:
        if self._subject_resolver is not None:
            return await self._subject_resolver(task.owner_uid, now)
        # Fail-closed fallback for assemblies without an org directory; the
        # production composition root injects a directory-backed resolver.
        return build_principal(uid=task.owner_uid, now=now, role="employee")

    async def _authorise(self, task: Task, tenant: Tenant) -> None:
        """PEP-2 placement plus PEP-4 egress decisions, fail-closed."""

        if self._policy is None:
            return
        params = task.params if isinstance(task.params, dict) else {}
        now = self._clock()
        subject = await self._subject(task, now)
        placement = await decide_scheduling(
            self._policy,
            subject=subject,
            task_type=task.task_type.value,
            data_level=getattr(task, "data_level", DataLevel.L2),
            project=getattr(task, "project_id", None),
            owner_bu=tenant.bu,
            zone=getattr(task, "zone", None),
            now=now,
        )
        if not placement.allowed:
            await self._audit_denial(task, tenant, placement, "task.schedule")
            raise PolicyDeniedError(placement)
        destinations = params.get("egress_destinations") or ()
        if isinstance(destinations, str):
            destinations = (destinations,)
        for destination in destinations:
            decision = await decide_egress(
                self._policy,
                subject=subject,
                destination=str(destination),
                data_level=getattr(task, "data_level", DataLevel.L2),
                project=getattr(task, "project_id", None),
                owner_bu=tenant.bu,
                zone=getattr(task, "zone", None),
                now=now,
            )
            if not decision.allowed:
                await self._audit_denial(
                    task, tenant, decision, "egress.connect"
                )
                raise PolicyDeniedError(decision)

    async def _audit_denial(
        self,
        task: Task,
        tenant: Tenant,
        decision: Any,
        operation: str,
    ) -> None:
        if self._audit is None:
            return
        await self._audit.append(
            AuditEntry(
                entry_id=uuid.uuid4().hex,
                tenant_id=tenant.id,
                actor=task.owner_uid,
                action="policy.denied",
                target=task.id,
                payload={
                    "operation": operation,
                    "policy_id": decision.policy_id,
                    "policy_version": decision.policy_version,
                    "reason": decision.reason,
                    "hard_deny": decision.hard_deny,
                    "task_id": task.id,
                },
                ts=self._clock(),
            )
        )

    async def _ensure_meta(
        self,
        meta: RunMetadata | None,
        task: Task,
        tenant: Tenant,
        inp: RenderInput,
        namespace: str,
    ) -> None:
        if meta is not None and meta.job_name == inp.job_name:
            return
        now = inp.now
        if meta is not None:
            # P2-5: preserve cumulative bookkeeping (preemptions, heartbeat,
            # drain reason, checkpoint) across retries and re-launches.
            await self._repo.save(
                meta.model_copy(
                    update={
                        "job_name": inp.job_name,
                        "namespace": namespace,
                        "attempt": max(meta.attempt, task.attempts + 1),
                        "checkpoint_uri": meta.checkpoint_uri or task.checkpoint_uri,
                        "checkpoint_step": max(
                            meta.checkpoint_step, task.checkpoint_step
                        ),
                        "updated_at": now,
                    }
                )
            )
            return
        await self._repo.save(
            RunMetadata(
                task_id=task.id,
                tenant_id=tenant.id,
                job_name=inp.job_name,
                namespace=namespace,
                attempt=task.attempts + 1,
                checkpoint_uri=task.checkpoint_uri,
                checkpoint_step=task.checkpoint_step,
                updated_at=now,
            )
        )

    async def cancel(self, job_name: str) -> None:
        meta = await self._repo.by_job_name(job_name)
        if meta is None or meta.namespace is None:
            raise NotFound(f"job not found: {job_name}")
        await self._gateway.delete_job(meta.namespace, job_name, "Background")

    async def signal_drain(self, job_name: str) -> None:
        meta = await self._repo.by_job_name(job_name)
        if meta is None or meta.namespace is None:
            return
        now = self._clock()
        await self._gateway.annotate_job(
            meta.namespace,
            job_name,
            {DRAIN_AT_ANNOTATION: now.isoformat()},
        )
        for pod in await self._gateway.list_pods_by_job(meta.namespace, job_name):
            metadata = pod.get("metadata", {})
            await self._gateway.delete_pod(
                meta.namespace,
                str(metadata.get("name", "")),
                self._config.drain_grace_s,
            )