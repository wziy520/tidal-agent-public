"""OIDC authorization-code + PKCE helpers (production login)."""

from __future__ import annotations

import hashlib
import json
import secrets
from base64 import urlsafe_b64encode
from datetime import datetime
from typing import Any
from urllib.parse import unquote, urlencode, urlsplit

import httpx
import jwt
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from services.apiserver.repository.protocols import CachePort
from services.apiserver.settings import APISettings
from tidal.errors import AuthError, ForbiddenError, UpstreamError

JWKS_CACHE_KEY = "oidc:jwks"
CLOCK_LEEWAY_S = 30


def oidc_configured(settings: APISettings) -> bool:
    return bool(
        settings.oidc_authorization_endpoint
        and settings.oidc_token_endpoint
        and settings.oidc_jwks_uri
        and settings.oidc_client_id
    )


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


def build_authorize_url(
    settings: APISettings,
    *,
    state: str,
    nonce: str,
    challenge: str,
) -> str:
    query = urlencode(
        {
            "response_type": "code",
            "client_id": settings.oidc_client_id,
            "redirect_uri": settings.oidc_redirect_uri,
            "scope": "openid profile email",
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    separator = "&" if urlsplit(settings.oidc_authorization_endpoint).query else "?"
    return f"{settings.oidc_authorization_endpoint}{separator}{query}"


def _has_unsafe_chars(value: str) -> bool:
    return "\\" in value or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)


def safe_redirect(target: str, settings: APISettings) -> str:
    """Allow same-origin paths and explicitly whitelisted origins only.

    Browsers normalise backslashes to slashes in redirect targets, so a value
    such as ``/\\evil.example.com`` would otherwise become ``//evil.example.com``
    (open redirect).  Control characters and encoded separators are rejected
    as well.
    """

    if not isinstance(target, str) or not target or _has_unsafe_chars(target):
        raise ForbiddenError("redirect_to is not allowed")
    if target.startswith("/"):
        decoded = unquote(target)
        if decoded.startswith("//") or _has_unsafe_chars(decoded):
            raise ForbiddenError("redirect_to is not allowed")
        return target
    parsed = urlsplit(target)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ForbiddenError("redirect_to is not allowed")
    origin = f"{parsed.scheme}://{parsed.netloc}"
    callback_origin = urlsplit(settings.oidc_redirect_uri)
    allowed = set(settings.cors_origins)
    allowed.add(f"{callback_origin.scheme}://{callback_origin.netloc}")
    if origin in allowed:
        return target
    raise ForbiddenError("redirect_to is not allowed")


async def _client(
    settings: APISettings, http: httpx.AsyncClient | None
) -> tuple[httpx.AsyncClient, bool]:
    if http is not None:
        return http, False
    return httpx.AsyncClient(timeout=settings.oidc_http_timeout_s), True


async def exchange_code(
    settings: APISettings,
    http: httpx.AsyncClient | None,
    *,
    code: str,
    verifier: str,
) -> dict[str, Any]:
    client, owned = await _client(settings, http)
    try:
        response = await client.post(
            settings.oidc_token_endpoint,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": settings.oidc_client_id,
                "client_secret": settings.oidc_client_secret,
                "redirect_uri": settings.oidc_redirect_uri,
                "code_verifier": verifier,
            },
            headers={"accept": "application/json"},
        )
    except httpx.HTTPError as exc:
        raise UpstreamError(f"token endpoint unreachable: {exc}") from exc
    finally:
        if owned:
            await client.aclose()
    if response.status_code != 200:
        raise UpstreamError("token endpoint rejected the code exchange")
    try:
        payload = response.json()
    except ValueError as exc:
        raise UpstreamError("token endpoint returned invalid JSON") from exc
    if not isinstance(payload, dict) or not payload.get("id_token"):
        raise UpstreamError("token endpoint response is missing id_token")
    return payload


