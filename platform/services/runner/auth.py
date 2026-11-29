"""Internal task-token validation (spec 02 section 2.4).

Tokens are short-lived HS256 JWTs in development (issuer HMAC) and are
validated against the same claims contract used by the rest of the platform:
``sub``, ``tidal:tenant``, ``tidal:role``, ``aud``, ``exp``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt

from tidal.errors import AuthError, ForbiddenError

ALGORITHM = "HS256"

#: Roles that may call platform-internal job-control endpoints.  Task-facing
#: tokens are deliberately excluded: they are scoped to ``sub == task_id``.
SERVICE_ROLES = frozenset({"service", "platform-service", "platform-admin"})


@dataclass(frozen=True)
class TokenClaims:
    sub: str
    tenant: str
    role: str
    audience: str
    expires_at: datetime
    raw: Mapping[str, Any]


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def is_service_claims(claims: TokenClaims) -> bool:
    """True when the token identifies a platform service, not an end user/task."""

    return claims.role in SERVICE_ROLES or _truthy(claims.raw.get("tidal:service"))


def require_service_claims(claims: TokenClaims) -> None:
    if not is_service_claims(claims):
        raise ForbiddenError("platform service token required")


class TokenValidator:
    def __init__(
        self,
        secret: str,
        *,
        audience: str = "tidal-platform",
        issuer: str | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not secret:
            raise AuthError("task token secret is not configured")
        self._secret = secret
        self._audience = audience
        self._issuer = issuer
        self._clock = clock or (lambda: datetime.now(UTC))

    def issue(
        self,
        sub: str,
        tenant: str,
        *,
        role: str = "employee",
        ttl_s: int = 3600,
        extra: Mapping[str, Any] | None = None,
    ) -> str:
        now = self._clock()
        payload: dict[str, Any] = {
            "sub": sub,
            "tidal:tenant": tenant,
            "tidal:role": role,
            "aud": self._audience,
            "iat": now,
            "exp": now + timedelta(seconds=ttl_s),
        }
        if self._issuer:
            payload["iss"] = self._issuer
        payload.update(extra or {})
        return jwt.encode(payload, self._secret, algorithm=ALGORITHM)

    def validate(
        self,
        token: str,
        *,
        task_id: str | None = None,
        tenant_id: str | None = None,
    ) -> TokenClaims:
        if not token:
            raise AuthError("missing task token")
        options: dict[str, Any] = {
            "require": ["exp", "sub", "aud"],
            # Expiry is checked against the injected clock below; PyJWT would
            # otherwise use wall-clock time and break deterministic tests.
            "verify_exp": False,
            "verify_iat": False,
        }
        kwargs: dict[str, Any] = {}
        if self._issuer:
            kwargs["issuer"] = self._issuer
        try:
            payload = jwt.decode(
                token,
                self._secret,
                algorithms=[ALGORITHM],
                audience=self._audience,
                options=options,
                **kwargs,
            )
        except jwt.InvalidTokenError as exc:
            raise AuthError("invalid task token") from exc
        sub = str(payload.get("sub", ""))
        tenant = str(payload.get("tidal:tenant", ""))
        if not sub or not tenant:
            raise AuthError("task token is missing required claims")
        if task_id is not None and sub != task_id:
            raise ForbiddenError("task token does not match task")
        if tenant_id is not None and tenant != tenant_id:
            raise ForbiddenError("task token does not match tenant")
        try:
            expires_at = datetime.fromtimestamp(int(payload["exp"]), tz=UTC)
        except (KeyError, TypeError, ValueError) as exc:
            raise AuthError("task token is missing exp") from exc
        if expires_at <= self._clock():
            raise AuthError("task token expired")
        return TokenClaims(
            sub=sub,
            tenant=tenant,
            role=str(payload.get("tidal:role", "")),
            audience=str(payload.get("aud", "")),
            expires_at=expires_at,
            raw=payload,
        )