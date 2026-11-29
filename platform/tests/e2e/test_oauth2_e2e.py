"""E2E OAuth2 self-hosted IdP: authorization code + service tokens (D-015)."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import httpx

from services.wiring.memory_stack import build_memory_stack, make_memory_settings
from tests.e2e.conftest import auth_headers, client_for

ISSUER = "https://idp.corp.example"
CLIENT_ID = "tidal-web"
CLIENT_SECRET = "web-secret"
SERVICE_ID = "tidal-distributor"
SERVICE_SECRET = "distributor-secret-0123456789"


class FakeIdP:
    def __init__(self) -> None:
        self.token_requests: list[dict[str, list[str]]] = []
        self.userinfo_auth: list[str] = []

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth2/token":
            self.token_requests.append(parse_qs(request.content.decode()))
            return httpx.Response(
                200,
                json={
                    "access_token": "idp-access-token",
                    "token_type": "Bearer",
                    "expires_in": 300,
                },
            )
        if request.url.path == "/oauth2/userinfo":
            self.userinfo_auth.append(request.headers.get("authorization", ""))
            return httpx.Response(
                200, json={"sub": "oauth2-user", "groups": ["tidal-tenant-admin"]}
            )
        return httpx.Response(404)


def oauth2_settings(**overrides):
    values = {
        "oauth2_issuer": ISSUER,
        "oauth2_client_id": CLIENT_ID,
        "oauth2_client_secret": CLIENT_SECRET,
        "oauth2_authorization_url": f"{ISSUER}/oauth2/authorize",
        "oauth2_token_url": f"{ISSUER}/oauth2/token",
        "oauth2_userinfo_url": f"{ISSUER}/oauth2/userinfo",
        "oauth2_redirect_uri": "http://testserver/api/v1/auth/oauth2/callback",
        "oauth2_service_clients": {SERVICE_ID: SERVICE_SECRET},
        "oauth2_service_tenant": "platform",
        "oauth2_service_role": "platform-admin",
    }
    values.update(overrides)
    return make_memory_settings(**values)


async def test_oauth2_callback_issues_platform_jwt() -> None:
    idp = FakeIdP()
    transport = httpx.MockTransport(idp.handler)
    http = httpx.AsyncClient(transport=transport)
    stack = build_memory_stack(settings=oauth2_settings(), http=http)
    try:
        async with client_for(stack.apiserver) as api:
            login = await api.get(
                "/api/v1/auth/oauth2/login", params={"redirect_to": "/console"}
            )
            assert login.status_code == 302
            location = login.headers["location"]
            assert location.startswith(f"{ISSUER}/oauth2/authorize?")
            params = {
                key: values[0]
                for key, values in parse_qs(urlsplit(location).query).items()
            }
            assert params["code_challenge_method"] == "S256"

            callback = await api.get(
                "/api/v1/auth/oauth2/callback",
                params={"code": "auth-code", "state": params["state"]},
            )
            assert callback.status_code == 302, callback.text
            assert callback.headers["location"] == "/console"
            assert "tidal_session=" in callback.headers["set-cookie"].lower()

            form = idp.token_requests[0]
            assert form["grant_type"] == ["authorization_code"]
            assert form["code"] == ["auth-code"]
            assert form["code_verifier"][0]
            assert idp.userinfo_auth == ["Bearer idp-access-token"]

            me = await api.get("/api/v1/auth/me")
            assert me.status_code == 200, me.text
            assert me.json()["data"]["uid"] == "oauth2-user"
            assert me.json()["data"]["role"] == "tenant-admin"

        entries, _ = await stack.audit.query(None, 1, 100)
        actions = [entry.action for entry in entries]
        assert "auth.login" in actions
        assert await stack.audit.verify_chain() is True
    finally:
        await http.aclose()


async def test_service_token_rate_limit_enforced() -> None:
    stack = build_memory_stack(
        settings=oauth2_settings(oauth2_service_token_rate_per_min=2)
    )
    body = {
        "grant_type": "client_credentials",
        "client_id": SERVICE_ID,
        "client_secret": SERVICE_SECRET,
    }
    async with client_for(stack.apiserver) as api:
        first = await api.post("/api/v1/auth/oauth2/service-token", json=body)
        second = await api.post("/api/v1/auth/oauth2/service-token", json=body)
        third = await api.post("/api/v1/auth/oauth2/service-token", json=body)

        assert first.status_code == 200, first.text
        assert second.status_code == 200, second.text
        assert third.status_code == 429
        assert third.json()["error"]["code"] == "RATE_LIMITED"

        token = first.json()["data"]["access_token"]
        notified = await api.post(
            "/internal/v1/notify",
            json={"uid": "u1", "event": "task.succeeded", "payload": {"task_id": "t1"}},
            headers=auth_headers(token),
        )
        assert notified.status_code == 200, notified.text
        assert notified.json()["data"]["service"] == SERVICE_ID

    entries, _ = await stack.audit.query(None, 1, 100)
    actions = [entry.action for entry in entries]
    assert actions.count("auth.service_token") == 2
    assert "auth.service_token_failed" in actions