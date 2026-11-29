"""OIDC JWKS (RS256) verification interface (spec 04 §3.2).

Development keeps HS256 with ``TIDAL_DEV_AUTH_SECRET``.  When
``TIDAL_OIDC_JWKS_URI`` is configured the dependency layer routes RS256
bearer tokens here, where the signing key is resolved from a cached JWKS
document.  The provider protocol keeps the network client injectable.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

import httpx
import jwt

from services.apiserver.auth.jwt import (
    CLOCK_LEEWAY_S,
    Principal,
    principal_from_claims,
    validate_claim_times,
)
from tidal.errors import AuthError

JWKS_CACHE_PREFIX = "oidc:jwks:"
DEFAULT_JWKS_TTL_S = 3600
DEFAULT_HTTP_TIMEOUT_S = 5.0
REQUIRED_CLAIMS = ("exp", "iat", "iss", "aud", "sub")


@runtime_checkable
class JwksProvider(Protocol):
    async def signing_key(self, token: str) -> Any: ...


class StaticJwksProvider:
    """Provider over an in-memory JWKS document (tests, offline deployments)."""

    def __init__(self, keys: list[dict[str, Any]] | dict[str, Any]) -> None:
        document = keys if isinstance(keys, list) else keys.get("keys", [])
        self._keys = [dict(key) for key in document]

    async def signing_key(self, token: str) -> Any:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise AuthError("malformed token header", code="TOKEN_INVALID") from exc
        kid = header.get("kid")
        candidates = [key for key in self._keys if kid is None or key.get("kid") == kid]
        if not candidates:
            raise AuthError("no matching JWKS key", code="TOKEN_INVALID")
        return jwt.PyJWK(candidates[0]).key


class HttpJwksProvider:
    """Fetches and caches the IdP JWKS document (TTL-based key rotation)."""

    def __init__(
        self,
        url: str,
        *,
        http: httpx.AsyncClient | None = None,
        cache: Any | None = None,
        clock=None,
        ttl_s: int = DEFAULT_JWKS_TTL_S,
        timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
    ) -> None:
        if not url:
            raise AuthError("OIDC JWKS URI is not configured", code="TOKEN_INVALID")
        self._url = url
        self._http = http
        self._cache = cache
        self._clock = clock
        self._ttl_s = ttl_s
        self._timeout_s = timeout_s
        self._lock = asyncio.Lock()
        self._document: dict[str, Any] | None = None
        self._fetched_at: datetime | None = None

    def _now(self) -> datetime:
        return self._clock() if self._clock is not None else datetime.now(UTC)

    def _expired(self) -> bool:
        if self._fetched_at is None:
            return True
        age = (self._now() - self._fetched_at).total_seconds()
        return age >= self._ttl_s

    async def signing_key(self, token: str) -> Any:
        async with self._lock:
            document = await self._load()
            try:
                return await StaticJwksProvider(document).signing_key(token)
            except AuthError:
                # Unknown kid inside the cache TTL means the IdP rotated keys;
                # fetch once more before rejecting the token.
                document = await self._refresh()
                return await StaticJwksProvider(document).signing_key(token)

    async def _load(self) -> dict[str, Any]:
        if self._cache is not None:
            cached = await self._cache.get_json(self._cache_key())
            if isinstance(cached, dict) and cached.get("keys"):
                return cached
        if self._document is not None and not self._expired():
            return self._document
        return await self._refresh()

    async def _refresh(self) -> dict[str, Any]:
        document = await self._fetch()
        self._document = document
        self._fetched_at = self._now()
        await self._store(document)
        return document

    def _cache_key(self) -> str:
        return f"{JWKS_CACHE_PREFIX}{self._url}"

    async def _store(self, document: dict[str, Any]) -> None:
        if self._cache is not None:
            await self._cache.set_json(self._cache_key(), document, ttl_s=self._ttl_s)

    async def _fetch(self) -> dict[str, Any]:
        try:
            if self._http is not None:
                response = await self._http.get(self._url)
            else:
                async with httpx.AsyncClient(timeout=self._timeout_s) as client:
                    response = await client.get(self._url)
            response.raise_for_status()
            document = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise AuthError("OIDC JWKS fetch failed", code="TOKEN_INVALID") from exc
        if not isinstance(document, dict) or not document.get("keys"):
            raise AuthError("OIDC JWKS document is invalid", code="TOKEN_INVALID")
        return document


async def decode_rs256_token(
    token: str,
    provider: JwksProvider,
    *,
    issuer: str,
    audience: str,
    now: datetime,
    leeway_s: int = CLOCK_LEEWAY_S,
) -> Principal:
    """Verify an RS256 token against a JWKS key provider."""

    key = await provider.signing_key(token)
    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=audience,
            issuer=issuer,
            leeway=leeway_s,
            options={"verify_exp": False, "verify_iat": False, "require": list(REQUIRED_CLAIMS)},
        )
    except jwt.PyJWTError as exc:
        raise AuthError("invalid or expired token", code="TOKEN_INVALID") from exc
    validate_claim_times(claims, now)
    return principal_from_claims(claims, audience)