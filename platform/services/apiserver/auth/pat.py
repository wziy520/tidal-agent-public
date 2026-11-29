"""Personal access token issuance, hashing and request authentication.

Tokens use the ``pat_<uid>_<random>`` shape but are looked up by their SHA-256
hash, never parsed back into an owner.  Every accepted use is audited and
updates ``last_used``; revoked, expired and offboarded owners fail closed.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import uuid
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Any

import structlog

from services.apiserver.auth.jwt import Principal
from services.apiserver.settings import APISettings
from tidal.errors import (
    AuthError,
    Conflict,
    ForbiddenError,
    NotFound,
    UpstreamError,
    ValidationError,
)
from tidal.selfservice import (
    DEFAULT_PAT_SCOPES,
    PAT_PREFIX,
    PAT_SCOPES,
    SCOPE_MCP_CONFIGURE,
    SCOPE_PATS_MANAGE,
    SCOPE_TASKS_READ,
    SCOPE_TASKS_WRITE,
    PersonalAccessToken,
)

logger = structlog.get_logger("tidal.apiserver.pat")

PAT_RANDOM_BYTES = 32
PAT_HASH_DOMAIN = "tidal-pat-v1:"
INACTIVE_MEMBERSHIP = frozenset({"terminated", "suspended"})

# Request path -> (methods, required scope).  PATs are deny-by-default: a path
# not listed here cannot be used by a token, even if the underlying role gate
# would allow the user.
_SCOPE_RULES: tuple[tuple[frozenset[str], re.Pattern[str], str | None], ...] = (
    (frozenset({"GET"}), re.compile(r"^/api/v1/auth/me$"), None),
    (frozenset({"GET", "POST"}), re.compile(r"^/api/v1/auth/pats$"), SCOPE_PATS_MANAGE),
    (
        frozenset({"DELETE"}),
        re.compile(r"^/api/v1/auth/pats/[^/]+$"),
        SCOPE_PATS_MANAGE,
    ),
    (frozenset({"GET"}), re.compile(r"^/api/v1/tasks(?:$|/)"), SCOPE_TASKS_READ),
    (frozenset({"POST"}), re.compile(r"^/api/v1/tasks$"), SCOPE_TASKS_WRITE),
    (
        frozenset({"POST"}),
        re.compile(r"^/api/v1/tasks/[^/]+/cancel$"),
        SCOPE_TASKS_WRITE,
    ),
    (
        frozenset({"POST"}),
        re.compile(r"^/api/v1/distributions/[^/]+/retry$"),
        SCOPE_TASKS_WRITE,
    ),
    (frozenset({"GET"}), re.compile(r"^/api/v1/queue/"), SCOPE_TASKS_READ),
    (frozenset({"GET"}), re.compile(r"^/api/v1/tidal/"), SCOPE_TASKS_READ),
    (frozenset({"GET"}), re.compile(r"^/api/v1/templates"), SCOPE_TASKS_READ),
    (frozenset({"GET"}), re.compile(r"^/api/v1/usage"), SCOPE_TASKS_READ),
    (
        frozenset({"GET"}),
        re.compile(r"^/api/v1/notifications"),
        SCOPE_TASKS_READ,
    ),
    (
        frozenset({"GET"}),
        re.compile(r"^/api/v1/settlements"),
        "settlements:read",
    ),
    (
        frozenset({"GET"}),
        re.compile(r"^/api/v1/credentials"),
        "credentials:read",
    ),
    (
        frozenset({"POST", "DELETE"}),
        re.compile(r"^/api/v1/credentials"),
        "credentials:write",
    ),
    (frozenset({"GET"}), re.compile(r"^/api/v1/mcp/"), SCOPE_MCP_CONFIGURE),
    (
        frozenset({"POST", "PUT", "DELETE", "PATCH"}),
        re.compile(r"^/api/v1/mcp/"),
        SCOPE_MCP_CONFIGURE,
    ),
)


def looks_like_pat(token: str) -> bool:
    return token.startswith(PAT_PREFIX)


def hash_token(token: str) -> str:
    material = f"{PAT_HASH_DOMAIN}{token}".encode()
    return hashlib.sha256(material).hexdigest()


def generate_token(owner_uid: str) -> tuple[str, str]:
    """Return ``(plaintext, hash)``; the plaintext is shown exactly once."""

    random_part = secrets.token_urlsafe(PAT_RANDOM_BYTES)
    plaintext = f"{PAT_PREFIX}{owner_uid}_{random_part}"
    return plaintext, hash_token(plaintext)


def normalize_scopes(scopes: Iterable[str] | None) -> tuple[str, ...]:
    if scopes is None:
        return DEFAULT_PAT_SCOPES
    ordered: list[str] = []
    for raw in scopes:
        scope = str(raw).strip()
        if not scope:
            continue
        if scope not in PAT_SCOPES:
            raise ValidationError(f"unknown PAT scope: {scope!r}")
        if scope not in ordered:
            ordered.append(scope)
    if not ordered:
        raise ValidationError("at least one scope is required")
    return tuple(ordered)


def required_scope(method: str, path: str) -> str | None:
    """Return the scope required for a PAT request, or ``None`` when allowed."""

    for methods, pattern, scope in _SCOPE_RULES:
        if method.upper() in methods and pattern.match(path):
            return scope
    return ""


def enforce_route_scope(principal: Principal, method: str, path: str) -> None:
    if principal.auth_kind != "pat":
        return
    if path.startswith("/mcp/"):
        # The platform MCP server enforces per-tool scopes itself.
        return
    scope = required_scope(method, path)
    if scope is None:
        return
    if scope == "":
        raise ForbiddenError(
            "personal access token cannot access this endpoint",
            code="pat_scope_denied",
        )
    if not principal.has_scope(scope):
        raise ForbiddenError(
            f"personal access token is missing the {scope!r} scope",
            code="pat_scope_denied",
        )


class PatService:
    """Token lifecycle over a :class:`~tidal.selfservice.PatStore`."""

    def __init__(
        self,
        store,
        settings: APISettings,
        *,
        audit=None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._settings = settings
        self._audit = audit
        self._clock = clock

    def _now(self) -> datetime:
        if self._clock is not None:
            return self._clock()
        return datetime.now().astimezone()

    async def create(
        self,
        *,
        principal: Principal,
        name: str,
        scopes: Iterable[str] | None = None,
        expires_in_days: int | None = None,
        request_id: str = "",
    ) -> tuple[PersonalAccessToken, str]:
        if not name or len(name) > 100:
            raise ValidationError("PAT name must be 1..100 characters")
        normalized = normalize_scopes(scopes)
        days = expires_in_days or self._settings.pat_default_ttl_days
        if days < 1 or days > self._settings.pat_max_ttl_days:
            raise ValidationError(
                f"expires_in_days must be between 1 and {self._settings.pat_max_ttl_days}"
            )
        caller = None
        if principal.is_pat:
            # A token may never mint a wider or longer-lived token than itself.
            if not set(normalized) <= set(principal.scopes):
                raise ForbiddenError(
                    "a personal access token cannot mint wider scopes",
                    code="pat_scope_denied",
                )
            if principal.pat_id is not None:
                caller = await self._store.get(principal.pat_id)
        existing = await self._store.list_by_owner(principal.uid)
        active = [record for record in existing if not record.revoked]
        if len(active) >= self._settings.pat_max_per_user:
            raise Conflict(
                f"at most {self._settings.pat_max_per_user} active PATs are allowed"
            )
        now = self._now()
        expires_at = now + timedelta(days=days)
        if caller is not None and caller.expires_at is not None:
            expires_at = min(expires_at, caller.expires_at)
        plaintext, token_hash = generate_token(principal.uid)
        record = PersonalAccessToken(
            id=uuid.uuid4().hex,
            owner_uid=principal.uid,
            name=name,
            token_hash=token_hash,
            scopes=normalized,
            tenant_id=principal.tenant_id,
            role=principal.role,
            expires_at=expires_at,
            created_at=now,
        )
        await self._store.create(record)
        await self._audit_event(
            tenant_id=principal.tenant_id,
            actor=principal.uid,
            action="pat.created",
            resource_id=record.id,
            payload={
                "name": name,
                "scopes": list(normalized),
                "expires_at": record.expires_at.isoformat()
                if record.expires_at is not None
                else None,
            },
            request_id=request_id,
        )
        return record, plaintext

    async def list(self, *, principal: Principal) -> list[PersonalAccessToken]:
        return await self._store.list_by_owner(principal.uid)

    async def revoke(
        self, *, principal: Principal, pat_id: str, request_id: str = ""
    ) -> PersonalAccessToken:
        now = self._now()
        record = await self._store.revoke(pat_id, owner_uid=principal.uid, now=now)
        if record is None:
            raise NotFound("personal access token not found")
        await self._audit_event(
            tenant_id=record.tenant_id or principal.tenant_id,
            actor=principal.uid,
            action="pat.revoked",
            resource_id=record.id,
            payload={"reason": "user_revoke"},
            request_id=request_id,
        )
        return record

    async def revoke_all(self, owner_uid: str, *, reason: str) -> int:
        now = self._now()
        count = await self._store.revoke_prefix(owner_uid, reason=reason, now=now)
        if count:
            await self._audit_event(
                tenant_id=None,
                actor="system:identity",
                action="pat.revoked_prefix",
                resource_id=owner_uid,
                payload={"reason": reason, "revoked": count},
                request_id="",
            )
        return count

    async def _audit_event(
        self,
        *,
        tenant_id: str | None,
        actor: str,
        action: str,
        resource_id: str,
        payload: dict[str, Any],
        request_id: str,
    ) -> None:
        if self._audit is None:
            return
        await self._audit.append(
            tenant_id=tenant_id,
            actor=actor,
            action=action,
            resource_type="personal_access_token",
            resource_id=resource_id,
            payload=payload,
            request_id=request_id,
        )


class PatAuthenticator:
    """Resolve a bearer token into a principal and audit the use."""

    def __init__(self, store, *, audit=None, org_directory=None, clock=None) -> None:
        self._store = store
        self._audit = audit
        self._directory = org_directory
        self._clock = clock

    async def authenticate(
        self, token: str, *, method: str, path: str, request_id: str
    ) -> Principal:
        now = self._clock() if self._clock is not None else datetime.now().astimezone()
        record = await self._store.get_by_hash(hash_token(token))
        if record is None:
            raise AuthError("invalid personal access token", code="TOKEN_INVALID")
        if record.revoked:
            raise AuthError("personal access token was revoked", code="TOKEN_INVALID")
        if record.expires_at is not None and record.expires_at <= now:
            await self._store.save(record.revoked_now(now))
            await self._audit_use(
                record, action="pat.expired", method=method, path=path,
                request_id=request_id, extra={"reason": "expired"},
            )
            raise AuthError("personal access token expired", code="TOKEN_INVALID")
        if await self._account_inactive(record, now, request_id=request_id):
            raise AuthError("account is no longer active", code="TOKEN_INVALID")
        await self._store.save(record.used(now))
        await self._audit_use(
            record,
            action="pat.used",
            method=method,
            path=path,
            request_id=request_id,
        )
        return Principal(
            uid=record.owner_uid,
            tenant_id=record.tenant_id,
            role=record.role,
            scopes=record.scopes,
            audience=(),
            auth_kind="pat",
            pat_id=record.id,
        )

    async def _account_inactive(
        self, record: PersonalAccessToken, now: datetime, *, request_id: str
    ) -> bool:
        if self._directory is None:
            return False
        membership = await self._directory.by_uid(record.owner_uid)
        if membership is None or membership.status not in INACTIVE_MEMBERSHIP:
            return False
        revoked = await self._store.revoke_prefix(
            record.owner_uid, reason="account_inactive", now=now
        )
        await self._audit_use(
            record,
            action="pat.revoked_prefix",
            method="",
            path="",
            request_id=request_id,
            extra={"reason": "account_inactive", "revoked": revoked},
        )
        return True

    async def _audit_use(
        self,
        record: PersonalAccessToken,
        *,
        action: str,
        method: str,
        path: str,
        request_id: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        if self._audit is None:
            return
        payload: dict[str, Any] = {
            "pat_id": record.id,
            "method": method,
            "path": path,
            "scopes": list(record.scopes),
        }
        if extra:
            payload.update(extra)
        try:
            await self._audit.append(
                tenant_id=record.tenant_id,
                actor=record.owner_uid,
                action=action,
                resource_type="personal_access_token",
                resource_id=record.id,
                payload=payload,
                request_id=request_id,
            )
        except Exception as exc:  # noqa: BLE001 - audit failure blocks the token
            logger.error("pat_audit_failed", pat_id=record.id, error=str(exc))
            raise UpstreamError("audit chain is unavailable") from exc