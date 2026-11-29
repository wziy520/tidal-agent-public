"""FastAPI authentication/authorization dependencies."""

from __future__ import annotations

from typing import Annotated

import jwt as pyjwt
from fastapi import Depends, Request

from services.apiserver.auth.jwks import HttpJwksProvider, decode_rs256_token
from services.apiserver.auth.jwt import Principal, decode_token, extract_token
from services.apiserver.auth.pat import (
    PatAuthenticator,
    enforce_route_scope,
    looks_like_pat,
)
from services.apiserver.repository.protocols import RepoBundle
from tidal.errors import AuthError, ForbiddenError

UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
TENANT_HEADER = "X-Tenant-Id"


def _repos(request: Request) -> RepoBundle:
    return request.app.state.repos


def _settings(request: Request):
    return request.app.state.settings


def _jwk_provider(request: Request) -> HttpJwksProvider:
    provider = getattr(request.app.state, "jwks_provider", None)
    if provider is not None:
        return provider
    settings = _settings(request)
    repos = _repos(request)
    provider = HttpJwksProvider(
        settings.oidc_jwks_uri,
        http=repos.http,
        cache=repos.cache,
        clock=repos.clock,
    )
    request.app.state.jwks_provider = provider
    return provider


async def _resolve_principal(
    request: Request, token: str, audience: str
) -> Principal:
    settings = _settings(request)
    repos = _repos(request)
    try:
        header = pyjwt.get_unverified_header(token)
    except pyjwt.PyJWTError as exc:
        raise AuthError("malformed token header", code="TOKEN_INVALID") from exc
    if header.get("alg") == "RS256":
        if not settings.oidc_jwks_uri:
            raise AuthError(
                "RS256 tokens require TIDAL_OIDC_JWKS_URI", code="TOKEN_INVALID"
            )
        return await decode_rs256_token(
            token,
            _jwk_provider(request),
            issuer=settings.oidc_issuer,
            audience=audience,
            now=repos.clock(),
        )
    return decode_token(token, settings, now=repos.clock(), audience=audience)


def _pat_authenticator(request: Request) -> PatAuthenticator:
    cached = getattr(request.app.state, "pat_authenticator", None)
    if cached is not None:
        return cached
    repos = _repos(request)
    store = getattr(request.app.state, "pat_store", None) or getattr(
        repos, "pats", None
    )
    if store is None:
        raise AuthError("personal access tokens are not configured", code="TOKEN_INVALID")
    authenticator = PatAuthenticator(
        store,
        audit=getattr(request.app.state, "audit_service", None),
        org_directory=getattr(request.app.state, "org_directory", None),
        clock=repos.clock,
    )
    request.app.state.pat_authenticator = authenticator
    return authenticator


async def _authenticate(request: Request, audience: str) -> Principal:
    settings = _settings(request)
    token, source = extract_token(request, settings)
    if looks_like_pat(token):
        principal = await _pat_authenticator(request).authenticate(
            token,
            method=request.method,
            path=request.url.path,
            request_id=getattr(request.state, "request_id", ""),
        )
    else:
        if (
            source == "cookie"
            and request.method in UNSAFE_METHODS
            and not request.headers.get("x-requested-with")
        ):
            raise AuthError("CSRF header required", code="TOKEN_INVALID")
        principal = await _resolve_principal(request, token, audience)
    enforce_route_scope(principal, request.method, request.url.path)
    if tenant_header(request) is not None and principal.role != "platform-admin":
        raise ForbiddenError(f"{TENANT_HEADER} is restricted to platform-admin")
    request.state.principal = principal
    return principal


async def get_current_user(request: Request) -> Principal:
    return await _authenticate(request, _settings(request).jwt_audience)


async def get_mcp_user(request: Request) -> Principal:
    return await _authenticate(request, _settings(request).mcp_audience)


async def require_service(request: Request) -> Principal:
    """Internal endpoints accept only client_credentials service tokens."""

    principal = await get_current_user(request)
    if not principal.is_service:
        raise ForbiddenError(
            "a service token is required", code="SERVICE_TOKEN_REQUIRED"
        )
    return principal


def require_roles(*roles: str):
    async def dependency(
        principal: Annotated[Principal, Depends(get_current_user)],
    ) -> Principal:
        if principal.role not in roles:
            raise ForbiddenError("role is not allowed for this endpoint")
        return principal

    return dependency


def tenant_header(request: Request) -> str | None:
    value = request.headers.get(TENANT_HEADER)
    return value.strip() if value else None


def require_tenant_scope(
    request: Request,
    principal: Annotated[Principal, Depends(get_current_user)],
) -> str:
    """Resolve the tenant for write paths.

    Only platform-admin may pass ``X-Tenant-Id``; everyone else gets their
    claim-derived tenant and a 403 if they try to override it.
    """

    header = tenant_header(request)
    if header is not None:
        if principal.role != "platform-admin":
            raise ForbiddenError(f"{TENANT_HEADER} is restricted to platform-admin")
        return header
    return principal.tenant_id


def resolve_read_tenant(
    request: Request,
    principal: Annotated[Principal, Depends(get_current_user)],
) -> str | None:
    """Tenant filter for read paths (``None`` means all tenants)."""

    header = tenant_header(request)
    if header is not None:
        if principal.role != "platform-admin":
            raise ForbiddenError(f"{TENANT_HEADER} is restricted to platform-admin")
        return header
    if principal.role == "auditor":
        return None
    return principal.tenant_id