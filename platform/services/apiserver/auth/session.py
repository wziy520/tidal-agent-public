"""Shared login session issuance, cookie and audit helpers."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from typing import Any

import structlog
from fastapi import Request, Response

from services.apiserver.auth.jwt import ROLE_SCOPES, issue_token
from services.apiserver.deps import get_tenant_service
from services.apiserver.settings import APISettings
from tidal.errors import AuthError, TidalError

logger = structlog.get_logger("tidal.apiserver.auth")

REFRESH_PREFIX = "auth:refresh:"
REFRESH_TOKEN_BYTES = 48
# Fallback serialisation for caches that do not expose an atomic consume.
_CONSUME_LOCKS: dict[str, asyncio.Lock] = {}


async def consume_cached_entry(cache: Any, key: str) -> dict[str, Any] | None:
    """Single-use read for refresh tokens and OAuth state.

    A plain ``get_json`` + ``delete`` lets two concurrent callbacks both read
    the value before either deletes it (token/state replay).  Prefer the
    cache's atomic operation and serialise in-process otherwise.
    """

    atomic = getattr(cache, "consume_json", None)
    if callable(atomic):
        return await atomic(key)
    lock = _CONSUME_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _CONSUME_LOCKS[key] = lock
    async with lock:
        entry = await cache.get_json(key)
        if entry is not None:
            await cache.delete(key)
        return entry


def refresh_key(token: str) -> str:
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return f"{REFRESH_PREFIX}{digest}"


def _session_user(
    *, uid: str, tenant_id: str, role: str, scopes: list[str] | None = None
) -> dict[str, Any]:
    return {
        "uid": uid,
        "tenant_id": tenant_id,
        "role": role,
        "display_name": uid,
        "scopes": list(scopes if scopes is not None else ROLE_SCOPES.get(role, ())),
    }


async def _store_refresh(
    request: Request,
    *,
    uid: str,
    tenant_id: str,
    role: str,
) -> str:
    settings: APISettings = request.app.state.settings
    token = secrets.token_urlsafe(REFRESH_TOKEN_BYTES)
    await request.app.state.repos.cache.set_json(
        refresh_key(token),
        {"uid": uid, "tenant_id": tenant_id, "role": role},
        ttl_s=settings.refresh_ttl_s,
    )
    return token


async def issue_login_response(
    request: Request, *, uid: str, role: str, tenant_id: str | None, method: str
) -> dict[str, Any]:
    """Issue an access token plus a rotating refresh token (console contract)."""

    token, expires_in, tenant = await issue_session(
        request, uid=uid, role=role, tenant_id=tenant_id, method=method
    )
    refresh_token = await _store_refresh(
        request, uid=uid, tenant_id=tenant.id, role=role
    )
    return {
        "access_token": token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "expires_in": expires_in,
        "user": _session_user(uid=uid, tenant_id=tenant.id, role=role),
    }


async def rotate_refresh_token(request: Request, refresh_token: str) -> dict[str, Any]:
    """Validate and rotate a refresh token, returning a fresh login response."""

    settings: APISettings = request.app.state.settings
    repos = request.app.state.repos
    key = refresh_key(refresh_token)
    entry = await consume_cached_entry(repos.cache, key)
    if entry is None:
        raise AuthError("refresh token is invalid or expired", code="TOKEN_INVALID")
    uid = str(entry.get("uid") or "")
    tenant_id = str(entry.get("tenant_id") or "")
    role = str(entry.get("role") or "")
    if not uid or not tenant_id or role not in ROLE_SCOPES:
        raise AuthError("refresh token is invalid or expired", code="TOKEN_INVALID")
    token, expires_in = issue_token(
        settings, uid=uid, tenant_id=tenant_id, role=role, now=repos.clock()
    )
    new_refresh = await _store_refresh(
        request, uid=uid, tenant_id=tenant_id, role=role
    )
    await safe_audit(
        request,
        tenant_id=tenant_id,
        actor=uid,
        action="auth.refresh",
        resource_type="auth",
        resource_id=uid,
        payload={"uid": uid, "method": "refresh", "ip": ip(request)},
        request_id=request.state.request_id,
        ip=ip(request),
    )
    return {
        "access_token": token,
        "refresh_token": new_refresh,
        "token_type": "bearer",
        "expires_in": expires_in,
        "user": _session_user(uid=uid, tenant_id=tenant_id, role=role),
    }


async def revoke_refresh_token(request: Request, refresh_token: str | None) -> None:
    if not refresh_token:
        return
    try:
        await request.app.state.repos.cache.delete(refresh_key(refresh_token))
    except TidalError:
        logger.warning("refresh_revoke_failed")


def session_user(
    *, uid: str, tenant_id: str, role: str, scopes: list[str] | None = None
) -> dict[str, Any]:
    return _session_user(
        uid=uid, tenant_id=tenant_id, role=role, scopes=scopes
    )


async def safe_audit(request: Request, **kwargs: Any) -> None:
    try:
        await request.app.state.audit_service.append(**kwargs)
    except Exception as exc:  # noqa: BLE001 - login must not fail on audit
        logger.error("audit_write_failed", error=str(exc))


def ip(request: Request) -> str | None:
    return request.client.host if request.client else None


async def issue_session(
    request: Request,
    *,
    uid: str,
    role: str,
    tenant_id: str | None,
    method: str,
) -> tuple[str, int, Any]:
    settings: APISettings = request.app.state.settings
    repos = request.app.state.repos
    tenant = await get_tenant_service(request).ensure_for_principal(
        uid=uid,
        role=role,
        tenant_hint=tenant_id,
        request_id=request.state.request_id,
        ip=ip(request),
    )
    token, expires_in = issue_token(
        settings, uid=uid, tenant_id=tenant.id, role=role, now=repos.clock()
    )
    await safe_audit(
        request,
        tenant_id=tenant.id,
        actor=uid,
        action="auth.login",
        resource_type="auth",
        resource_id=uid,
        payload={"uid": uid, "method": method, "ip": ip(request)},
        request_id=request.state.request_id,
        ip=ip(request),
    )
    return token, expires_in, tenant


async def audit_login_failed(request: Request, exc: TidalError) -> None:
    await safe_audit(
        request,
        tenant_id=None,
        actor="unknown",
        action="auth.login_failed",
        resource_type="auth",
        resource_id=None,
        payload={"reason": exc.code},
        request_id=request.state.request_id,
        ip=ip(request),
    )


def set_session_cookie(
    response: Response, settings: APISettings, token: str, ttl: int
) -> None:
    response.set_cookie(
        key=settings.session_cookie_name,
        value=token,
        max_age=ttl,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: Response, settings: APISettings) -> None:
    response.delete_cookie(
        key=settings.session_cookie_name,
        path="/",
        secure=settings.cookie_secure,
        httponly=True,
        samesite="lax",
    )