"""Development HMAC JWT issue/verify and principal parsing.

Expiry is validated against the injected clock (not the host wall clock) so
tests remain deterministic.  Signature/issuer/audience checks are delegated to
PyJWT with a fixed algorithm whitelist (``alg=none`` is impossible).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import jwt
from fastapi import Request

from services.apiserver.settings import APISettings
from tidal.errors import AuthError

JWT_ALGORITHM = "HS256"
CLOCK_LEEWAY_S = 30
ROLES = frozenset({"employee", "tenant-admin", "platform-admin", "auditor"})
WS_SCOPE_READ = "tidal.tasks:read"
WS_SCOPE_WRITE = "tidal.tasks:write"
ROLE_SCOPES: dict[str, tuple[str, ...]] = {
    "employee": (WS_SCOPE_READ, WS_SCOPE_WRITE),
    "tenant-admin": (WS_SCOPE_READ, WS_SCOPE_WRITE),
    "auditor": (WS_SCOPE_READ,),
    "platform-admin": (WS_SCOPE_READ, WS_SCOPE_WRITE),
}


SCOPE_ALIASES: dict[str, str] = {
    WS_SCOPE_READ: "tasks:read",
    WS_SCOPE_WRITE: "tasks:write",
}


@dataclass(frozen=True)
class Principal:
    uid: str
    tenant_id: str
    role: str
    scopes: tuple[str, ...] = ()
    audience: tuple[str, ...] = ()
    service: str | None = None
    auth_kind: str = "jwt"
    pat_id: str | None = None

    def has_scope(self, scope: str) -> bool:
        declared = self.scopes or ROLE_SCOPES.get(self.role, ())
        if scope in declared:
            return True
        alias = SCOPE_ALIASES.get(scope)
        return alias is not None and alias in declared

    @property
    def is_service(self) -> bool:
        return self.service is not None

    @property
    def is_pat(self) -> bool:
        return self.auth_kind == "pat"


def issue_token(
    settings: APISettings,
    *,
    uid: str,
    tenant_id: str,
    role: str,
    now: datetime,
    scopes: tuple[str, ...] | None = None,
    service: str | None = None,
    ttl_s: int | None = None,
) -> tuple[str, int]:
    if role not in ROLES:
        raise AuthError("unknown role", code="TOKEN_INVALID")
    if not settings.dev_auth_secret:
        raise AuthError("token signing key is not configured", code="TOKEN_INVALID")
    issued_at = int(now.timestamp())
    expires_in = ttl_s or settings.jwt_ttl_s
    claims: dict[str, Any] = {
        "sub": uid,
        "tidal:tenant": tenant_id,
        "tidal:role": role,
        "iat": issued_at,
        "exp": issued_at + expires_in,
        "jti": uuid.uuid4().hex,
        "iss": settings.jwt_issuer,
        "aud": [settings.jwt_audience, settings.mcp_audience],
    }
    if scopes is not None:
        claims["tidal:scopes"] = list(scopes)
    if service is not None:
        claims["tidal:svc"] = service
    token = jwt.encode(claims, settings.dev_auth_secret, algorithm=JWT_ALGORITHM)
    return token, expires_in


def decode_token(
    token: str,
    settings: APISettings,
    *,
    now: datetime,
    audience: str | None = None,
) -> Principal:
    if not settings.dev_auth_secret:
        raise AuthError("token signing key is not configured", code="TOKEN_INVALID")
    expected_audience = audience or settings.jwt_audience
    try:
        claims = jwt.decode(
            token,
            settings.dev_auth_secret,
            algorithms=[JWT_ALGORITHM],
            audience=expected_audience,
            issuer=settings.jwt_issuer,
            leeway=CLOCK_LEEWAY_S,
            options={
                "verify_exp": False,
                "verify_iat": False,
                "require": ["exp", "iat", "iss", "aud", "sub"],
            },
        )
    except jwt.PyJWTError as exc:
        raise AuthError("invalid or expired token", code="TOKEN_INVALID") from exc
    _validate_claim_times(claims, now)
    return _principal_from_claims(claims, expected_audience)


def validate_claim_times(claims: dict[str, Any], now: datetime) -> None:
    """Public wrapper for RS256/OIDC providers sharing the same clock rules."""

    _validate_claim_times(claims, now)


def principal_from_claims(claims: dict[str, Any], audience: str) -> Principal:
    """Public wrapper used by the JWKS (RS256) verification path."""

    return _principal_from_claims(claims, audience)


def _validate_claim_times(claims: dict[str, Any], now: datetime) -> None:
    now_ts = now.timestamp()
    try:
        expires_at = float(claims["exp"])
        issued_at = float(claims["iat"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AuthError("invalid token claims", code="TOKEN_INVALID") from exc
    if expires_at < now_ts - CLOCK_LEEWAY_S:
        raise AuthError("token expired", code="TOKEN_INVALID")
    if issued_at > now_ts + CLOCK_LEEWAY_S:
        raise AuthError("token issued in the future", code="TOKEN_INVALID")


def _principal_from_claims(claims: dict[str, Any], audience: str) -> Principal:
    uid = str(claims.get("sub") or "")
    tenant_id = str(claims.get("tidal:tenant") or "")
    role = str(claims.get("tidal:role") or "")
    if not uid or not tenant_id or role not in ROLES:
        raise AuthError("token is missing required claims", code="TOKEN_INVALID")
    raw_scopes = claims.get("tidal:scopes")
    scopes = tuple(str(scope) for scope in raw_scopes) if isinstance(raw_scopes, list) else ()
    raw_aud = claims.get("aud")
    aud = tuple(raw_aud) if isinstance(raw_aud, list) else (str(raw_aud),)
    raw_service = claims.get("tidal:svc")
    service = str(raw_service) if raw_service else None
    return Principal(
        uid=uid,
        tenant_id=tenant_id,
        role=role,
        scopes=scopes,
        audience=aud,
        service=service,
    )


def bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization")
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        raise AuthError("malformed Authorization header", code="TOKEN_INVALID")
    return value.strip()


def cookie_token(request: Request, settings: APISettings) -> str | None:
    return request.cookies.get(settings.session_cookie_name)


def extract_token(request: Request, settings: APISettings) -> tuple[str, str]:
    """Return ``(token, source)``; Bearer wins but must agree with Cookie."""

    bearer = bearer_token(request)
    cookie = cookie_token(request, settings)
    if bearer and cookie and bearer != cookie:
        raise AuthError("conflicting credentials", code="TOKEN_INVALID")
    if bearer:
        return bearer, "bearer"
    if cookie:
        return cookie, "cookie"
    raise AuthError("missing credentials", code="AUTH_REQUIRED")
