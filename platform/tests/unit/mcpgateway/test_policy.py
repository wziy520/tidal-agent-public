"""MCP-T06: allowlist levels, parameter constraints and approvals (RED first)."""

from __future__ import annotations

import time

import jwt
import pytest

from services.mcpgateway.errors import FORBIDDEN, JsonRpcError
from services.mcpgateway.hashing import args_hash
from services.mcpgateway.policy import (
    ApprovalVerifier,
    check_constraints,
    readonly_sql_ok,
    resolve_level,
)

SECRET = "policy-secret"
AUDIENCE = "mcp-gateway"


def _level(server: dict, grant: dict, tool: str):
    return resolve_level(server, grant, tool)


def test_l0_tool_is_permanently_forbidden():
    decision = _level({"danger": "L0"}, {}, "danger")
    assert decision.allowed is False
    assert decision.code == "tool_forbidden"


def test_l1_is_auto_allowed_without_grant_override():
    decision = _level({"search": "L1"}, {}, "search")
    assert decision.allowed is True
    assert decision.level == "L1"


def test_grant_can_only_downgrade():
    assert _level({"create": "L2"}, {"create": "L1"}, "create").level == "L1"
    assert _level({"create": "L2"}, {"create": "L2"}, "create").level == "L2"


def test_tool_absent_from_allowlist_is_forbidden():
    decision = _level({"search": "L1"}, {}, "delete_all")
    assert decision.allowed is False


def _approval_token(
    *,
    tool_uid: str,
    arguments: dict,
    level: int = 2,
    approvers: list[str] | None = None,
    expires_in: int = 120,
    secret: str = SECRET,
    audience: str = AUDIENCE,
) -> str:
    claims = {
        "sub": "u-1",
        "tool_uid": tool_uid,
        "args_hash": args_hash(arguments),
        "level": level,
        "aud": audience,
        "exp": int(time.time()) + expires_in,
    }
    if approvers is not None:
        claims["approvers"] = approvers
    return jwt.encode(claims, secret, algorithm="HS256")


def _verifier(**overrides) -> ApprovalVerifier:
    data = {"secret": SECRET, "audience": AUDIENCE, "enable_l3": False}
    data.update(overrides)
    return ApprovalVerifier(**data)


def test_l2_without_token_requires_approval():
    verifier = _verifier()
    with pytest.raises(JsonRpcError) as exc:
        verifier.verify(None, tool_uid="u" * 64, args_hash=args_hash({}), required_level=2)
    assert exc.value.code == FORBIDDEN
    assert exc.value.data["code"] == "APPROVAL_REQUIRED"


def test_l2_token_must_match_args_hash_and_tool_uid():
    verifier = _verifier()
    token = _approval_token(tool_uid="a" * 64, arguments={"x": 1})
    verifier.verify(token, tool_uid="a" * 64, args_hash=args_hash({"x": 1}), required_level=2)
    with pytest.raises(JsonRpcError):
        verifier.verify(
            token, tool_uid="a" * 64, args_hash=args_hash({"x": 2}), required_level=2
        )
    with pytest.raises(JsonRpcError):
        verifier.verify(
            token, tool_uid="b" * 64, args_hash=args_hash({"x": 1}), required_level=2
        )


def test_approval_signature_expiry_and_audience():
    verifier = _verifier()
    arguments = {"x": 1}
    for token in (
        _approval_token(tool_uid="a" * 64, arguments=arguments, secret="wrong"),
        _approval_token(tool_uid="a" * 64, arguments=arguments, expires_in=-120),
        _approval_token(tool_uid="a" * 64, arguments=arguments, audience="other"),
    ):
        with pytest.raises(JsonRpcError):
            verifier.verify(
                token,
                tool_uid="a" * 64,
                args_hash=args_hash(arguments),
                required_level=2,
            )


def test_l3_disabled_by_default():
    verifier = _verifier()
    token = _approval_token(
        tool_uid="a" * 64, arguments={}, level=3, approvers=["admin-1", "admin-2"]
    )
    with pytest.raises(JsonRpcError):
        verifier.verify(token, tool_uid="a" * 64, args_hash=args_hash({}), required_level=3)


def test_l3_requires_two_distinct_approvers_when_enabled():
    verifier = _verifier(enable_l3=True)
    arguments = {}
    good = _approval_token(
        tool_uid="a" * 64, arguments=arguments, level=3, approvers=["a", "b"]
    )
    verifier.verify(good, tool_uid="a" * 64, args_hash=args_hash(arguments), required_level=3)
    same = _approval_token(
        tool_uid="a" * 64, arguments=arguments, level=3, approvers=["a", "a"]
    )
    with pytest.raises(JsonRpcError):
        verifier.verify(
            same, tool_uid="a" * 64, args_hash=args_hash(arguments), required_level=3
        )


def test_prefix_enum_max_len_and_regex_constraints():
    constraints = [
        {"path": "/owner", "op": "prefix", "value": "tidal/"},
        {"path": "/base", "op": "enum", "values": ["main", "develop"]},
        {"path": "/diff", "op": "max_len", "value": 10},
        {"path": "/branch", "op": "regex", "value": "^feat/"},
        {"path": "/labels", "op": "max_items", "value": 2},
    ]
    ok = {
        "owner": "tidal/repo",
        "base": "main",
        "diff": "short",
        "branch": "feat/x",
        "labels": ["a", "b"],
    }
    assert check_constraints(constraints, ok) is None
    for bad in (
        {"owner": "other/repo"},
        {"base": "release"},
        {"diff": "x" * 11},
        {"branch": "fix/x"},
        {"labels": ["a", "b", "c"]},
        {"owner": None},
    ):
        merged = {**ok, **bad}
        if bad.get("owner") is None:
            merged.pop("owner")
        assert check_constraints(constraints, merged) is not None


def test_json_pointer_escaping_and_nested_paths():
    constraints = [{"path": "/a~1b/c~0d", "op": "enum", "values": ["ok"]}]
    assert check_constraints(constraints, {"a/b": {"c~d": "ok"}}) is None
    assert check_constraints(constraints, {"a/b": {"c~d": "no"}}) is not None


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM users",
        "drop table t",
        "UPDATE t SET x=1",
        "SELECT * FROM t",
        "select * from t limit 10; DROP TABLE x",
        "GRANT ALL ON t TO u",
    ],
)
def test_readonly_sql_rejects_writes_and_missing_limit(sql):
    assert readonly_sql_ok(sql) is False


def test_readonly_sql_accepts_limited_select():
    assert readonly_sql_ok("SELECT id FROM t WHERE id > 0 LIMIT 100") is True
    assert readonly_sql_ok("select id from t limit 1") is True


def test_readonly_sql_constraint_uses_validator():
    constraints = [{"path": "/sql", "op": "readonly_sql"}]
    assert check_constraints(constraints, {"sql": "select 1 limit 1"}) is None
    assert check_constraints(constraints, {"sql": "delete from t"}) is not None
    assert check_constraints(constraints, {"sql": "select 1"}) is not None