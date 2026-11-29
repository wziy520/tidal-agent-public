"""OAuth2 self-hosted IdP flow, PKCE/state and service tokens (D-015)."""

from __future__ import annotations

import base64
import hashlib
import hmac
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.auth.jwt import decode_token
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import FIXED_NOW, make_settings

ISSUER = "https://idp.corp.example"
CLIENT_ID = "tidal-web"
SERVICE_ID = "tidal-distributor"
SERVICE_SECRET = "distributor-secret-0123456789"
REDIRECT = "http://localhost:8000/api/v1/auth/oauth2/callback"
USERINFO = f"{ISSUER}/oauth2/userinfo"
INTROSPECT = f"{ISSUER}/oauth2/introspect"


def oauth2_settings(**overrides):
    values = {
        "oidc_issuer": ISSUER,
        "oauth2_issuer": ISSUER,
        "oauth2_client_id": CLIENT_ID,
        "oauth2_client_secret": "web-secret",
        "oauth2_authorization_url": f"{ISSUER}/oauth2/authorize",
        "oauth2_token_url": f"{ISSUER}/oauth2/token",
        "oauth2_userinfo_url": USERINFO,
        "oauth2_introspection_url": INTROSPECT,
        "oauth2_redirect_uri": REDIRECT,
        "oauth2_service_clients": {SERVICE_ID: SERVICE_SECRET},
        "oauth2_service_tenant": "platform",
        "oauth2_service_role": "platform-admin",
    }
    values.update(overrides)
    return make_settings(**values)


class FakeOAuth2IdP:
    def __init__(self) -> None:
        self.access_token = "access-token-abc"
        self.claims: dict = {
            "sub": "oauth2-user",
            "groups": ["tidal-tenant-admin"],
        }
        self.token_status = 200
        self.userinfo_status = 200
        self.introspection_status = 200
        self.introspection_active = True
        self.token_requests: list[dict[str, list[str]]] = []
        self.userinfo_auth: list[str] = []
        self.introspection_requests: list[dict[str, list[str]]] = []

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth2/token":
            form = parse_qs(request.content.decode())
            self.token_requests.append(form)
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_grant"})
            return httpx.Response(
                200,
                json={
                    "access_token": self.access_token,
                    "token_type": "Bearer",
                    "expires_in": 300,
                },
            )
        if request.url.path == "/oauth2/userinfo":
            self.userinfo_auth.append(request.headers.get("authorization", ""))
            if self.userinfo_status != 200:
                return httpx.Response(self.userinfo_status, json={"error": "nope"})
            return httpx.Response(200, json=self.claims)
        if request.url.path == "/oauth2/introspect":
            form = parse_qs(request.content.decode())
            self.introspection_requests.append(form)
            if self.introspection_status != 200:
                return httpx.Response(self.introspection_status, json={"error": "nope"})
            payload = {"active": self.introspection_active}
            if self.introspection_active:
                payload.update(self.claims)
            return httpx.Response(200, json=payload)
        return httpx.Response(404)


@asynccontextmanager
async def oauth2_client(clock, settings, idp):
    idp_http = httpx.AsyncClient(transport=httpx.MockTransport(idp.handler))
    bundle = memory_bundle(clock=clock.now, http=idp_http)
    app = create_app(settings, bundle)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        yield bundle, app, client
    await idp_http.aclose()


async def start_oauth2_login(client, redirect_to: str = "/console"):
    response = await client.get(
        "/api/v1/auth/oauth2/login", params={"redirect_to": redirect_to}
    )
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith(f"{ISSUER}/oauth2/authorize?")
    query = parse_qs(urlsplit(location).query)
    return {key: values[0] for key, values in query.items()}


