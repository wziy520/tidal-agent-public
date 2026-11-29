"""Fixtures for PAT tests: dev auth, memory stores and a vault key."""

from __future__ import annotations

import base64

import pytest
from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import (
    FixedClock,
    headers_for,
    make_settings,
    seed_tenant,
)

VAULT_KEY = base64.b64encode(b"\x33" * 32).decode()


@pytest.fixture
def settings():
    return make_settings(
        vault_master_key_ref=VAULT_KEY,
        credential_allowed_hosts=["mcp.example.com", ".example.com"],
        credential_require_allowlist=True,
        vault_platform_admins=["root"],
    )


@pytest.fixture
def bundle(clock: FixedClock):
    return memory_bundle(clock=clock.now)


@pytest.fixture
def app(settings, bundle):
    return create_app(settings, bundle)


@pytest.fixture
async def client(app):
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as http_client:
        yield http_client


@pytest.fixture
def auth(clock: FixedClock, settings):
    def _auth(
        uid: str,
        tenant_id: str,
        role: str = "employee",
        scopes: tuple[str, ...] | None = None,
    ) -> dict[str, str]:
        return headers_for(settings, clock, uid, tenant_id, role, scopes)

    return _auth


async def seed_employee(bundle, uid: str = "emp1", tenant_id: str = "t1"):
    return await seed_tenant(bundle, tenant_id, uid)


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def create_pat(
    client,
    headers,
    *,
    name: str = "test-pat",
    scopes: list[str] | None = None,
    expires_in_days: int | None = 30,
):
    payload: dict = {"name": name, "scopes": scopes or ["tasks:read"]}
    if expires_in_days is not None:
        payload["expires_in_days"] = expires_in_days
    return await client.post("/api/v1/auth/pats", json=payload, headers=headers)