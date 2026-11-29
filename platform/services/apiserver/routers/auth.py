"""Development HMAC login and OIDC authorization-code endpoints (US-001)."""

from __future__ import annotations

import secrets
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import RedirectResponse, Response

from services.apiserver.auth.deps import get_current_user
from services.apiserver.auth.jwt import Principal
from services.apiserver.auth.oidc import (
    build_authorize_url,
    exchange_code,
    map_role,
    oidc_configured,
    pkce_pair,
    safe_redirect,
    validate_id_token,
)
from services.apiserver.auth.session import (
    audit_login_failed,
    clear_session_cookie,
    consume_cached_entry,
    issue_login_response,
    issue_session,
    revoke_refresh_token,
    rotate_refresh_token,
    session_user,
    set_session_cookie,
)
from services.apiserver.envelopes import json_response, ok
from services.apiserver.routers.oauth2_auth import register_oauth2_routes
from services.apiserver.schemas.auth import (
    DevTokenRequest,
    LogoutRequest,
    LogoutResponse,
    MeResponse,
    RefreshRequest,
)
from services.apiserver.settings import APISettings
from tidal.errors import AuthError, NotFound, TidalError

STATE_PREFIX = "oidc:state:"


async def _dev_token_response(
    request: Request, payload: DevTokenRequest
) -> Response:
    try:
        token, expires_in, _tenant = await issue_session(
            request,
            uid=payload.uid,
            role=payload.role,
            tenant_id=payload.tenant_id,
            method="dev",
        )
    except TidalError as exc:
        await audit_login_failed(request, exc)
        raise
    body = ok({"token": token, "token_type": "bearer", "expires_in": expires_in})
    return json_response(body, headers={"Cache-Control": "no-store"})


def _register_dev_routes(router: APIRouter) -> None:
    @router.post("/dev-token")
    async def dev_token(payload: DevTokenRequest, request: Request) -> Response:
        return await _dev_token_response(request, payload)

    @router.post("/dev-login")
    async def dev_login(payload: DevTokenRequest, request: Request) -> Response:
        try:
            data = await issue_login_response(
                request,
                uid=payload.uid,
                role=payload.role,
                tenant_id=payload.tenant_id,
                method="dev",
            )
        except TidalError as exc:
            await audit_login_failed(request, exc)
            raise
        return json_response(
            ok(data), headers={"Cache-Control": "no-store"}
        )


def _register_session_routes(router: APIRouter) -> None:
    @router.post(
        "/refresh",
        summary="Rotate a refresh token and issue a new access token",
    )
    async def refresh(payload: RefreshRequest, request: Request) -> Response:
        data = await rotate_refresh_token(request, payload.refresh_token)
        return json_response(
            ok(data), headers={"Cache-Control": "no-store"}
        )

    @router.post(
        "/logout",
        summary="Clear the session cookie and revoke the refresh token",
    )
    async def logout(
        request: Request, payload: LogoutRequest | None = None
    ) -> Response:
        await revoke_refresh_token(
            request, payload.refresh_token if payload else None
        )
        response = json_response(
            ok(LogoutResponse().model_dump()),
            headers={"Cache-Control": "no-store"},
        )
        clear_session_cookie(response, request.app.state.settings)
        return response


def _register_login_route(router: APIRouter, settings: APISettings) -> None:
    @router.get("/login")
    async def login(
        request: Request,
        redirect_to: Annotated[str | None, Query()] = None,
        return_to: Annotated[str | None, Query(alias="returnTo")] = None,
    ) -> RedirectResponse:
        if not oidc_configured(settings):
            raise NotFound("OIDC is not configured")
        target = safe_redirect(
            redirect_to or return_to or settings.oidc_login_redirect_default,
            settings,
        )
        state, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        verifier, challenge = pkce_pair()
        await request.app.state.repos.cache.set_json(
            f"{STATE_PREFIX}{state}",
            {"nonce": nonce, "verifier": verifier, "redirect_to": target},
            ttl_s=settings.oidc_state_ttl_s,
        )
        url = build_authorize_url(
            settings, state=state, nonce=nonce, challenge=challenge
        )
        return RedirectResponse(url, status_code=302)


async def _consume_state(request: Request, state: str) -> dict[str, Any]:
    repos = request.app.state.repos
    key = f"{STATE_PREFIX}{state}"
    entry = await consume_cached_entry(repos.cache, key)
    if (
        entry is None
        or "verifier" not in entry
        or "nonce" not in entry
        or "redirect_to" not in entry
    ):
        raise AuthError("state is invalid or expired", code="TOKEN_INVALID")
    return entry


async def _exchange_identity(
    request: Request, code: str, entry: dict[str, Any]
) -> tuple[str, int, str]:
    settings: APISettings = request.app.state.settings
    repos = request.app.state.repos
    tokens = await exchange_code(
        settings, repos.http, code=code, verifier=str(entry["verifier"])
    )
    claims = await validate_id_token(
        str(tokens["id_token"]),
        settings,
        repos.http,
        repos.cache,
        nonce=str(entry["nonce"]),
        now=repos.clock(),
    )
    uid = str(claims.get("sub") or "")
    if not uid:
        raise AuthError("id_token has no subject", code="TOKEN_INVALID")
    token, expires_in, _tenant = await issue_session(
        request,
        uid=uid,
        role=map_role(settings, claims),
        tenant_id=None,
        method="oidc",
    )
    return token, expires_in, str(entry["redirect_to"])


def _register_callback_route(router: APIRouter, settings: APISettings) -> None:
    @router.get("/callback")
    async def callback(
        request: Request,
        code: Annotated[str | None, Query()] = None,
        state: Annotated[str | None, Query()] = None,
    ) -> RedirectResponse:
        if not oidc_configured(settings):
            raise NotFound("OIDC is not configured")
        if not code or not state:
            raise AuthError("missing code or state", code="TOKEN_INVALID")
        entry = await _consume_state(request, state)
        try:
            token, expires_in, redirect_to = await _exchange_identity(
                request, code, entry
            )
        except TidalError as exc:
            await audit_login_failed(request, exc)
            raise
        response = RedirectResponse(
            safe_redirect(redirect_to, settings), status_code=302
        )
        set_session_cookie(response, settings, token, expires_in)
        return response


def _register_me_route(router: APIRouter) -> None:
    @router.get("/me")
    async def me(
        principal: Annotated[Principal, Depends(get_current_user)],
    ) -> MeResponse:
        data = session_user(
            uid=principal.uid,
            tenant_id=principal.tenant_id,
            role=principal.role,
            scopes=list(principal.scopes),
        )
        return MeResponse.model_validate(data)


def build_auth_router(settings: APISettings) -> APIRouter:
    router = APIRouter(prefix="/auth", tags=["auth"])
    if settings.dev_auth:
        _register_dev_routes(router)
    _register_session_routes(router)
    _register_login_route(router, settings)
    _register_callback_route(router, settings)
    register_oauth2_routes(router, settings)
    _register_me_route(router)
    return router