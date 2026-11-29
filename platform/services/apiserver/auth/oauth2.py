"""OAuth2 self-hosted IdP helpers (D-015, Q-005).

The user flow is authorization-code + PKCE; identity is resolved through the
IdP ``userinfo`` endpoint with a fallback to token introspection.  Service
clients use the ``client_credentials`` grant and receive a platform JWT that
carries an explicit ``tidal:svc`` claim so internal endpoints can reject user
tokens.
"""

from __future__ import annotations

import hmac
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from services.apiserver.settings import APISettings
from tidal.errors import AuthError, UpstreamError

USERINFO_PREFERENCE = "userinfo"
NO_ENDPOINT_MESSAGE = "neither userinfo nor introspection is configured"


def oauth2_configured(settings: APISettings) -> bool:
    return bool(
        settings.oauth2_authorization_url
        and settings.oauth2_token_url
        and settings.oauth2_client_id
        and (settings.oauth2_userinfo_url or settings.oauth2_introspection_url)
    )


def service_tokens_configured(settings: APISettings) -> bool:
    return bool(settings.oauth2_service_clients)


def build_authorize_url(
    settings: APISettings, *, state: str, challenge: str
) -> str:
    query = urlencode(
        {
            "response_type": "code",
            "client_id": settings.oauth2_client_id,
            "redirect_uri": settings.oauth2_redirect_uri,
            "scope": settings.oauth2_scope,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    separator = "&" if urlsplit(settings.oauth2_authorization_url).query else "?"
    return f"{settings.oauth2_authorization_url}{separator}{query}"


async def _client(
    settings: APISettings, http: httpx.AsyncClient | None
) -> tuple[httpx.AsyncClient, bool]:
    if http is not None:
        return http, False
    return httpx.AsyncClient(timeout=settings.oauth2_http_timeout_s), True


def _json_object(response: httpx.Response, endpoint: str) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise UpstreamError(f"{endpoint} returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise UpstreamError(f"{endpoint} returned a malformed payload")
    return payload


async def exchange_code(
    settings: APISettings,
    http: httpx.AsyncClient | None,
    *,
    code: str,
    verifier: str,
) -> dict[str, Any]:
    """Exchange an authorization code (with PKCE) for an access token."""

    client, owned = await _client(settings, http)
    try:
        response = await client.post(
            settings.oauth2_token_url,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": settings.oauth2_client_id,
                "client_secret": settings.oauth2_client_secret,
                "redirect_uri": settings.oauth2_redirect_uri,
                "code_verifier": verifier,
            },
            headers={"accept": "application/json"},
        )
    except httpx.HTTPError as exc:
        raise UpstreamError(f"OAuth2 token endpoint unreachable: {exc}") from exc
    finally:
        if owned:
            await client.aclose()
    if response.status_code != 200:
        raise UpstreamError("OAuth2 token endpoint rejected the code exchange")
    payload = _json_object(response, "OAuth2 token endpoint")
    if not isinstance(payload.get("access_token"), str) or not payload["access_token"]:
        raise UpstreamError("OAuth2 token response is missing access_token")
    return payload


async def _fetch_userinfo(
    settings: APISettings,
    http: httpx.AsyncClient | None,
    access_token: str,
) -> dict[str, Any]:
    client, owned = await _client(settings, http)
    try:
        response = await client.get(
            settings.oauth2_userinfo_url,
            headers={
                "authorization": f"Bearer {access_token}",
                "accept": "application/json",
            },
        )
    except httpx.HTTPError as exc:
        raise UpstreamError(f"userinfo endpoint unreachable: {exc}") from exc
    finally:
        if owned:
            await client.aclose()
    if response.status_code != 200:
        raise UpstreamError("userinfo endpoint rejected the access token")
    return _json_object(response, "userinfo endpoint")


async def _introspect(
    settings: APISettings,
    http: httpx.AsyncClient | None,
    access_token: str,
) -> dict[str, Any]:
    client, owned = await _client(settings, http)
    try:
        response = await client.post(
            settings.oauth2_introspection_url,
            data={
                "token": access_token,
                "token_type_hint": "access_token",
                "client_id": settings.oauth2_client_id,
                "client_secret": settings.oauth2_client_secret,
            },
            headers={"accept": "application/json"},
        )
    except httpx.HTTPError as exc:
        raise UpstreamError(f"introspection endpoint unreachable: {exc}") from exc
    finally:
        if owned:
            await client.aclose()
    if response.status_code != 200:
        raise UpstreamError("introspection endpoint rejected the request")
    payload = _json_object(response, "introspection endpoint")
    if payload.get("active") is not True:
        raise AuthError("access token is not active", code="TOKEN_INVALID")
    return payload


async def fetch_claims(
    settings: APISettings,
    http: httpx.AsyncClient | None,
    access_token: str,
) -> dict[str, Any]:
    """Resolve IdP claims, preferring userinfo and falling back to introspection."""

    if settings.oauth2_userinfo_url:
        try:
            return await _fetch_userinfo(settings, http, access_token)
        except UpstreamError:
            if not settings.oauth2_introspection_url:
                raise
    if settings.oauth2_introspection_url:
        return await _introspect(settings, http, access_token)
    raise UpstreamError(NO_ENDPOINT_MESSAGE)


def claim_uid(claims: dict[str, Any]) -> str:
    for key in ("sub", "uid"):
        value = claims.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def map_role(settings: APISettings, claims: dict[str, Any]) -> str:
    raw = claims.get(settings.oauth2_role_claim)
    groups = raw if isinstance(raw, list) else [raw] if raw else []
    for group in groups:
        role = settings.oauth2_role_map.get(str(group))
        if role is not None:
            return role
    return "employee"


def authenticate_service_client(
    settings: APISettings, client_id: str, client_secret: str
) -> str | None:
    """Constant-time client_credentials check; ``None`` means rejected."""

    expected = settings.oauth2_service_clients.get(client_id)
    if not client_id or not client_secret or expected is None:
        return None
    if hmac.compare_digest(str(expected), str(client_secret)):
        return client_id
    return None