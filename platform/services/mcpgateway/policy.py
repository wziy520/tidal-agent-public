"""Authorization levels, parameter constraints and approval tokens (spec 2.4)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import jwt

from services.mcpgateway.errors import FORBIDDEN, JsonRpcError
from services.mcpgateway.hashing import args_hash as compute_args_hash
from services.mcpgateway.schemas import LEVELS

_MISSING = object()
_WRITE_SQL = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|GRANT|COPY)\b", re.IGNORECASE
)
_HAS_LIMIT = re.compile(r"\bLIMIT\b", re.IGNORECASE)


@dataclass(frozen=True)
class LevelDecision:
    allowed: bool
    level: str
    code: str | None = None


def _rank(level: str) -> int:
    return LEVELS.index(level)


def resolve_level(
    server_allowlist: dict[str, str],
    grant_levels: dict[str, str],
    tool_name: str,
) -> LevelDecision:
    server_level = server_allowlist.get(tool_name, "L0")
    if server_level == "L0":
        return LevelDecision(False, "L0", "tool_forbidden")
    grant_level = grant_levels.get(tool_name, server_level)
    effective = server_level if _rank(grant_level) >= _rank(server_level) else grant_level
    if effective == "L0":
        return LevelDecision(False, "L0", "tool_forbidden")
    return LevelDecision(True, effective)


def resolve_pointer(document: Any, pointer: str) -> Any:
    """RFC 6901 subset used by parameter constraints; ``_MISSING`` if absent."""

    if pointer == "":
        return document
    if not pointer.startswith("/"):
        return _MISSING
    current = document
    for raw in pointer[1:].split("/"):
        part = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return _MISSING
    return current


def readonly_sql_ok(sql: str) -> bool:
    if not isinstance(sql, str):
        return False
    if _WRITE_SQL.search(sql):
        return False
    return _HAS_LIMIT.search(sql) is not None


def check_constraints(
    constraints: list[dict[str, Any]], arguments: dict[str, Any]
) -> str | None:
    for constraint in constraints:
        if not isinstance(constraint, dict):
            return "invalid constraint configuration"
        path = str(constraint.get("path", ""))
        actual = resolve_pointer(arguments, path)
        if actual is _MISSING:
            return f"missing constrained argument {path}"
        error = _check_one(constraint, actual)
        if error is not None:
            return error
    return None


def _check_one(constraint: dict[str, Any], actual: Any) -> str | None:
    op = constraint.get("op")
    path = constraint.get("path", "")
    if op == "prefix":
        if not isinstance(actual, str) or not actual.startswith(str(constraint.get("value", ""))):
            return f"{path} must start with {constraint.get('value')!r}"
    elif op == "enum":
        if actual not in (constraint.get("values") or []):
            return f"{path} must be one of {constraint.get('values')!r}"
    elif op == "max_len":
        if not isinstance(actual, (str, list, dict)) or len(actual) > int(
            constraint.get("value", 0)
        ):
            return f"{path} exceeds max length"
    elif op == "regex":
        if not isinstance(actual, str) or not re.search(str(constraint.get("value", "")), actual):
            return f"{path} does not match the required pattern"
    elif op == "max_items":
        if not isinstance(actual, list) or len(actual) > int(constraint.get("value", 0)):
            return f"{path} exceeds max items"
    elif op == "readonly_sql":
        if not readonly_sql_ok(actual):
            return f"{path} must be a read-only SQL statement with LIMIT"
    else:
        return f"unsupported constraint operator {op!r}"
    return None


def _approval_error(code: str, message: str) -> JsonRpcError:
    return JsonRpcError(FORBIDDEN, message, data={"code": code})


class ApprovalVerifier:
    def __init__(
        self,
        *,
        secret: str,
        audience: str = "mcp-gateway",
        enable_l3: bool = False,
    ) -> None:
        self._secret = secret
        self._audience = audience
        self._enable_l3 = enable_l3

    def verify(
        self,
        token: str | None,
        *,
        tool_uid: str,
        args_hash: str,
        required_level: int,
        expected_subject: str | None = None,
    ) -> dict[str, Any]:
        if not token:
            raise _approval_error("APPROVAL_REQUIRED", "approval token required")
        options = {"require": ["exp"]}
        if expected_subject is not None:
            options["require"] = ["exp", "sub"]
        try:
            claims = jwt.decode(
                token,
                self._secret,
                algorithms=["HS256"],
                audience=self._audience,
                options=options,
            )
        except jwt.PyJWTError as exc:
            raise _approval_error("APPROVAL_INVALID", "approval token is invalid") from exc
        # An approval is bound to the human who confirmed it: a token leaked
        # from user A's UI must not let user B replay the same call.
        if expected_subject is not None and claims.get("sub") != expected_subject:
            raise _approval_error(
                "APPROVAL_INVALID", "approval token belongs to another subject"
            )
        if claims.get("tool_uid") != tool_uid or claims.get("args_hash") != args_hash:
            raise _approval_error(
                "APPROVAL_INVALID", "approval token does not match this tool/arguments"
            )
        try:
            level = int(claims.get("level", 0))
        except (TypeError, ValueError) as exc:
            raise _approval_error("APPROVAL_INVALID", "invalid approval level") from exc
        if level < required_level:
            raise _approval_error("APPROVAL_INVALID", "approval level is too low")
        if required_level >= 3:
            if not self._enable_l3:
                raise _approval_error("APPROVAL_INVALID", "L3 tools are disabled")
            approvers = claims.get("approvers")
            if not isinstance(approvers, list) or len(set(map(str, approvers))) < 2:
                raise _approval_error(
                    "APPROVAL_INVALID", "L3 requires two distinct approvers"
                )
            if expected_subject is not None and expected_subject not in map(
                str, approvers
            ):
                raise _approval_error(
                    "APPROVAL_INVALID",
                    "L3 approvers must include the requesting subject",
                )
        return claims


def approval_args_hash(arguments: dict[str, Any]) -> str:
    return compute_args_hash(arguments)