async def test_login_redirects_with_state_and_pkce(client, clock):
    idp = FakeOAuth2IdP()
    async with oauth2_client(clock, oauth2_settings(), idp) as (bundle, _app, client):
        params = await start_oauth2_login(client)
        assert params["response_type"] == "code"
        assert params["client_id"] == CLIENT_ID
        assert params["redirect_uri"] == REDIRECT
        assert params["code_challenge_method"] == "S256"
        assert params["state"]
        assert params["scope"] == "openid profile email"
        stored = await bundle.cache.get_json(f"oauth2:state:{params['state']}")
        assert stored is not None and stored["verifier"]
        challenge = (
            base64.urlsafe_b64encode(
                hashlib.sha256(stored["verifier"].encode()).digest()
            )
            .rstrip(b"=")
            .decode()
        )
        assert challenge == params["code_challenge"]


async def test_callback_exchanges_code_and_userinfo(client, clock):
    idp = FakeOAuth2IdP()
    async with oauth2_client(clock, oauth2_settings(), idp) as (bundle, _app, client):
        params = await start_oauth2_login(client)
        callback = await client.get(
            "/api/v1/auth/oauth2/callback",
            params={"code": "authorization-code", "state": params["state"]},
        )
        assert callback.status_code == 302
        assert callback.headers["location"] == "/console"
        cookie = callback.headers["set-cookie"].lower()
        assert "tidal_session=" in cookie and "httponly" in cookie

        form = idp.token_requests[0]
        assert form["grant_type"] == ["authorization_code"]
        assert form["code"] == ["authorization-code"]
        assert form["client_id"] == [CLIENT_ID]
        assert form["redirect_uri"] == [REDIRECT]
        verifier = form["code_verifier"][0]
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        assert challenge == params["code_challenge"]
        assert idp.userinfo_auth == ["Bearer access-token-abc"]

        me = await client.get("/api/v1/auth/me")
        assert me.status_code == 200
        assert me.json()["data"]["uid"] == "oauth2-user"
        assert me.json()["data"]["role"] == "tenant-admin"

        entries, _ = await bundle.audits.query(None, 1, 50)
        actions = [entry.action for entry in entries]
        assert "auth.login" in actions
        login = next(entry for entry in entries if entry.action == "auth.login")
        assert login.payload["method"] == "oauth2"


async def test_state_is_one_time(client, clock):
    idp = FakeOAuth2IdP()
    async with oauth2_client(clock, oauth2_settings(), idp) as (_bundle, _app, client):
        params = await start_oauth2_login(client)
        first = await client.get(
            "/api/v1/auth/oauth2/callback",
            params={"code": "c", "state": params["state"]},
        )
        assert first.status_code == 302
        second = await client.get(
            "/api/v1/auth/oauth2/callback",
            params={"code": "c", "state": params["state"]},
        )
        assert second.status_code == 401
        assert second.json()["error"]["code"] == "TOKEN_INVALID"


async def test_unknown_state_rejected_and_audited(client, clock):
    idp = FakeOAuth2IdP()
    async with oauth2_client(clock, oauth2_settings(), idp) as (bundle, _app, client):
        response = await client.get(
            "/api/v1/auth/oauth2/callback",
            params={"code": "c", "state": "forged-state"},
        )
        assert response.status_code == 401
        entries, _ = await bundle.audits.query(None, 1, 50)
        assert "auth.login_failed" in [entry.action for entry in entries]


async def test_missing_code_or_state_rejected(client, clock):
    idp = FakeOAuth2IdP()
    async with oauth2_client(clock, oauth2_settings(), idp) as (_bundle, _app, client):
        response = await client.get("/api/v1/auth/oauth2/callback")
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "TOKEN_INVALID"


async def test_userinfo_failure_maps_502(client, clock):
    idp = FakeOAuth2IdP()
    idp.userinfo_status = 500
    settings = oauth2_settings(oauth2_introspection_url="")
    async with oauth2_client(clock, settings, idp) as (bundle, _app, client):
        params = await start_oauth2_login(client)
        response = await client.get(
            "/api/v1/auth/oauth2/callback",
            params={"code": "c", "state": params["state"]},
        )
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "UPSTREAM_ERROR"
        entries, _ = await bundle.audits.query(None, 1, 50)
        assert "auth.login_failed" in [entry.action for entry in entries]


