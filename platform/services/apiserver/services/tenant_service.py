"""Tenant provisioning and administration (US-001 / US-018)."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from services.apiserver.auth.jwt import Principal
from services.apiserver.repository.protocols import OutboxEvent, RepoBundle
from services.apiserver.schemas.tenants import (
    TenantCreate,
    TenantRead,
    TenantUpdate,
    tenant_to_read,
)
from services.apiserver.services.audit_service import AuditService
from tidal.errors import Conflict, ForbiddenError, NotFound
from tidal.models import Tenant, TenantQuota

_PRIVILEGED = frozenset({"platform-admin", "auditor"})
_LIST_PAGE_MAX = 100_000


class TenantService:
    def __init__(self, repos: RepoBundle, audit: AuditService) -> None:
        self._repos = repos
        self._audit = audit
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def ensure_for_principal(
        self,
        *,
        uid: str,
        role: str,
        tenant_hint: str | None = None,
        request_id: str = "",
        ip: str | None = None,
    ) -> Tenant:
        if tenant_hint:
            tenant = await self._repos.tenants.get(tenant_hint)
            if tenant is None:
                raise NotFound("tenant not found")
            if role not in _PRIVILEGED and tenant.owner_uid != uid:
                raise ForbiddenError("tenant does not belong to the principal")
            return tenant
        async with self._lock(f"owner:{uid}"):
            existing = await self._employee_tenant(uid)
            if existing is not None:
                return existing
            return await self._provision(uid, request_id=request_id, ip=ip)

    async def _employee_tenant(self, uid: str) -> Tenant | None:
        owned = await self._repos.tenants.by_owner(uid)
        employees = [tenant for tenant in owned if tenant.kind == "employee"]
        employees.sort(key=lambda tenant: (tenant.created_at, tenant.id))
        return employees[0] if employees else None

    async def _provision(self, uid: str, *, request_id: str, ip: str | None) -> Tenant:
        now = self._repos.clock()
        tenant = Tenant(
            id=uuid.uuid4().hex,
            owner_uid=uid,
            display_name=uid,
            kind="employee",
            namespace=f"tidal-u-{uid}",
            quota=TenantQuota(),
            created_at=now,
        )
        await self._persist_tenant(
            tenant,
            action="tenant.provisioned",
            actor=uid,
            request_id=request_id,
            now=now,
            ip=ip,
        )
        return tenant

    async def _persist_tenant(
        self,
        tenant: Tenant,
        *,
        action: str,
        actor: str,
        request_id: str,
        now,
        ip: str | None = None,
    ) -> None:
        async with self._repos.transaction():
            await self._repos.tenants.save(tenant)
            await self._repos.tenant_meta.set_status(tenant.id, "provisioning")
            await self._audit.append(
                tenant_id=tenant.id,
                actor=actor,
                action=action,
                resource_type="tenant",
                resource_id=tenant.id,
                payload={"tenant_id": tenant.id, "namespace": tenant.namespace},
                request_id=request_id,
                ip=ip,
            )
            await self._repos.outbox.append(
                OutboxEvent(
                    topic="tenant.provision_requested",
                    tenant_id=tenant.id,
                    payload={
                        "tenant_id": tenant.id,
                        "namespace": tenant.namespace,
                        "owner_uid": tenant.owner_uid,
                        "quota": tenant.quota.model_dump(mode="json"),
                        "request_id": request_id,
                        "occurred_at": now.isoformat(),
                    },
                    created_at=now,
                    request_id=request_id,
                )
            )

    async def status_of(self, tenant_id: str) -> str:
        return await self._repos.tenant_meta.get_status(tenant_id)

    async def create_tenant(
        self,
        payload: TenantCreate,
        *,
        actor: str,
        request_id: str = "",
    ) -> TenantRead:
        async with self._lock(f"create:{payload.owner_uid}"):
            if (
                payload.kind == "employee"
                and await self._employee_tenant(payload.owner_uid) is not None
            ):
                raise Conflict("employee tenant already exists for owner")
            now = self._repos.clock()
            tenant_id = uuid.uuid4().hex
            tenant = Tenant(
                id=tenant_id,
                owner_uid=payload.owner_uid,
                display_name=payload.display_name,
                kind=payload.kind,
                namespace=self._namespace(payload.kind, payload.owner_uid, tenant_id),
                quota=payload.quota.to_quota(),
                created_at=now,
                org_unit_id=payload.org_unit_id,
                bu=payload.bu,
                data_domain=payload.data_domain,
                sovereignty_profile=payload.sovereignty_profile,
            )
            await self._ensure_namespace_unique(tenant.namespace)
            await self._persist_tenant(
                tenant,
                action="tenant.created",
                actor=actor,
                request_id=request_id,
                now=now,
            )
        return tenant_to_read(tenant, "provisioning")

    async def update_tenant(
        self,
        tenant_id: str,
        payload: TenantUpdate,
        *,
        actor: str,
        request_id: str = "",
    ) -> TenantRead:
        tenant = await self._repos.tenants.get(tenant_id)
        if tenant is None:
            raise NotFound("tenant not found")
        updates: dict[str, Any] = {}
        changed: list[str] = []
        if payload.display_name is not None and payload.display_name != tenant.display_name:
            updates["display_name"] = payload.display_name
            changed.append("display_name")
        if payload.quota is not None:
            quota = payload.quota.to_quota()
            if quota != tenant.quota:
                updates["quota"] = quota
                changed.append("quota")
        updated = tenant.model_copy(update=updates) if updates else tenant
        status = await self.status_of(tenant_id)
        if payload.status is not None and payload.status != status:
            status = payload.status
            changed.append("status")
        async with self._repos.transaction():
            if updates:
                await self._repos.tenants.save(updated)
            if payload.status is not None:
                await self._repos.tenant_meta.set_status(tenant_id, payload.status)
            await self._audit.append(
                tenant_id=tenant_id,
                actor=actor,
                action="tenant.updated",
                resource_type="tenant",
                resource_id=tenant_id,
                payload={"tenant_id": tenant_id, "changed_fields": changed},
                request_id=request_id,
            )
        return tenant_to_read(updated, status)

    async def list_tenants(
        self,
        principal: Principal,
        *,
        page: int,
        limit: int,
    ) -> tuple[list[TenantRead], int]:
        if principal.role in _PRIVILEGED:
            tenants, total = await self._repos.tenants.list(page, limit)
        else:
            owned = await self._visible_tenants(principal)
            total = len(owned)
            start = (page - 1) * limit
            tenants = owned[start : start + limit]
        rows = [tenant_to_read(tenant, await self.status_of(tenant.id)) for tenant in tenants]
        return rows, total

    async def get_tenant(self, principal: Principal, tenant_id: str) -> TenantRead:
        tenant = await self._repos.tenants.get(tenant_id)
        if tenant is None or not await self._can_view(principal, tenant):
            raise NotFound("tenant not found")
        return tenant_to_read(tenant, await self.status_of(tenant.id))

    async def _visible_tenants(self, principal: Principal) -> list[Tenant]:
        if principal.role == "employee":
            owned = await self._repos.tenants.by_owner(principal.uid)
            owned.sort(key=lambda tenant: (tenant.created_at, tenant.id))
            return owned
        tenant = await self._repos.tenants.get(principal.tenant_id)
        return [] if tenant is None else [tenant]

    async def _can_view(self, principal: Principal, tenant: Tenant) -> bool:
        if principal.role in _PRIVILEGED:
            return True
        if principal.role == "employee":
            return tenant.owner_uid == principal.uid
        return tenant.id == principal.tenant_id

    async def _ensure_namespace_unique(self, namespace: str) -> None:
        tenants, _ = await self._repos.tenants.list(1, _LIST_PAGE_MAX)
        if any(tenant.namespace == namespace for tenant in tenants):
            raise Conflict("namespace already exists")

    @staticmethod
    def _namespace(kind: str, owner_uid: str, tenant_id: str) -> str:
        if kind == "employee":
            return f"tidal-u-{owner_uid}"
        if kind == "org_unit":
            return f"tidal-ou-{owner_uid}-{tenant_id[:8]}"
        return f"tidal-t-{owner_uid}-{tenant_id[:8]}"