async def _fetch_jwks(
    settings: APISettings, http: httpx.AsyncClient | None
) -> dict[str, Any]:
    client, owned = await _client(settings, http)
    try:
        response = await client.get(settings.oidc_jwks_uri)
    except httpx.HTTPError as exc:
        raise UpstreamError(f"JWKS endpoint unreachable: {exc}") from exc
    finally:
        if owned:
            await client.aclose()
    if response.status_code != 200:
        raise UpstreamError("JWKS endpoint returned an error")
    try:
        payload = response.json()
    except ValueError as exc:
        raise UpstreamError("JWKS endpoint returned invalid JSON") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("keys"), list):
        raise UpstreamError("JWKS payload is malformed")
    return payload


async def get_jwks(
    settings: APISettings,
    http: httpx.AsyncClient | None,
    cache: CachePort,
    *,
    force: bool = False,
) -> dict[str, Any]:
    if not force:
        cached = await cache.get_json(JWKS_CACHE_KEY)
        if cached and isinstance(cached.get("keys"), list):
            return cached
    jwks = await _fetch_jwks(settings, http)
    await cache.set_json(JWKS_CACHE_KEY, jwks, ttl_s=settings.oidc_jwks_ttl_s)
    return jwks


def _key_for(jwks: dict[str, Any], kid: str | None) -> tuple[Any, str]:
    for jwk in jwks.get("keys", []):
        if kid is not None and jwk.get("kid") != kid:
            continue
        kty = jwk.get("kty")
        raw = json.dumps(jwk)
        if kty == "RSA":
            return RSAAlgorithm.from_jwk(raw), "RS256"
        if kty == "EC":
            return ECAlgorithm.from_jwk(raw), "ES256"
    raise UpstreamError("no matching JWKS key for the id_token")


def _decode_id_token(
    id_token: str, settings: APISettings, jwks: dict[str, Any], now: datetime
) -> dict[str, Any]:
    try:
        header = jwt.get_unverified_header(id_token)
    except jwt.PyJWTError as exc:
        raise AuthError("malformed id_token", code="TOKEN_INVALID") from exc
    key, algorithm = _key_for(jwks, header.get("kid"))
    try:
        claims = jwt.decode(
            id_token,
            key=key,
            algorithms=[algorithm],
            audience=settings.oidc_client_id,
            issuer=settings.oidc_issuer,
            leeway=CLOCK_LEEWAY_S,
            options={"verify_exp": False, "verify_iat": False},
        )
    except jwt.PyJWTError as exc:
        raise AuthError("id_token validation failed", code="TOKEN_INVALID") from exc
    expires_at = claims.get("exp")
    if not isinstance(expires_at, (int, float)):
        raise AuthError("id_token missing exp", code="TOKEN_INVALID")
    if float(expires_at) < now.timestamp() - CLOCK_LEEWAY_S:
        raise AuthError("id_token expired", code="TOKEN_INVALID")
    return claims


async def validate_id_token(
    id_token: str,
    settings: APISettings,
    http: httpx.AsyncClient | None,
    cache: CachePort,
    *,
    nonce: str,
    now: datetime,
) -> dict[str, Any]:
    jwks = await get_jwks(settings, http, cache)
    try:
        claims = _decode_id_token(id_token, settings, jwks, now)
    except UpstreamError:
        jwks = await get_jwks(settings, http, cache, force=True)
        claims = _decode_id_token(id_token, settings, jwks, now)
    if claims.get("nonce") != nonce:
        raise AuthError("id_token nonce mismatch", code="TOKEN_INVALID")
    return claims


def map_role(settings: APISettings, claims: dict[str, Any]) -> str:
    raw = claims.get(settings.oidc_role_claim)
    groups = raw if isinstance(raw, list) else [raw] if raw else []
    for group in groups:
        role = settings.oidc_role_map.get(str(group))
        if role is not None:
            return role
    return "employee"