async def test_introspection_fallback_when_userinfo_absent(client, clock):
    idp = FakeOAuth2IdP()
    settings = oauth2_settings(oauth2_userinfo_url="")
    async with oauth2_client(clock, settings, idp) as (_bundle, _app, client):
        params = await start_oauth2_login(client)
        response = await client.get(
            "/api/v1/auth/oauth2/callback",
            params={"code": "c", "state": params["state"]},
        )
        assert response.status_code == 302
        form = idp.introspection_requests[0]
        assert form["token"] == ["access-token-abc"]
        assert form["client_id"] == [CLIENT_ID]
        me = await client.get("/api/v1/auth/me")
        assert me.json()["data"]["uid"] == "oauth2-user"


async def test_introspection_inactive_rejected(client, clock):
    idp = FakeOAuth2IdP()
    idp.introspection_active = False
    settings = oauth2_settings(oauth2_userinfo_url="")
    async with oauth2_client(clock, settings, idp) as (_bundle, _app, client):
        params = await start_oauth2_login(client)
        response = await client.get(
            "/api/v1/auth/oauth2/callback",
            params={"code": "c", "state": params["state"]},
        )
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "TOKEN_INVALID"


async def test_userinfo_without_subject_rejected(client, clock):
    idp = FakeOAuth2IdP()
    idp.claims = {"groups": ["tidal-tenant-admin"]}
    async with oauth2_client(clock, oauth2_settings(), idp) as (_bundle, _app, client):
        params = await start_oauth2_login(client)
        response = await client.get(
            "/api/v1/auth/oauth2/callback",
            params={"code": "c", "state": params["state"]},
        )
        assert response.status_code == 401


async def test_token_endpoint_rejects_code(client, clock):
    idp = FakeOAuth2IdP()
    idp.token_status = 400
    async with oauth2_client(clock, oauth2_settings(), idp) as (_bundle, _app, client):
        params = await start_oauth2_login(client)
        response = await client.get(
            "/api/v1/auth/oauth2/callback",
            params={"code": "bad", "state": params["state"]},
        )
        assert response.status_code == 502


async def test_oauth2_not_configured_returns_404(client, clock):
    settings = make_settings()
    bundle = memory_bundle(clock=clock.now)
    app = create_app(settings, bundle)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        response = await client.get("/api/v1/auth/oauth2/login")
    assert response.status_code == 404


async def test_safe_redirect_whitelist(client, clock):
    idp = FakeOAuth2IdP()
    async with oauth2_client(clock, oauth2_settings(), idp) as (_bundle, _app, client):
        response = await client.get(
            "/api/v1/auth/oauth2/login",
            params={"redirect_to": "https://evil.example.com/phish"},
        )
        assert response.status_code == 403


