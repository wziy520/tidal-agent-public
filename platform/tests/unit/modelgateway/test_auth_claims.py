"""Claim validation edge cases for task JWT verification.

Every malformed claim must fail closed with ``AuthError``; a virtual key token
must declare its model whitelist explicitly.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import jwt
import pytest

from services.modelgateway.auth import (
    HmacKeyProvider,
    current_epoch,
    principal_from_token,
    require_tenant_header,
    verify_with_settings,
)
from tidal.errors import AuthError, ForbiddenError

from .conftest import AUDIENCE, SECRET, make_token


def _token(claims: dict, *, secret: str = SECRET, algorithm: str = "HS256") -> str:
    base = {
        "sub": "u-1",
        "tidal:tenant": "tenant-1",
        "tidal:role": "employee",
        "aud": AUDIENCE,
        "exp": int(time.time()) + 300,
        "iat": int(time.time()),
    }
    base.update(claims)
    return jwt.encode(base, secret, algorithm=algorithm)


def _principal(token: str, **kwargs):
    return principal_from_token(
        token,
        key_provider=HmacKeyProvider(SECRET),
        audience=AUDIENCE,
        **kwargs,
    )


@pytest.mark.parametrize(
    "claims",
    [
        {"tidal:scopes": 5},
        {"tidal:token_budget": True},
        {"tidal:token_budget": 0},
        {"tidal:token_budget": -1},
        {"tidal:rpm": 0},
        {"tidal:rpm": False},
        {"tidal:tpm": -3},
        {"tidal:models": 5},
        {"tidal:models": ""},
        {"tidal:models": []},
        {"tidal:model_budgets": "m1"},
        {"tidal:model_budgets": {"": 10}},
        {"tidal:model_budgets": {"m1": 0}},
        {"tidal:key_id": 5},
        {"tidal:key_id": "key-1"},
        {"tidal:budget_scope": 5},
    ],
)
def test_malformed_claims_are_rejected(claims):
    with pytest.raises(AuthError):
        _principal(_token(claims))


def test_empty_token_is_rejected():
    with pytest.raises(AuthError) as exc:
        _principal("")
    assert exc.value.code == "invalid_token"


def test_unsupported_algorithm_is_rejected_before_decode():
    token = _token({}, algorithm="HS512")
    with pytest.raises(AuthError) as exc:
        _principal(token)
    assert "algorithm" in str(exc.value).lower()


def test_missing_sub_is_rejected():
    claims = {
        "tidal:tenant": "tenant-1",
        "aud": AUDIENCE,
        "exp": int(time.time()) + 300,
    }
    token = jwt.encode(claims, SECRET, algorithm="HS256")
    with pytest.raises(AuthError):
        _principal(token)


def test_empty_sub_is_rejected():
    with pytest.raises(AuthError):
        _principal(_token({"sub": ""}))


def test_empty_tenant_is_rejected():
    with pytest.raises(AuthError) as exc:
        _principal(_token({"tidal:tenant": ""}))
    assert exc.value.code == "missing_tenant"


def test_non_string_task_and_role_are_ignored():
    principal = _principal(
        _token({"tidal:task": 7, "tidal:role": 7, "tidal:scopes": "model:chat"})
    )
    assert principal.task_id is None
    assert principal.role is None
    assert principal.scopes == frozenset({"model:chat"})


def test_models_string_and_model_budgets_are_parsed():
    principal = _principal(
        _token(
            {
                "tidal:models": "m1 m2",
                "tidal:model_budgets": {"m1": 10},
                "tidal:rpm": 30,
                "tidal:tpm": 900,
                "tidal:budget_scope": "task",
            }
        )
    )
    assert principal.allowed_models == frozenset({"m1", "m2"})
    assert principal.model_budgets == {"m1": 10}
    assert principal.rpm == 30
    assert principal.tpm == 900
    assert principal.budget_scope == "task"


def test_tenant_header_mismatch_is_forbidden():
    principal = _principal(make_token())
    require_tenant_header(principal, principal.tenant_id)
    with pytest.raises(ForbiddenError):
        require_tenant_header(principal, "other-tenant")


def test_verify_with_settings_requires_a_secret():
    settings = SimpleNamespace(
        dev_auth_secret="", jwt_aud=AUDIENCE, jwt_alg="HS256"
    )
    with pytest.raises(AuthError):
        verify_with_settings(make_token(), settings)


def test_verify_with_settings_uses_configured_audience_and_algorithm():
    settings = SimpleNamespace(
        dev_auth_secret=SECRET, jwt_aud=AUDIENCE, jwt_alg="HS256"
    )
    principal = verify_with_settings(make_token(), settings)
    assert principal.uid == "u-1"


def test_current_epoch_returns_integer_seconds():
    epoch = current_epoch()
    assert isinstance(epoch, int)
    assert abs(epoch - int(time.time())) <= 2