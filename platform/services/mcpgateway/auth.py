"""Task-JWT verification for the inbound MCP gateway (spec 2.1)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

import jwt

from tidal.errors import AuthError, ForbiddenError

CALL_SCOPE = "mcp:call"
DEFAULT_CALL_ROLES = frozenset({"employee", "tenant-admin"})
LEEWAY_S = 30


class KeyProvider(Protocol):
    def key_for(self, token: str) -> str | bytes: ...


@dataclass(frozen=True)
class HmacKeyProvider:
    secret: str

    def key_for(self, token: str) -> str:  # noqa: ARG002
        return self.secret


@dataclass(frozen=True)
class Principal:
    uid: str
    tenant_id: str
    task_id: str | None = None
    role: str | None = None
    scopes: frozenset[str] = field(default_factory=frozenset)


def _parse_scopes(raw: object) -> frozenset[str] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return frozenset(part for part in raw.split() if part)
    if isinstance(raw, (list, tuple)):
        return frozenset(str(part) for part in raw)
    raise AuthError("tidal:scopes must be a string or list", code="invalid_token")


def principal_from_token(
    token: str,
    *,
    key_provider: KeyProvider,
    audience: str,
    algorithms: tuple[str, ...] = ("HS256",),
    leeway_s: int = LEEWAY_S,
) -> Principal:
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
        scopes = frozenset({CALL_SCOPE}) if role in DEFAULT_CALL_ROLES else frozenset()
    if CALL_SCOPE not in scopes:
        raise ForbiddenError("token lacks mcp:call scope", code="insufficient_scope")
    task_claim = claims.get("tidal:task")
    return Principal(
        uid=uid,
        tenant_id=tenant_id,
        task_id=task_claim if isinstance(task_claim, str) and task_claim else None,
        role=role,
        scopes=scopes,
    )


def verify_with_settings(token: str, settings) -> Principal:  # noqa: ANN001
    if not settings.dev_auth_secret:
        raise AuthError("gateway has no token verification secret", code="invalid_token")
    return principal_from_token(
        token,
        key_provider=HmacKeyProvider(settings.dev_auth_secret),
        audience=settings.jwt_aud,
        algorithms=("HS256",),
    )


def require_tenant_header(principal: Principal, header_value: str | None) -> None:
    if header_value is not None and header_value != principal.tenant_id:
        raise ForbiddenError("X-Tidal-Tenant does not match token tenant", code="tenant_mismatch")