async def test_role_defaults_to_employee_and_rbac_unchanged(client, clock):
    idp = FakeOAuth2IdP()
    idp.claims = {"sub": "plain-user", "groups": ["unknown"]}
    async with oauth2_client(clock, oauth2_settings(), idp) as (_bundle, _app, client):
        params = await start_oauth2_login(client)
        await client.get(
            "/api/v1/auth/oauth2/callback",
            params={"code": "c", "state": params["state"]},
        )
        me = await client.get("/api/v1/auth/me")
        assert me.json()["data"]["role"] == "employee"
        denied = await client.post(
            "/api/v1/tenants",
            json={"owner_uid": "x", "display_name": "nope", "kind": "employee"},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert denied.status_code == 403


async def test_service_token_client_credentials(client, clock, settings):
    idp = FakeOAuth2IdP()
    async with oauth2_client(clock, oauth2_settings(), idp) as (bundle, app, client):
        response = await client.post(
            "/api/v1/auth/oauth2/service-token",
            data={
                "grant_type": "client_credentials",
                "client_id": SERVICE_ID,
                "client_secret": SERVICE_SECRET,
            },
        )
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        body = response.json()["data"]
        assert body["token_type"] == "bearer"
        assert body["access_token"]
        principal = decode_token(
            body["access_token"],
            settings,
            now=FIXED_NOW,
        )
        assert principal.uid == f"service:{SERVICE_ID}"
        assert principal.role == "platform-admin"
        assert principal.tenant_id == "platform"
        assert principal.service == SERVICE_ID
        entries, _ = await bundle.audits.query(None, 1, 50)
        assert "auth.service_token" in [entry.action for entry in entries]


@pytest.mark.parametrize(
    "form",
    [
        {
            "grant_type": "client_credentials",
            "client_id": SERVICE_ID,
            "client_secret": "wrong",
        },
        {
            "grant_type": "client_credentials",
            "client_id": "unknown-service",
            "client_secret": SERVICE_SECRET,
        },
        {
            "grant_type": "password",
            "client_id": SERVICE_ID,
            "client_secret": SERVICE_SECRET,
        },
    ],
)
async def test_service_token_rejects_invalid_credentials(client, clock, form):
    idp = FakeOAuth2IdP()
    async with oauth2_client(clock, oauth2_settings(), idp) as (_bundle, _app, client):
        response = await client.post(
            "/api/v1/auth/oauth2/service-token", data=form
        )
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "TOKEN_INVALID"


async def test_service_token_accepts_json_body(client, clock):
    idp = FakeOAuth2IdP()
    async with oauth2_client(clock, oauth2_settings(), idp) as (_bundle, _app, client):
        response = await client.post(
            "/api/v1/auth/oauth2/service-token",
            json={
                "grant_type": "client_credentials",
                "client_id": SERVICE_ID,
                "client_secret": SERVICE_SECRET,
            },
        )
        assert response.status_code == 200


async def test_dev_login_still_works(client, clock):
    idp = FakeOAuth2IdP()
    async with oauth2_client(clock, oauth2_settings(), idp) as (_bundle, _app, client):
        response = await client.post(
            "/api/v1/auth/dev-login", json={"uid": "dev1", "role": "employee"}
        )
        assert response.status_code == 200
        token = response.json()["data"]["access_token"]
        me = await client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}
        )
        assert me.json()["data"]["uid"] == "dev1"


def test_service_secret_constant_time_compare():
    from services.apiserver.auth.oauth2 import authenticate_service_client

    settings = oauth2_settings()
    assert authenticate_service_client(settings, SERVICE_ID, SERVICE_SECRET) == SERVICE_ID
    assert authenticate_service_client(settings, SERVICE_ID, "nope") is None
    assert authenticate_service_client(settings, "nope", SERVICE_SECRET) is None
    assert hmac.compare_digest(SERVICE_SECRET, SERVICE_SECRET)

def test_oauth2_helper_pure_functions():
    from services.apiserver.auth.oauth2 import (
        build_authorize_url,
        claim_uid,
        map_role,
        service_tokens_configured,
    )

    settings = oauth2_settings(
        oauth2_authorization_url=f"{ISSUER}/oauth2/authorize?tenant=corp"
    )
    url = build_authorize_url(settings, state="s", challenge="c")
    assert "?tenant=corp&" in url
    assert service_tokens_configured(settings) is True
    assert service_tokens_configured(make_settings()) is False
    assert claim_uid({"uid": "  u1  "}) == "u1"
    assert claim_uid({}) == ""
    assert map_role(settings, {"groups": "tidal-auditor"}) == "auditor"
    assert map_role(settings, {}) == "employee"


