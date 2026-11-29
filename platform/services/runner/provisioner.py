"""Declarative tenant provisioning: SSA apply, prune and drift (US-014)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from services.runner.renders.tenant import TenantRenderConfig, render_tenant_bundle
from tidal.errors import NotFound, UpstreamError
from tidal.models import Tenant

FIELD_MANAGER = "tidal-runner"
MANAGED_BY_LABEL = "tidal.io/managed-by"
TEMPLATE_HASH_LABEL = "tidal.io/template-hash"


class ProvisionerGateway(Protocol):
    async def server_side_apply(
        self, obj: dict[str, Any], field_manager: str = FIELD_MANAGER
    ) -> dict[str, Any]: ...

    async def get_object(
        self, api_version: str, kind: str, namespace: str, name: str
    ) -> dict[str, Any] | None: ...

    async def list_managed(self, namespace: str) -> list[dict[str, Any]]: ...

    async def delete_object(self, obj: dict[str, Any]) -> None: ...


@dataclass(frozen=True)
class ObjectRef:
    api_version: str
    kind: str
    namespace: str
    name: str


@dataclass(frozen=True)
class ProvisionResult:
    applied: tuple[ObjectRef, ...] = ()
    degraded: tuple[ObjectRef, ...] = ()
    pruned: tuple[ObjectRef, ...] = ()


def object_ref(obj: dict[str, Any]) -> ObjectRef:
    metadata = obj.get("metadata", {})
    return ObjectRef(
        api_version=str(obj.get("apiVersion", "")),
        kind=str(obj.get("kind", "")),
        namespace=str(metadata.get("namespace", "")),
        name=str(metadata.get("name", "")),
    )


def template_hash(obj: dict[str, Any]) -> str | None:
    labels = obj.get("metadata", {}).get("labels", {})
    return labels.get(TEMPLATE_HASH_LABEL)


def _key(ref: ObjectRef) -> tuple[str, str, str]:
    return (ref.kind, ref.namespace, ref.name)


class TenantProvisioner:
    def __init__(
        self,
        gateway: ProvisionerGateway,
        *,
        config: TenantRenderConfig | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._gateway = gateway
        self._config = config or TenantRenderConfig()
        self._clock = clock or (lambda: datetime.now(UTC))

    async def ensure(self, tenant: Tenant) -> ProvisionResult:
        desired = render_tenant_bundle(tenant, self._config)
        applied: list[ObjectRef] = []
        degraded: list[ObjectRef] = []
        for obj in desired:
            ref = object_ref(obj)
            if await self._up_to_date(obj, ref):
                continue
            try:
                await self._gateway.server_side_apply(obj, FIELD_MANAGER)
            except NotFound:
                if obj["kind"] == "LocalQueue":
                    degraded.append(ref)
                    continue
                raise UpstreamError(
                    f"tenant_apply_failed:{ref.kind}/{ref.name}"
                ) from None
            applied.append(ref)
        pruned = await self._prune(
            tenant.namespace, {_key(object_ref(obj)) for obj in desired}
        )
        return ProvisionResult(
            applied=tuple(applied), degraded=tuple(degraded), pruned=tuple(pruned)
        )

    async def _up_to_date(self, obj: dict[str, Any], ref: ObjectRef) -> bool:
        remote = await self._gateway.get_object(
            ref.api_version, ref.kind, ref.namespace, ref.name
        )
        if remote is None:
            return False
        return template_hash(remote) == template_hash(obj)

    async def _prune(
        self, namespace: str, keep: set[tuple[str, str, str]]
    ) -> list[ObjectRef]:
        removed: list[ObjectRef] = []
        for remote in await self._gateway.list_managed(namespace):
            labels = remote.get("metadata", {}).get("labels", {})
            if labels.get(MANAGED_BY_LABEL) != "tidal":
                continue
            ref = object_ref(remote)
            if _key(ref) in keep:
                continue
            await self._gateway.delete_object(remote)
            removed.append(ref)
        return removed