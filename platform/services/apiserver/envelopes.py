"""Uniform envelope construction (never hand-built inside routers)."""

from __future__ import annotations

from typing import Any

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

ENVELOPE_KEYS = frozenset({"success", "data", "error"})


def ok(data: Any) -> dict[str, Any]:
    return {"success": True, "data": data, "error": None, "meta": None}


def paginated(
    items: list[Any],
    total: int,
    page: int,
    limit: int,
    *,
    warning: str | None = None,
) -> dict[str, Any]:
    meta: dict[str, Any] = {"total": total, "page": page, "limit": limit}
    if warning is not None:
        meta["warning"] = warning
    return {"success": True, "data": items, "error": None, "meta": meta}


def error_envelope(
    code: str,
    message: str,
    details: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        error["details"] = details
    return {"success": False, "data": None, "error": error, "meta": None}


def is_envelope(payload: Any) -> bool:
    return isinstance(payload, dict) and payload.keys() >= ENVELOPE_KEYS


def json_response(
    payload: dict[str, Any],
    *,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=jsonable_encoder(payload),
        headers=headers,
    )


def paginated_response(
    items: list[Any],
    total: int,
    page: int,
    limit: int,
    *,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return json_response(
        paginated(items, total, page, limit), headers=headers
    )


def error_response(
    code: str,
    message: str,
    *,
    status_code: int = 400,
    details: list[dict[str, Any]] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=jsonable_encoder(error_envelope(code, message, details)),
    )