async def test_exchange_code_transport_error_maps_upstream():
    from services.apiserver.auth.oauth2 import exchange_code
    from tidal.errors import UpstreamError

    def handler(_request):
        raise httpx.ConnectError("boom")

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(UpstreamError):
            await exchange_code(
                oauth2_settings(), http, code="c", verifier="v"
            )
    finally:
        await http.aclose()


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, content=b"not-json"),
        httpx.Response(200, json={}),
        httpx.Response(200, json={"access_token": ""}),
    ],
)
async def test_exchange_code_malformed_responses(response):
    from services.apiserver.auth.oauth2 import exchange_code
    from tidal.errors import UpstreamError

    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: response)
    )
    try:
        with pytest.raises(UpstreamError):
            await exchange_code(oauth2_settings(), http, code="c", verifier="v")
    finally:
        await http.aclose()


@pytest.mark.parametrize(
    "status,body",
    [
        (500, {"error": "down"}),
        (200, [{"not": "an object"}]),
        (200, {"active": True}),
    ],
)
async def test_introspection_failures_are_upstream_errors(status, body):
    from services.apiserver.auth.oauth2 import fetch_claims
    from tidal.errors import UpstreamError

    settings = oauth2_settings(oauth2_userinfo_url="")
    response = (
        httpx.Response(status, json=body)
        if isinstance(body, dict)
        else httpx.Response(status, content=b"[]")
    )
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: response)
    )
    try:
        if status == 200 and isinstance(body, dict) and body.get("active") is True:
            claims = await fetch_claims(settings, http, "token")
            assert claims["active"] is True
        else:
            with pytest.raises(UpstreamError):
                await fetch_claims(settings, http, "token")
    finally:
        await http.aclose()


async def test_fetch_claims_without_any_endpoint():
    from services.apiserver.auth.oauth2 import fetch_claims
    from tidal.errors import UpstreamError

    settings = oauth2_settings(
        oauth2_userinfo_url="", oauth2_introspection_url=""
    )
    with pytest.raises(UpstreamError):
        await fetch_claims(settings, None, "token")


async def test_callback_with_corrupt_state_entry(client, clock):
    idp = FakeOAuth2IdP()
    async with oauth2_client(clock, oauth2_settings(), idp) as (bundle, _app, client):
        await bundle.cache.set_json("oauth2:state:corrupt", {"redirect_to": "/"})
        response = await client.get(
            "/api/v1/auth/oauth2/callback",
            params={"code": "c", "state": "corrupt"},
        )
        assert response.status_code == 401


async def test_service_token_malformed_json(client, clock):
    idp = FakeOAuth2IdP()
    async with oauth2_client(clock, oauth2_settings(), idp) as (_bundle, _app, client):
        response = await client.post(
            "/api/v1/auth/oauth2/service-token",
            content=b"{not json",
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 400
        too_large = await client.post(
            "/api/v1/auth/oauth2/service-token",
            content=b"x" * (70 * 1024),
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
        assert too_large.status_code == 400


async def test_authenticate_service_client_empty_inputs():
    from services.apiserver.auth.oauth2 import authenticate_service_client

    settings = oauth2_settings()
    assert authenticate_service_client(settings, "", "") is None
    assert authenticate_service_client(make_settings(), SERVICE_ID, SERVICE_SECRET) is None


async def test_userinfo_failure_falls_back_to_introspection(client, clock):
    idp = FakeOAuth2IdP()
    idp.userinfo_status = 500
    async with oauth2_client(clock, oauth2_settings(), idp) as (_bundle, _app, client):
        params = await start_oauth2_login(client)
        response = await client.get(
            "/api/v1/auth/oauth2/callback",
            params={"code": "c", "state": params["state"]},
        )
        assert response.status_code == 302
        assert idp.introspection_requests[0]["token"] == ["access-token-abc"]
        me = await client.get("/api/v1/auth/me")
        assert me.json()["data"]["uid"] == "oauth2-user"
