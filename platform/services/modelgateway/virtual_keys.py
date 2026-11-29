"""Virtual keys (root -> tenant -> task) with model whitelists and budgets.

A virtual key is a gateway token, never an upstream provider secret.  The
plaintext token is returned exactly once at issuance; the registry stores only
its SHA-256 digest.  Parents cap children: models, budget, rpm/tpm and TTL can
only be narrowed, and revoking a tenant key cascades to its task keys.
"""

from __future__ import annotations

import hashlib
import inspect
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from services.modelgateway.ratelimit import (
    BucketResult,
    RateLimitUnavailable,
    RedisTokenBucket,
)
from services.modelgateway.routing import resolve_model
from services.modelgateway.schemas import EndpointSet
from tidal.adapters.vault_crypto import append_audit
from tidal.errors import ForbiddenError, NotFound, ValidationError
from tidal.models import require_aware
from tidal.ports import AuditRepo

DEFAULT_TASK_KEY_TTL_S = 86_400
DEFAULT_TENANT_KEY_TTL_S = 30 * 86_400


class VirtualKeyTier(StrEnum):
    ROOT = "root"
    TENANT = "tenant"
    TASK = "task"


class VirtualKey(BaseModel):
    """Metadata for one virtual key (no secret material)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    key_id: str = Field(min_length=1)
    tier: VirtualKeyTier
    tenant_id: str | None = None
    task_id: str | None = None
    owner_uid: str = Field(min_length=1)
    parent_key_id: str | None = None
    allowed_models: frozenset[str] = frozenset()
    budget: int | None = Field(default=None, gt=0)
    rpm: int | None = Field(default=None, gt=0)
    tpm: int | None = Field(default=None, gt=0)
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None = None

    @model_validator(mode="after")
    def _tier_binding(self) -> VirtualKey:
        if self.tier is VirtualKeyTier.ROOT:
            if self.tenant_id is not None or self.task_id is not None:
                raise ValueError("root keys cannot be bound to a tenant or task")
        elif self.tier is VirtualKeyTier.TENANT:
            if not self.tenant_id or self.task_id is not None:
                raise ValueError("tenant keys require tenant_id and no task_id")
            if not self.allowed_models:
                raise ValueError("tenant keys require a non-empty model whitelist")
        else:
            if not self.tenant_id or not self.task_id:
                raise ValueError("task keys require tenant_id and task_id")
            if not self.allowed_models:
                raise ValueError("task keys require a non-empty model whitelist")
        return self

    def is_active(self, now: datetime) -> bool:
        return self.revoked_at is None and now < self.expires_at

    def allows_model(self, model: str) -> bool:
        if self.tier is VirtualKeyTier.ROOT and not self.allowed_models:
            return True
        return model in self.allowed_models

    def revoked(self, now: datetime) -> VirtualKey:
        return self.model_copy(update={"revoked_at": now})


class IssuedKey(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    key: VirtualKey
    token: str = Field(min_length=1, repr=False)


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class VirtualKeyRegistry:
    def __init__(
        self,
        *,
        clock=None,  # noqa: ANN001
        token_factory=None,  # noqa: ANN001
        max_task_ttl_s: int = DEFAULT_TASK_KEY_TTL_S,
        max_tenant_ttl_s: int = DEFAULT_TENANT_KEY_TTL_S,
        audit: AuditRepo | None = None,
    ) -> None:
        self._clock = clock or (lambda: datetime.now(UTC))
        self._token_factory = token_factory or (
            lambda: "tvk_" + secrets.token_urlsafe(32)
        )
        self._max_task_ttl = max_task_ttl_s
        self._max_tenant_ttl = max_tenant_ttl_s
        self._audit = audit
        self._keys: dict[str, VirtualKey] = {}
        self._tokens: dict[str, str] = {}

    def _now(self) -> datetime:
        return require_aware(self._clock(), "now")

    def _issue(
        self,
        key: VirtualKey,
        *,
        actor: str,
        action: str,
        payload: dict[str, Any] | None = None,
    ) -> IssuedKey:
        token = self._token_factory()
        self._keys[key.key_id] = key
        self._tokens[_digest(token)] = key.key_id
        if payload is not None:
            payload = {**payload, "key_id": key.key_id, "tier": key.tier.value}
        return IssuedKey(key=key, token=token)

    async def _audit_issue(self, issued: IssuedKey, actor: str) -> None:
        await append_audit(
            self._audit,
            "model.key_issued",
            actor,
            {
                "key_id": issued.key.key_id,
                "tier": issued.key.tier.value,
                "tenant_id": issued.key.tenant_id,
                "task_id": issued.key.task_id,
                "allowed_models": sorted(issued.key.allowed_models),
            },
            now=self._now(),
        )

    def resolve(self, token: str) -> VirtualKey | None:
        if not token:
            return None
        key_id = self._tokens.get(_digest(token))
        return self._keys.get(key_id) if key_id else None

    def resolve_active(
        self, token: str, *, now: datetime | None = None
    ) -> VirtualKey | None:
        """Resolve a token and verify it and every ancestor are still active.

        Revocation must be transitive: revoking a root/tenant key invalidates
        already-issued task tokens even though their own ``revoked_at`` was
        never touched by the caller.
        """

        key = self.resolve(token)
        if key is None:
            return None
        now = now or self._now()
        seen: set[str] = set()
        current: VirtualKey | None = key
        while current is not None:
            if current.key_id in seen or not current.is_active(now):
                return None
            seen.add(current.key_id)
            if current.parent_key_id is None:
                return key
            current = self._keys.get(current.parent_key_id)
            if current is None:
                return None
        return key

    def get(self, key_id: str) -> VirtualKey | None:
        return self._keys.get(key_id)

    def _require_parent(self, parent_token: str, tier: VirtualKeyTier) -> VirtualKey:
        parent = self.resolve(parent_token)
        if parent is None:
            raise ForbiddenError("virtual key parent is unknown", code="invalid_key")
        if not parent.is_active(self._now()):
            raise ForbiddenError("virtual key parent is revoked or expired", code="invalid_key")
        if parent.tier is not tier:
            raise ForbiddenError(
                f"{tier.value} key must be issued by a "
                f"{VirtualKeyTier.ROOT.value if tier is VirtualKeyTier.TENANT else VirtualKeyTier.TENANT.value} key",
                code="invalid_key",
            )
        return parent

    @staticmethod
    def _subset(child: frozenset[str], parent: VirtualKey) -> frozenset[str]:
        if parent.allowed_models and not child <= parent.allowed_models:
            raise ValidationError("child model whitelist exceeds the parent")
        return child

    @staticmethod
    def _cap(name: str, child: int | None, parent: int | None) -> int | None:
        if child is None or parent is None:
            return child
        if child > parent:
            raise ValidationError(f"{name} exceeds the parent key")
        return child

    def _ttl(self, requested: int, parent: VirtualKey, max_ttl: int) -> int:
        if isinstance(requested, bool) or not isinstance(requested, int) or requested <= 0:
            raise ValidationError("key ttl_s must be a positive integer")
        now = self._now()
        remaining = int((parent.expires_at - now).total_seconds())
        effective = min(requested, max_ttl, remaining)
        if effective <= 0:
            raise ValidationError("parent key has no remaining lifetime")
        return effective

    async def issue_root(
        self,
        *,
        owner_uid: str,
        ttl_s: int = DEFAULT_TENANT_KEY_TTL_S,
        allowed_models: frozenset[str] = frozenset(),
        budget: int | None = None,
        rpm: int | None = None,
        tpm: int | None = None,
    ) -> IssuedKey:
        now = self._now()
        key = VirtualKey(
            key_id=uuid.uuid4().hex,
            tier=VirtualKeyTier.ROOT,
            owner_uid=owner_uid,
            allowed_models=frozenset(allowed_models),
            budget=budget,
            rpm=rpm,
            tpm=tpm,
            created_at=now,
            expires_at=now + timedelta(seconds=ttl_s),
        )
        issued = self._issue(key, actor=owner_uid, action="model.key_issued")
        await self._audit_issue(issued, owner_uid)
        return issued

    async def issue_tenant(
        self,
        *,
        parent_token: str,
        tenant_id: str,
        owner_uid: str,
        allowed_models: frozenset[str],
        ttl_s: int,
        budget: int | None = None,
        rpm: int | None = None,
        tpm: int | None = None,
    ) -> IssuedKey:
        parent = self._require_parent(parent_token, VirtualKeyTier.ROOT)
        models = self._subset(frozenset(allowed_models), parent)
        now = self._now()
        key = VirtualKey(
            key_id=uuid.uuid4().hex,
            tier=VirtualKeyTier.TENANT,
            tenant_id=tenant_id,
            owner_uid=owner_uid,
            parent_key_id=parent.key_id,
            allowed_models=models,
            budget=self._cap("budget", budget, parent.budget),
            rpm=self._cap("rpm", rpm, parent.rpm),
            tpm=self._cap("tpm", tpm, parent.tpm),
            created_at=now,
            expires_at=now + timedelta(seconds=self._ttl(ttl_s, parent, self._max_tenant_ttl)),
        )
        issued = self._issue(key, actor=owner_uid, action="model.key_issued")
        await self._audit_issue(issued, owner_uid)
        return issued

    async def issue_task(
        self,
        *,
        parent_token: str,
        task_id: str,
        owner_uid: str,
        ttl_s: int,
        allowed_models: frozenset[str] | None = None,
        budget: int | None = None,
        rpm: int | None = None,
        tpm: int | None = None,
    ) -> IssuedKey:
        parent = self._require_parent(parent_token, VirtualKeyTier.TENANT)
        if not isinstance(task_id, str) or not task_id:
            raise ValidationError("task keys require a task_id")
        if not isinstance(owner_uid, str) or not owner_uid:
            raise ValidationError("task keys require an owner_uid")
        models = self._subset(
            frozenset(allowed_models) if allowed_models is not None else parent.allowed_models,
            parent,
        )
        now = self._now()
        key = VirtualKey(
            key_id=uuid.uuid4().hex,
            tier=VirtualKeyTier.TASK,
            tenant_id=parent.tenant_id,
            task_id=task_id,
            owner_uid=owner_uid,
            parent_key_id=parent.key_id,
            allowed_models=models,
            budget=self._cap("budget", budget, parent.budget),
            rpm=self._cap("rpm", rpm, parent.rpm),
            tpm=self._cap("tpm", tpm, parent.tpm),
            created_at=now,
            expires_at=now + timedelta(seconds=self._ttl(ttl_s, parent, self._max_task_ttl)),
        )
        issued = self._issue(key, actor=owner_uid, action="model.key_issued")
        await self._audit_issue(issued, owner_uid)
        return issued

    async def revoke(self, key_id: str, *, actor: str) -> int:
        key = self._keys.get(key_id)
        if key is None:
            raise NotFound("virtual key not found")
        now = self._now()
        revoked = 0
        # Walk the whole subtree (root -> tenant -> task).  The previous
        # one-level cascade left grandchild tokens usable after a root revoke.
        pending = [key_id]
        visited: set[str] = set()
        while pending:
            current = pending.pop()
            if current in visited:
                continue
            visited.add(current)
            item = self._keys.get(current)
            if item is None:
                continue
            if item.revoked_at is None:
                self._keys[current] = item.revoked(now)
                revoked += 1
            pending.extend(
                child_id
                for child_id, child in self._keys.items()
                if child.parent_key_id == current and child_id not in visited
            )
        await append_audit(
            self._audit,
            "model.key_revoked",
            actor,
            {"key_id": key_id, "revoked": revoked},
            now=now,
        )
        return revoked


class KeyRateLimiter:
    """Per-key rpm bucket (key id + rpm pair identifies the bucket)."""

    def __init__(
        self,
        redis,  # noqa: ANN001
        *,
        fail_open: bool = True,
        key_prefix: str = "mgw:rlkey:",
        metrics=None,  # noqa: ANN001
    ) -> None:
        self._redis = redis
        self._fail_open = fail_open
        self._prefix = key_prefix
        self._metrics = metrics
        self._buckets: dict[tuple[str, int], RedisTokenBucket] = {}

    def _bucket(self, key_id: str, rpm: int) -> RedisTokenBucket:
        cache_key = (key_id, rpm)
        bucket = self._buckets.get(cache_key)
        if bucket is None:
            bucket = RedisTokenBucket(
                self._redis,
                f"{self._prefix}{key_id}",
                capacity=rpm,
                refill_per_s=rpm / 60.0,
            )
            self._buckets[cache_key] = bucket
        return bucket

    async def check(self, key_id: str, rpm: int, *, now_ms: int | None = None) -> BucketResult:
        if isinstance(rpm, bool) or not isinstance(rpm, int) or rpm <= 0:
            raise ValidationError("rpm must be a positive integer")
        try:
            result = await self._bucket(key_id, rpm).acquire(now_ms=now_ms)
        except ValidationError:
            raise
        except Exception:  # noqa: BLE001 - limiter policy below
            if self._metrics is not None:
                self._metrics.ratelimit_degraded()
            if not self._fail_open:
                raise RateLimitUnavailable("key rate limiter backend unavailable") from None
            return BucketResult(True, 0, 0)
        if not result.allowed and self._metrics is not None:
            self._metrics.ratelimit_denied(key_id)
        return result


class ModelAdminService:
    """Audited model-catalog changes (alias/weight) with a version counter."""

    ADMIN_ROLE = "platform-admin"

    def __init__(
        self,
        endpoint_set: EndpointSet,
        *,
        audit: AuditRepo | None = None,
        clock=None,  # noqa: ANN001
    ) -> None:
        self._endpoint_set = endpoint_set
        self._audit = audit
        self._clock = clock or (lambda: datetime.now(UTC))
        self._version = 0

    @property
    def endpoint_set(self) -> EndpointSet:
        return self._endpoint_set

    @property
    def catalog_version(self) -> int:
        return self._version

    async def update(
        self,
        *,
        actor_uid: str,
        roles: frozenset[str] | set[str],
        model_aliases: dict[str, str],
    ) -> EndpointSet:
        if self.ADMIN_ROLE not in roles:
            raise ForbiddenError(
                "model catalog changes require platform-admin", code="insufficient_role"
            )
        aliases = {str(alias): str(target) for alias, target in model_aliases.items()}
        if not aliases or any(not alias or not target for alias, target in aliases.items()):
            raise ValidationError("model_aliases must be a non-empty mapping")
        for target in aliases.values():
            if resolve_model(target, self._endpoint_set) is None:
                raise ValidationError(f"alias target {target!r} does not resolve")
        updated = self._endpoint_set.model_copy(update={"model_aliases": aliases})
        self._endpoint_set = updated
        self._version += 1
        await append_audit(
            self._audit,
            "model.catalog_updated",
            actor_uid,
            {
                "model_aliases": aliases,
                "catalog_version": self._version,
            },
            now=require_aware(self._clock(), "now"),
        )
        return updated


class RedisVirtualKeyRegistry:
    """Shared virtual-key registry (P1-5: cross-process tvk validation).

    Issuance happens in the API server while validation happens in the model
    gateway; an in-process dictionary made issued keys invisible to every other
    replica and revocation ineffective.  This registry stores key metadata and
    the SHA-256 token digest in Redis so both services resolve the same state.
    Plaintext tokens are never persisted.
    """

    def __init__(
        self,
        redis,  # noqa: ANN001
        *,
        clock=None,  # noqa: ANN001
        token_factory=None,  # noqa: ANN001
        max_task_ttl_s: int = DEFAULT_TASK_KEY_TTL_S,
        max_tenant_ttl_s: int = DEFAULT_TENANT_KEY_TTL_S,
        audit: AuditRepo | None = None,
        prefix: str = "tidal:tvk",
    ) -> None:
        self._redis = redis
        self._clock = clock or (lambda: datetime.now(UTC))
        self._token_factory = token_factory or (
            lambda: "tvk_" + secrets.token_urlsafe(32)
        )
        self._max_task_ttl = max_task_ttl_s
        self._max_tenant_ttl = max_tenant_ttl_s
        self._audit = audit
        self._prefix = prefix

    def _now(self) -> datetime:
        return require_aware(self._clock(), "now")

    def _key_slot(self, key_id: str) -> str:
        return f"{self._prefix}:key:{key_id}"

    def _token_slot(self, token: str) -> str:
        return f"{self._prefix}:token:{_digest(token)}"

    def _children_slot(self, key_id: str) -> str:
        return f"{self._prefix}:children:{key_id}"

    @staticmethod
    def _ttl(key: VirtualKey, now: datetime) -> int:
        return max(1, int((key.expires_at - now).total_seconds()))

    async def _store(self, key: VirtualKey, token: str) -> None:
        now = self._now()
        ttl = self._ttl(key, now)
        payload = key.model_dump_json()
        pipe = self._redis.pipeline()
        pipe.set(self._key_slot(key.key_id), payload, ex=ttl)
        pipe.set(self._token_slot(token), key.key_id, ex=ttl)
        if key.parent_key_id:
            pipe.sadd(self._children_slot(key.parent_key_id), key.key_id)
            pipe.expire(self._children_slot(key.parent_key_id), ttl + 60)
        await pipe.execute()

    async def _load(self, key_id: str) -> VirtualKey | None:
        raw = await self._redis.get(self._key_slot(key_id))
        if raw is None:
            return None
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode()
        return VirtualKey.model_validate_json(raw)

    async def _issue(
        self,
        key: VirtualKey,
        *,
        actor: str,
        action: str,
    ) -> IssuedKey:
        token = self._token_factory()
        await self._store(key, token)
        await append_audit(
            self._audit,
            action,
            actor,
            {
                "key_id": key.key_id,
                "tier": key.tier.value,
                "tenant_id": key.tenant_id,
                "task_id": key.task_id,
                "allowed_models": sorted(key.allowed_models),
            },
            now=self._now(),
        )
        return IssuedKey(key=key, token=token)

    async def _require_parent(
        self, parent_token: str, tier: VirtualKeyTier
    ) -> VirtualKey:
        parent = await self.resolve(parent_token)
        if parent is None:
            raise ForbiddenError("virtual key parent is unknown", code="invalid_key")
        if not parent.is_active(self._now()):
            raise ForbiddenError(
                "virtual key parent is revoked or expired", code="invalid_key"
            )
        if parent.tier is not tier:
            raise ForbiddenError(
                f"{tier.value} key must be issued by the "
                f"{VirtualKeyTier.ROOT.value if tier is VirtualKeyTier.TENANT else VirtualKeyTier.TENANT.value} key",
                code="invalid_key",
            )
        return parent

    async def resolve(self, token: str) -> VirtualKey | None:
        if not token:
            return None
        key_id = await self._redis.get(self._token_slot(token))
        if key_id is None:
            return None
        if isinstance(key_id, (bytes, bytearray)):
            key_id = key_id.decode()
        return await self._load(str(key_id))

    async def resolve_active(
        self, token: str, *, now: datetime | None = None
    ) -> VirtualKey | None:
        key = await self.resolve(token)
        if key is None:
            return None
        moment = now or self._now()
        seen: set[str] = set()
        current: VirtualKey | None = key
        while current is not None:
            if current.key_id in seen or not current.is_active(moment):
                return None
            seen.add(current.key_id)
            if current.parent_key_id is None:
                return key
            current = await self._load(current.parent_key_id)
            if current is None:
                return None
        return key

    async def get(self, key_id: str) -> VirtualKey | None:
        return await self._load(key_id)

    async def issue_root(
        self,
        *,
        owner_uid: str,
        ttl_s: int = DEFAULT_TENANT_KEY_TTL_S,
        allowed_models: frozenset[str] = frozenset(),
        budget: int | None = None,
        rpm: int | None = None,
        tpm: int | None = None,
    ) -> IssuedKey:
        now = self._now()
        key = VirtualKey(
            key_id=uuid.uuid4().hex,
            tier=VirtualKeyTier.ROOT,
            owner_uid=owner_uid,
            allowed_models=frozenset(allowed_models),
            budget=budget,
            rpm=rpm,
            tpm=tpm,
            created_at=now,
            expires_at=now + timedelta(seconds=ttl_s),
        )
        return await self._issue(key, actor=owner_uid, action="model.key_issued")

    async def issue_tenant(
        self,
        *,
        parent_token: str,
        tenant_id: str,
        owner_uid: str,
        allowed_models: frozenset[str],
        ttl_s: int,
        budget: int | None = None,
        rpm: int | None = None,
        tpm: int | None = None,
    ) -> IssuedKey:
        parent = await self._require_parent(parent_token, VirtualKeyTier.ROOT)
        models = VirtualKeyRegistry._subset(frozenset(allowed_models), parent)
        now = self._now()
        key = VirtualKey(
            key_id=uuid.uuid4().hex,
            tier=VirtualKeyTier.TENANT,
            tenant_id=tenant_id,
            owner_uid=owner_uid,
            parent_key_id=parent.key_id,
            allowed_models=models,
            budget=VirtualKeyRegistry._cap("budget", budget, parent.budget),
            rpm=VirtualKeyRegistry._cap("rpm", rpm, parent.rpm),
            tpm=VirtualKeyRegistry._cap("tpm", tpm, parent.tpm),
            created_at=now,
            expires_at=now
            + timedelta(
                seconds=VirtualKeyRegistry._ttl(
                    self, ttl_s, parent, self._max_tenant_ttl
                )
            ),
        )
        return await self._issue(key, actor=owner_uid, action="model.key_issued")

    async def issue_task(
        self,
        *,
        parent_token: str,
        task_id: str,
        owner_uid: str,
        ttl_s: int,
        allowed_models: frozenset[str] | None = None,
        budget: int | None = None,
        rpm: int | None = None,
        tpm: int | None = None,
    ) -> IssuedKey:
        parent = await self._require_parent(parent_token, VirtualKeyTier.TENANT)
        if not isinstance(task_id, str) or not task_id:
            raise ValidationError("task keys require a task_id")
        if not isinstance(owner_uid, str) or not owner_uid:
            raise ValidationError("task keys require an owner_uid")
        models = VirtualKeyRegistry._subset(
            frozenset(allowed_models)
            if allowed_models is not None
            else parent.allowed_models,
            parent,
        )
        now = self._now()
        key = VirtualKey(
            key_id=uuid.uuid4().hex,
            tier=VirtualKeyTier.TASK,
            tenant_id=parent.tenant_id,
            task_id=task_id,
            owner_uid=owner_uid,
            parent_key_id=parent.key_id,
            allowed_models=models,
            budget=VirtualKeyRegistry._cap("budget", budget, parent.budget),
            rpm=VirtualKeyRegistry._cap("rpm", rpm, parent.rpm),
            tpm=VirtualKeyRegistry._cap("tpm", tpm, parent.tpm),
            created_at=now,
            expires_at=now
            + timedelta(
                seconds=VirtualKeyRegistry._ttl(
                    self, ttl_s, parent, self._max_task_ttl
                )
            ),
        )
        return await self._issue(key, actor=owner_uid, action="model.key_issued")

    async def revoke(self, key_id: str, *, actor: str) -> int:
        key = await self._load(key_id)
        if key is None:
            raise NotFound("virtual key not found")
        now = self._now()
        revoked = 0
        pending = [key_id]
        visited: set[str] = set()
        while pending:
            current_id = pending.pop()
            if current_id in visited:
                continue
            visited.add(current_id)
            item = await self._load(current_id)
            if item is None:
                continue
            if item.revoked_at is None:
                updated = item.revoked(now)
                await self._redis.set(
                    self._key_slot(current_id),
                    updated.model_dump_json(),
                    keepttl=True,
                )
                revoked += 1
            children = await self._redis.smembers(self._children_slot(current_id))
            for child in children:
                child_id = (
                    child.decode()
                    if isinstance(child, (bytes, bytearray))
                    else str(child)
                )
                if child_id not in visited:
                    pending.append(child_id)
        await append_audit(
            self._audit,
            "model.key_revoked",
            actor,
            {"key_id": key_id, "revoked": revoked},
            now=now,
        )
        return revoked


def resolve_active_maybe_async(registry: Any, token: str):
    """Call ``resolve_active`` on sync or async registries uniformly."""

    result = registry.resolve_active(token)
    return result if inspect.isawaitable(result) else result


__all__ = [
    "DEFAULT_TASK_KEY_TTL_S",
    "DEFAULT_TENANT_KEY_TTL_S",
    "IssuedKey",
    "KeyRateLimiter",
    "ModelAdminService",
    "RedisVirtualKeyRegistry",
    "VirtualKey",
    "VirtualKeyRegistry",
    "VirtualKeyTier",
]