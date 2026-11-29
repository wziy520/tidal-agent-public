"""Inbound MCP JWT verification."""

from __future__ import annotations

import time

import jwt
import pytest

from services.mcpgateway.auth import (
    HmacKeyProvider,
    principal_from_token,
    require_tenant_header,
    verify_with_settings,
)
from tidal.errors import AuthError, ForbiddenError

from .conftest import AUDIENCE, SECRET, make_token


def _principal(token: str):
    return principal_from_token(
        token, key_provider=HmacKeyProvider(SECRET), audience=AUDIENCE
    )


def test_valid_token_derives_principal():
    principal = _principal(make_token(task="task-9"))
    assert principal.tenant_id == "tenant-1"
    assert principal.uid == "u-1"
    assert principal.task_id == "task-9"
    assert "mcp:call" in principal.scopes


def test_explicit_scope_string_accepted():
    assert "mcp:call" in _principal(make_token(scopes="mcp:call other")).scopes


@pytest.mark.parametrize(
    "token",
    [
        make_token(secret="wrong"),
        make_token(expires_in=-120),
        make_token(audience="other"),
    ],
)
def test_invalid_tokens_rejected(token):
    with pytest.raises(AuthError):
        _principal(token)


def test_missing_tenant_rejected():
    bad = jwt.encode(
        {"sub": "u-1", "aud": AUDIENCE, "exp": int(time.time()) + 60},
        SECRET,
        algorithm="HS256",
    )
    with pytest.raises(AuthError) as exc:
        _principal(bad)
    assert exc.value.code == "missing_tenant"


def test_bad_scope_type_rejected():
    bad = jwt.encode(
        {
            "sub": "u-1",
            "tidal:tenant": "tenant-1",
            "tidal:scopes": {"bad": True},
            "aud": AUDIENCE,
            "exp": int(time.time()) + 60,
        },
        SECRET,
        algorithm="HS256",
    )
    with pytest.raises(AuthError):
        _principal(bad)


@pytest.mark.parametrize("token", [make_token(role="auditor"), make_token(role=None)])
def test_missing_call_scope_forbidden(token):
    with pytest.raises(ForbiddenError):
        _principal(token)


def test_tenant_header_mismatch_rejected():
    principal = _principal(make_token())
    require_tenant_header(principal, "tenant-1")
    with pytest.raises(ForbiddenError) as exc:
        require_tenant_header(principal, "tenant-2")
    assert exc.value.code == "tenant_mismatch"


def test_verify_with_settings_requires_secret():
    class Settings:
        dev_auth_secret = ""
        jwt_aud = AUDIENCE

    with pytest.raises(AuthError):
        verify_with_settings(make_token(), Settings())