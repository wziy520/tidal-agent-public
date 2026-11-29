"""Boundary validation for workflow params (13b section 2.3 hard constraints)."""

from __future__ import annotations

import copy
import re
from datetime import date
from typing import Any

SECRET_KEY = re.compile(
    r"(?i)(^|_)(password|secret|api_?key|access_key|private_key|credential)($|_)"
    r"|^token$|_token$|^token_"
)
EXTERNAL_URL = re.compile(r"(?i)^\s*(https?|ftp)://")
PATH_TRAVERSAL = re.compile(r"(^|[\\/])\.\.([\\/]|$)")
STRUCTURAL_SUFFIXES = (
    "Ref",
    "Refs",
    "Spec",
    "Grid",
    "Case",
    "Set",
    "Scheme",
    "ParamSet",
    "Profile",
)


class ParamValidationError(ValueError):
    """Raised when task params violate the workflow boundary contract."""


def validate_params(schema: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(params, dict):
        raise ParamValidationError("params must be an object")
    _scan_tree(params)
    unknown = sorted(set(params) - set(schema))
    if unknown:
        raise ParamValidationError(f"unknown params: {', '.join(unknown)}")
    validated: dict[str, Any] = {}
    for name, spec in schema.items():
        if name in params:
            validated[name] = _validate_value(name, spec, params[name])
        elif "default" in spec:
            validated[name] = copy.deepcopy(spec["default"])
        else:
            raise ParamValidationError(f"missing required param: {name}")
    _scan_tree(validated)
    return validated


def _validate_value(name: str, spec: dict[str, Any], value: Any) -> Any:
    declared = str(spec.get("type", "str"))
    if declared.startswith("list["):
        if not isinstance(value, list):
            raise ParamValidationError(f"{name} must be a list")
        minimum = spec.get("min")
        maximum = spec.get("max")
        if minimum is not None and len(value) < int(minimum):
            raise ParamValidationError(f"{name} requires at least {minimum} items")
        if maximum is not None and len(value) > int(maximum):
            raise ParamValidationError(f"{name} allows at most {maximum} items")
        item_type = declared[5:-1]
        return [_validate_scalar(name, item_type, item, spec) for item in value]
    return _validate_scalar(name, declared, value, spec)


def _validate_scalar(name: str, declared: str, value: Any, spec: dict[str, Any]) -> Any:
    if declared == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ParamValidationError(f"{name} must be an integer")
        _bounds(name, value, spec)
        return value
    if declared == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ParamValidationError(f"{name} must be a number")
        _bounds(name, float(value), spec)
        return float(value)
    if declared == "bool":
        if not isinstance(value, bool):
            raise ParamValidationError(f"{name} must be a boolean")
        return value
    if declared == "enum":
        allowed = spec.get("values")
        if isinstance(allowed, list) and value not in allowed:
            raise ParamValidationError(f"{name} must be one of {allowed}")
        if not isinstance(value, str):
            raise ParamValidationError(f"{name} must be an enum string")
        return value
    if declared == "date":
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, str) and (value == "today" or _is_iso_date(value)):
            return value
        raise ParamValidationError(f"{name} must be an ISO date")
    if declared == "dict" or declared.endswith(STRUCTURAL_SUFFIXES):
        if isinstance(value, dict):
            return copy.deepcopy(value)
        if isinstance(value, str) and value.strip():
            return value
        raise ParamValidationError(f"{name} must be a reference object or non-empty string")
    if declared in {"s3_uri", "s3_prefix"}:
        if not isinstance(value, str) or not value.startswith("s3://"):
            raise ParamValidationError(f"{name} must be an s3:// URI")
        return value
    if declared == "mcp_ref":
        if isinstance(value, dict):
            return copy.deepcopy(value)
        if isinstance(value, str) and value.strip():
            return value
        raise ParamValidationError(f"{name} must be an MCP reference")
    if declared == "str":
        if not isinstance(value, str):
            raise ParamValidationError(f"{name} must be a string")
        maximum = spec.get("max")
        if maximum is not None and len(value) > int(maximum):
            raise ParamValidationError(f"{name} exceeds max length {maximum}")
        return value
    if isinstance(value, (str, int, float, bool)):
        return value
    raise ParamValidationError(f"{name} has unsupported declared type {declared}")


def _bounds(name: str, value: float, spec: dict[str, Any]) -> None:
    minimum = spec.get("min")
    maximum = spec.get("max", spec.get("le"))
    if minimum is not None and value < float(minimum):
        raise ParamValidationError(f"{name} must be >= {minimum}")
    if maximum is not None and value > float(maximum):
        raise ParamValidationError(f"{name} must be <= {maximum}")


def _is_iso_date(value: str) -> bool:
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _scan_tree(value: Any, path: str = "") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            key_name = str(key)
            if SECRET_KEY.search(key_name):
                raise ParamValidationError(f"secret params are not allowed: {path}{key_name}")
            _scan_tree(item, f"{path}{key_name}.")
    elif isinstance(value, (list, tuple)):
        for item in value:
            _scan_tree(item, path)
    elif isinstance(value, str):
        if EXTERNAL_URL.match(value):
            raise ParamValidationError(f"external URL is not allowed: {path.rstrip('.')}")
        if PATH_TRAVERSAL.search(value):
            raise ParamValidationError(f"path traversal is not allowed: {path.rstrip('.')}")
        if value.startswith("/"):
            raise ParamValidationError(f"absolute path is not allowed: {path.rstrip('.')}")
