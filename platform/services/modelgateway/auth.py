"""Task-JWT verification (contract section 9, gateway protocol section 12).

The tenant always comes from the signed token, never from a header or body.
``X-Tidal-Tenant`` is only a consistency assertion.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Protocol

import jwt

from tidal.errors import AuthError, ForbiddenError

CHAT_SCOPE = "model:chat"
DEFAULT_CHAT_ROLES = frozenset({"employee", "tenant-admin"})
LEEWAY_S = 30


class KeyProvider(Protocol):
    def key_for(self, token: str) -> str | bytes: ...


@dataclass(frozen=True)
class HmacKeyProvider:
    """Development-mode HS256 key provider (production uses OIDC JWKS)."""

    secret: str

    def key_for(self, token: str) -> str:  # noqa: ARG002 - uniform provider protocol
        return self.secret


@dataclass(frozen=True)
class Principal:
    uid: str
    tenant_id: str
    task_id: str | None = None
    role: str | None = None
    scopes: frozenset[str] = field(default_factory=frozenset)
    token_budget: int | None = None
    allowed_models: frozenset[str] | None = None
    key_id: str | None = None
    budget_scope: str | None = None
    rpm: int | None = None
    tpm: int | None = None
    model_budgets: dict[str, int] | None = None


def _parse_scopes(raw: object) -> frozenset[str] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return frozenset(part for part in raw.split() if part)
    if isinstance(raw, (list, tuple)):
        return frozenset(str(part) for part in raw)
    raise AuthError("tidal:scopes must be a string or list", code="invalid_token")


def _parse_budget(raw: object) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        raise AuthError("tidal:token_budget must be a positive integer", code="invalid_token")
    return raw


def _parse_positive(raw: object, claim: str) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        raise AuthError(f"{claim} must be a positive integer", code="invalid_token")
    return raw


def _parse_models(raw: object) -> frozenset[str] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        values = raw.split()
    elif isinstance(raw, (list, tuple)):
        values = [str(part) for part in raw]
    else:
        raise AuthError("tidal:models must be a string or list", code="invalid_token")
    if not values or any(not value for value in values):
        raise AuthError("tidal:models must not be empty", code="invalid_token")
    return frozenset(values)


def _parse_model_budgets(raw: object) -> dict[str, int] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise AuthError("tidal:model_budgets must be an object", code="invalid_token")
    budgets: dict[str, int] = {}
    for model, limit in raw.items():
        if not isinstance(model, str) or not model:
            raise AuthError("tidal:model_budgets keys must be model names", code="invalid_token")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise AuthError(
                "tidal:model_budgets values must be positive integers",
                code="invalid_token",
            )
        budgets[model] = limit
    return budgets


def principal_from_token(
    token: str,
    *,
    key_provider: KeyProvider,
    audience: str,
    algorithms: tuple[str, ...] = ("HS256",),
    leeway_s: int = LEEWAY_S,
) -> Principal:
    """Validate a JWT and derive the request principal. Pure and testable."""

    claims = _decode_claims(token, key_provider, audience, algorithms, leeway_s)
    return _principal_from_claims(claims)


def _decode_claims(
    token: str,
    key_provider: KeyProvider,
    audience: str,
    algorithms: tuple[str, ...],
    leeway_s: int,
) -> dict:
    if not token:
        raise AuthError("missing bearer token", code="invalid_token")
    try:
        header = jwt.get_unverified_header(token)
        algorithm = header.get("alg", "")
        if algorithm not in algorithms:
            raise AuthError("unsupported JWT algorithm", code="invalid_token")
        return jwt.decode(
            token,
            key_provider.key_for(token),
            algorithms=[algorithm],
            audience=audience,
            leeway=leeway_s,
            options={"require": ["exp", "sub"]},
        )
    except AuthError:
        raise
    except jwt.PyJWTError as exc:
        raise AuthError("invalid or expired token", code="invalid_token") from exc


def _principal_from_claims(claims: dict) -> Principal:
    uid = claims.get("sub")
    tenant_id = claims.get("tidal:tenant")
    if not isinstance(uid, str) or not uid:
        raise AuthError("token is missing sub", code="invalid_token")
    if not isinstance(tenant_id, str) or not tenant_id:
        raise AuthError("token is missing tidal:tenant", code="missing_tenant")
    role = claims.get("tidal:role")
    role = role if isinstance(role, str) and role else None
    scopes = _parse_scopes(claims.get("tidal:scopes"))
    if scopes is None:
        scopes = frozenset({CHAT_SCOPE}) if role in DEFAULT_CHAT_ROLES else frozenset()
    if CHAT_SCOPE not in scopes:
        raise ForbiddenError("token lacks model:chat scope", code="insufficient_scope")
    task_claim = claims.get("tidal:task")
    key_id = claims.get("tidal:key_id")
    if key_id is not None and (not isinstance(key_id, str) or not key_id):
        raise AuthError("tidal:key_id must be a non-empty string", code="invalid_token")
    allowed_models = _parse_models(claims.get("tidal:models"))
    if key_id and allowed_models is None:
        raise AuthError(
            "virtual key tokens must declare tidal:models", code="invalid_token"
        )
    budget_scope = claims.get("tidal:budget_scope")
    if budget_scope is not None and not isinstance(budget_scope, str):
        raise AuthError("tidal:budget_scope must be a string", code="invalid_token")
    return Principal(
        uid=uid,
        tenant_id=tenant_id,
        task_id=task_claim if isinstance(task_claim, str) and task_claim else None,
        role=role,
        scopes=scopes,
        token_budget=_parse_budget(claims.get("tidal:token_budget")),
        allowed_models=allowed_models,
        key_id=key_id,
        budget_scope=budget_scope,
        rpm=_parse_positive(claims.get("tidal:rpm"), "tidal:rpm"),
        tpm=_parse_positive(claims.get("tidal:tpm"), "tidal:tpm"),
        model_budgets=_parse_model_budgets(claims.get("tidal:model_budgets")),
    )


def principal_from_virtual_key(key) -> Principal:  # noqa: ANN001 - duck-typed VirtualKey
    """Derive a request principal from a verified virtual key.

    The virtual-key registry owns revocation/expiry; callers must pass a key
    obtained through ``VirtualKeyRegistry.resolve_active`` (which checks the
    entire parent chain).  Root keys are not tenant-bound and are rejected.
    """

    tenant_id = getattr(key, "tenant_id", None)
    owner_uid = getattr(key, "owner_uid", None)
    key_id = getattr(key, "key_id", None)
    if not isinstance(tenant_id, str) or not tenant_id:
        raise AuthError("virtual key is not bound to a tenant", code="invalid_token")
    if not isinstance(owner_uid, str) or not owner_uid:
        raise AuthError("virtual key has no owner", code="invalid_token")
    allowed_models = frozenset(getattr(key, "allowed_models", frozenset()) or ())
    return Principal(
        uid=owner_uid,
        tenant_id=tenant_id,
        task_id=getattr(key, "task_id", None),
        role=None,
        scopes=frozenset({CHAT_SCOPE}),
        token_budget=getattr(key, "budget", None),
        allowed_models=allowed_models or None,
        key_id=key_id if isinstance(key_id, str) else None,
        rpm=getattr(key, "rpm", None),
        tpm=getattr(key, "tpm", None),
    )


def require_tenant_header(principal: Principal, header_value: str | None) -> None:
    """Reject a tenant header that disagrees with the signed claim."""

    if header_value is not None and header_value != principal.tenant_id:
        raise ForbiddenError("X-Tidal-Tenant does not match token tenant", code="tenant_mismatch")


def verify_with_settings(token: str, settings) -> Principal:  # noqa: ANN001 - settings duck type
    if not settings.dev_auth_secret:
        raise AuthError("gateway has no token verification secret", code="invalid_token")
    return principal_from_token(
        token,
        key_provider=HmacKeyProvider(settings.dev_auth_secret),
        audience=settings.jwt_aud,
        algorithms=(settings.jwt_alg,),
    )


def current_epoch() -> int:
    return int(time.time())