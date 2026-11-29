"""OAuth2 self-hosted IdP login, callback and service tokens (D-015)."""

from __future__ import annotations

import json
import secrets
from typing import Annotated, Any
from urllib.parse import parse_qs

from fastapi import APIRouter, Query, Request
from fastapi.responses import RedirectResponse

from services.apiserver.auth import oauth2 as oauth2_flow
from services.apiserver.auth.jwt import issue_token
from services.apiserver.auth.oidc import pkce_pair, safe_redirect
from services.apiserver.auth.session import (
    audit_login_failed,
    consume_cached_entry,
    ip,
    issue_session,
    safe_audit,
    set_session_cookie,
)
from services.apiserver.envelopes import json_response, ok
from services.apiserver.settings import APISettings
from tidal.errors import (
    AuthError,
    NotFound,
    QuotaExceeded,
    TidalError,
    ValidationError,
)

OAUTH2_STATE_PREFIX = "oauth2:state:"
MAX_TOKEN_REQUEST_BYTES = 64 * 1024


async def _consume_state(request: Request, state: str) -> dict[str, Any]:
    repos = request.app.state.repos
    key = f"{OAUTH2_STATE_PREFIX}{state}"
    entry = await consume_cached_entry(repos.cache, key)
    if entry is None or "verifier" not in entry or "redirect_to" not in entry:
        raise AuthError("state is invalid or expired", code="TOKEN_INVALID")
    return entry


async def _exchange_identity(
    request: Request, code: str, entry: dict[str, Any]
) -> tuple[str, int, str]:
    settings: APISettings = request.app.state.settings
    repos = request.app.state.repos
    tokens = await oauth2_flow.exchange_code(
        settings, repos.http, code=code, verifier=str(entry["verifier"])
    )
    claims = await oauth2_flow.fetch_claims(
        settings, repos.http, str(tokens["access_token"])
    )
    uid = oauth2_flow.claim_uid(claims)
    if not uid:
        raise AuthError("OAuth2 identity has no subject", code="TOKEN_INVALID")
    token, expires_in, _tenant = await issue_session(
        request,
        uid=uid,
        role=oauth2_flow.map_role(settings, claims),
        tenant_id=None,
        method="oauth2",
    )
    return token, expires_in, str(entry["redirect_to"])


def _register_login(router: APIRouter, settings: APISettings) -> None:
    @router.get("/oauth2/login")
    async def oauth2_login(
        request: Request,
        redirect_to: Annotated[str | None, Query()] = None,
        return_to: Annotated[str | None, Query(alias="returnTo")] = None,
    ) -> RedirectResponse:
        if not oauth2_flow.oauth2_configured(settings):
            raise NotFound("OAuth2 is not configured")
        target = safe_redirect(
            redirect_to or return_to or settings.oidc_login_redirect_default,
            settings,
        )
        state = secrets.token_urlsafe(32)
        verifier, challenge = pkce_pair()
        await request.app.state.repos.cache.set_json(
            f"{OAUTH2_STATE_PREFIX}{state}",
            {"verifier": verifier, "redirect_to": target},
            ttl_s=settings.oauth2_state_ttl_s,
        )
        url = oauth2_flow.build_authorize_url(
            settings, state=state, challenge=challenge
        )
        return RedirectResponse(url, status_code=302)


def _register_callback(router: APIRouter, settings: APISettings) -> None:
    @router.get("/oauth2/callback")
    async def oauth2_callback(
        request: Request,
        code: Annotated[str | None, Query()] = None,
        state: Annotated[str | None, Query()] = None,
    ) -> RedirectResponse:
        if not oauth2_flow.oauth2_configured(settings):
            raise NotFound("OAuth2 is not configured")
        if not code or not state:
            raise AuthError("missing code or state", code="TOKEN_INVALID")
        try:
            entry = await _consume_state(request, state)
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


async def _read_credentials(request: Request) -> dict[str, str]:
    body = await request.body()
    if len(body) > MAX_TOKEN_REQUEST_BYTES:
        raise ValidationError("token request body is too large")
    content_type = request.headers.get("content-type", "").lower()
    if "application/json" in content_type:
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValidationError("invalid token request body") from exc
        if not isinstance(payload, dict):
            raise ValidationError("invalid token request body")
        return {str(key): str(value) for key, value in payload.items()}
    try:
        parsed = parse_qs(body.decode("utf-8"), keep_blank_values=True)
    except UnicodeDecodeError as exc:
        raise ValidationError("invalid token request body") from exc
    return {key: values[0] for key, values in parsed.items()}


async def _audit_token_failed(
    request: Request, client_id: str, reason: str
) -> None:
    await safe_audit(
        request,
        tenant_id=None,
        actor=f"service:{client_id}" if client_id else "unknown",
        action="auth.service_token_failed",
        resource_type="auth",
        resource_id=client_id or None,
        payload={"client_id": client_id, "reason": reason},
        request_id=request.state.request_id,
        ip=ip(request),
    )


async def _consume_service_budget(request: Request, client_id: str) -> None:
    """Per-client fixed-window limit on ``client_credentials`` tokens."""

    settings: APISettings = request.app.state.settings
    repos = request.app.state.repos
    minute = int(repos.clock().timestamp() // 60)
    key = f"rl:oauth2:service-token:{client_id or ip(request)}:{minute}"
    try:
        count = await repos.cache.incr_window(key, settings.rate_limit_window_s)
    except TidalError:
        # Cache outage must not take the token endpoint down; audit instead.
        await _audit_token_failed(request, client_id, "ratelimit_degraded")
        return
    if count > settings.oauth2_service_token_rate_per_min:
        await _audit_token_failed(request, client_id, "rate_limited")
        raise QuotaExceeded(
            "service token rate limit exceeded", code="rate_limited"
        )


async def _issue_service_token(
    request: Request, payload: dict[str, str]
) -> Any:
    settings: APISettings = request.app.state.settings
    client_id = payload.get("client_id", "")
    await _consume_service_budget(request, client_id)
    if payload.get("grant_type") != "client_credentials":
        await _audit_token_failed(request, client_id, "unsupported_grant")
        raise AuthError("unsupported grant type", code="TOKEN_INVALID")
    client = oauth2_flow.authenticate_service_client(
        settings, client_id, payload.get("client_secret", "")
    )
    if client is None:
        await _audit_token_failed(request, client_id, "invalid_client")
        raise AuthError("invalid client credentials", code="TOKEN_INVALID")
    token, expires_in = issue_token(
        settings,
        uid=f"service:{client}",
        tenant_id=settings.oauth2_service_tenant,
        role=settings.oauth2_service_role,
        now=request.app.state.repos.clock(),
        service=client,
        ttl_s=settings.oauth2_service_token_ttl_s,
    )
    await safe_audit(
        request,
        tenant_id=settings.oauth2_service_tenant,
        actor=f"service:{client}",
        action="auth.service_token",
        resource_type="auth",
        resource_id=client,
        payload={"client_id": client, "role": settings.oauth2_service_role},
        request_id=request.state.request_id,
        ip=ip(request),
    )
    return json_response(
        ok(
            {
                "access_token": token,
                "token_type": "bearer",
                "expires_in": expires_in,
            }
        ),
        headers={"Cache-Control": "no-store"},
    )


def _register_service_token(router: APIRouter) -> None:
    @router.post("/oauth2/service-token")
    async def service_token(request: Request) -> Any:
        payload = await _read_credentials(request)
        return await _issue_service_token(request, payload)


def register_oauth2_routes(router: APIRouter, settings: APISettings) -> None:
    _register_login(router, settings)
    _register_callback(router, settings)
    _register_service_token(router)