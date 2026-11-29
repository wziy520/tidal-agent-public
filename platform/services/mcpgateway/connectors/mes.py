"""MES connector (read-only work orders, process parameters, traceability).

Upstream contract (tenant MES gateway, ``/api/v1``):

* ``GET /api/v1/work-orders``
* ``GET /api/v1/work-orders/{work_order_id}``
* ``GET /api/v1/work-orders/{work_order_id}/process-params``
* ``GET /api/v1/trace?serial=``

The adapter is deliberately read-only.  Quantities and process limits are
returned as-is from the domain system; the connector does not interpret or
write production state.
"""

from __future__ import annotations

from typing import Any

from services.mcpgateway.connectors._util import (
    bounded_int,
    optional_str,
    pick,
    quote_path,
    required_str,
)
from services.mcpgateway.connectors.base import (
    AuditSink,
    Connector,
    ConnectorContext,
    ConnectorError,
    CredentialProvider,
    ToolSpec,
)
from services.mcpgateway.connectors.http import UpstreamHttp

DEFAULT_LIMIT = 100
_WORK_ORDER_FIELDS = (
    "work_order_id",
    "line",
    "status",
    "product_id",
    "planned_qty",
    "completed_qty",
    "start_at",
    "end_at",
)
_PROCESS_FIELDS = (
    "process_id",
    "param",
    "value",
    "unit",
    "lower_limit",
    "upper_limit",
    "ts",
)
_TRACE_FIELDS = ("station", "work_order_id", "ts", "result")

_LIST_WORK_ORDERS = {
    "type": "object",
    "properties": {
        "line": {"type": "string", "maxLength": 64},
        "status": {
            "type": "string",
            "enum": ["planned", "released", "in_progress", "completed", "closed"],
        },
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
    },
    "additionalProperties": False,
}
_WORK_ORDER = {
    "type": "object",
    "properties": {"work_order_id": {"type": "string", "minLength": 1, "maxLength": 128}},
    "required": ["work_order_id"],
    "additionalProperties": False,
}
_PROCESS_PARAMS = {
    "type": "object",
    "properties": {
        "work_order_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "process_id": {"type": "string", "maxLength": 64},
    },
    "required": ["work_order_id"],
    "additionalProperties": False,
}
_TRACE = {
    "type": "object",
    "properties": {
        "serial": {"type": "string", "minLength": 1, "maxLength": 128},
        "limit": {"type": "integer", "minimum": 1, "maximum": 500},
    },
    "required": ["serial"],
    "additionalProperties": False,
}


def _rows(payload: Any, *, what: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        rows = payload.get("items")
        if isinstance(rows, list):
            return [row for row in rows if isinstance(row, dict)]
    raise ConnectorError("UPSTREAM_INVALID_JSON", f"MES {what} payload has no items")


def build_mes_connector(
    *,
    server_name: str = "mes",
    base_url: str,
    credentials: CredentialProvider,
    transport: Any | None = None,
    audit: AuditSink | None = None,
    gateway_token: str = "",
    pinned_uids: dict[str, str] | None = None,
) -> Connector:
    upstream = UpstreamHttp(base_url, transport=transport)

    def headers(ctx: ConnectorContext) -> dict[str, str]:
        return ctx.upstream_headers()

    async def list_work_orders(
        ctx: ConnectorContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        limit = bounded_int(
            args, "limit", default=DEFAULT_LIMIT, minimum=1, maximum=200
        )
        params: dict[str, Any] = {"limit": limit}
        line = optional_str(args, "line", max_length=64)
        status = optional_str(args, "status", max_length=32)
        if line:
            params["line"] = line
        if status:
            params["status"] = status
        response = await upstream.request(
            "GET", "/api/v1/work-orders", headers=headers(ctx), params=params
        )
        data = response.json()
        rows = _rows(data, what="work order")
        total = data.get("total") if isinstance(data, dict) else None
        total = total if isinstance(total, int) and total >= 0 else len(rows)
        items = [pick(row, _WORK_ORDER_FIELDS) for row in rows[:limit]]
        return {
            "items": items,
            "total": total,
            "truncated": total > len(items) or len(rows) > len(items),
        }

    async def get_work_order(
        ctx: ConnectorContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        work_order_id = required_str(args, "work_order_id", max_length=128)
        response = await upstream.request(
            "GET",
            f"/api/v1/work-orders/{quote_path(work_order_id)}",
            headers=headers(ctx),
        )
        data = response.json()
        if not isinstance(data, dict):
            raise ConnectorError(
                "UPSTREAM_INVALID_JSON", "MES work order is not an object"
            )
        return {**pick(data, _WORK_ORDER_FIELDS), "work_order_id": work_order_id}

    async def get_process_params(
        ctx: ConnectorContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        work_order_id = required_str(args, "work_order_id", max_length=128)
        process_id = optional_str(args, "process_id", max_length=64)
        params = {"process_id": process_id} if process_id else None
        response = await upstream.request(
            "GET",
            f"/api/v1/work-orders/{quote_path(work_order_id)}/process-params",
            headers=headers(ctx),
            params=params,
        )
        rows = _rows(response.json(), what="process parameter")
        return {
            "work_order_id": work_order_id,
            "items": [pick(row, _PROCESS_FIELDS) for row in rows],
        }

    async def query_trace(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
        serial = required_str(args, "serial", max_length=128)
        limit = bounded_int(args, "limit", default=100, minimum=1, maximum=500)
        response = await upstream.request(
            "GET",
            "/api/v1/trace",
            headers=headers(ctx),
            params={"serial": serial, "limit": limit},
        )
        rows = _rows(response.json(), what="trace")
        items = [pick(row, _TRACE_FIELDS) for row in rows[:limit]]
        return {"serial": serial, "items": items, "truncated": len(rows) > len(items)}

    tools = (
        ToolSpec(
            "mes.list_work_orders",
            "List MES work orders filtered by line and status (read-only).",
            _LIST_WORK_ORDERS,
            list_work_orders,
        ),
        ToolSpec(
            "mes.get_work_order",
            "Read one MES work order (read-only).",
            _WORK_ORDER,
            get_work_order,
        ),
        ToolSpec(
            "mes.get_process_params",
            "Read process parameters recorded for a work order (read-only).",
            _PROCESS_PARAMS,
            get_process_params,
        ),
        ToolSpec(
            "mes.query_trace",
            "Read the station trace for one serial number (read-only).",
            _TRACE,
            query_trace,
        ),
    )
    return Connector(
        server_name=server_name,
        tools=tools,
        credentials=credentials,
        audit=audit,
        gateway_token=gateway_token,
        pinned_uids=pinned_uids,
        resources=(upstream,),
    )


__all__ = ["build_mes_connector"]