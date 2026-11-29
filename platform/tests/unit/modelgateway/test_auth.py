"""MGW-T02: task JWT verification and tenant consistency (RED first)."""

from __future__ import annotations

import pytest

from services.modelgateway.auth import (
    HmacKeyProvider,
    principal_from_token,
    require_tenant_header,
)
from tidal.errors import AuthError, ForbiddenError

from .conftest import AUDIENCE, SECRET, make_token


def _principal(token: str, **kwargs):
    return principal_from_token(
        token,
        key_provider=HmacKeyProvider(SECRET),
        audience=AUDIENCE,
        **kwargs,
    )


def test_valid_token_derives_principal():
    token = make_token(task="t" * 32, budget=500)
    principal = _principal(token)

    assert principal.uid == "u-1"
    assert principal.tenant_id == "tenant-1"
    assert principal.task_id == "t" * 32
    assert principal.token_budget == 500
    assert principal.role == "employee"
    assert "model:chat" in principal.scopes


def test_employee_role_gets_chat_scope_without_explicit_scopes():
    principal = _principal(make_token(role="tenant-admin"))
    assert principal.tenant_id == "tenant-1"


@pytest.mark.parametrize(
    "token",
    [
        make_token(secret="wrong-secret"),
        make_token(expires_in=-120),
        make_token(audience="other-service"),
    ],
)
def test_invalid_tokens_rejected(token):
    with pytest.raises(AuthError):
        _principal(token)


def test_missing_role_and_scopes_forbidden():
    with pytest.raises(ForbiddenError):
        _principal(make_token(role=None, scopes=None))


def test_missing_tenant_claim_rejected():
    token = make_token()
    import jwt

    claims = jwt.decode(token, SECRET, algorithms=["HS256"], audience=AUDIENCE)
    claims.pop("tidal:tenant")
    bad = jwt.encode(claims, SECRET, algorithm="HS256")
    with pytest.raises(AuthError) as exc:
        _principal(bad)
    assert exc.value.code == "missing_tenant"


def test_missing_exp_rejected():
    import jwt

    bad = jwt.encode(
        {"sub": "u-1", "tidal:tenant": "tenant-1", "aud": AUDIENCE},
        SECRET,
        algorithm="HS256",
    )
    with pytest.raises(AuthError):
        _principal(bad)


def test_explicit_scopes_without_chat_scope_forbidden():
    token = make_token(scopes=["model:read"])
    with pytest.raises(ForbiddenError) as exc:
        _principal(token)
    assert exc.value.code == "insufficient_scope"


def test_explicit_scopes_as_space_delimited_string():
    principal = _principal(make_token(scopes="model:chat model:read"))
    assert "model:chat" in principal.scopes


def test_auditor_role_has_no_chat_scope():
    with pytest.raises(ForbiddenError):
        _principal(make_token(role="auditor"))


def test_tenant_header_must_match_claim():
    principal = _principal(make_token())
    require_tenant_header(principal, "tenant-1")
    require_tenant_header(principal, None)
    with pytest.raises(ForbiddenError) as exc:
        require_tenant_header(principal, "tenant-2")
    assert exc.value.code == "tenant_mismatch"


def test_token_budget_must_be_positive():
    token = make_token(budget=-5)
    with pytest.raises(AuthError):
        _principal(token)