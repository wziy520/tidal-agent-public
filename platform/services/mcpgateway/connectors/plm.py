"""PLM connector (read-only item, BOM, document and ECN lookups).

The upstream contract is the tenant PLM gateway (``/api/v1``):

* ``GET /api/v1/items/{item_id}`` or ``GET /api/v1/items?item_no=``
* ``GET /api/v1/boms/{bom_id}``
* ``GET /api/v1/documents/{document_id}``
* ``GET /api/v1/ecns``

Only the fields needed by the 大型科技制造企业 manufacturing workflows are returned.  The
adapter never writes back to PLM, credentials are injected server-side by the
shared connector runtime, and every call is audited fail-closed with a pinned
``tool_uid``.
"""

from __future__ import annotations

from typing import Any

from services.mcpgateway.connectors._util import (
    bounded_int,
    optional_str,
    pick,
    quote_path,
    required_str,
    text_payload,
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
DEFAULT_DOC_BYTES = 262_144
_ITEM_FIELDS = ("item_id", "item_no", "name", "revision", "lifecycle_state", "unit")
_BOM_FIELDS = ("item_no", "item_id", "name", "qty", "unit", "revision")
_ECN_FIELDS = ("ecn_id", "title", "status", "product_id", "effective_date")

_GET_ITEM = {
    "type": "object",
    "properties": {
        "item_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "item_no": {"type": "string", "minLength": 1, "maxLength": 128},
        "plant": {"type": "string", "maxLength": 64},
    },
    "anyOf": [{"required": ["item_id"]}, {"required": ["item_no"]}],
    "additionalProperties": False,
}
_GET_BOM = {
    "type": "object",
    "properties": {
        "bom_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "depth": {"type": "integer", "minimum": 1, "maximum": 10},
        "limit": {"type": "integer", "minimum": 1, "maximum": 500},
    },
    "required": ["bom_id"],
    "additionalProperties": False,
}
_GET_DOCUMENT = {
    "type": "object",
    "properties": {
        "document_id": {"type": "string", "minLength": 1, "maxLength": 256},
        "max_bytes": {"type": "integer", "minimum": 1024, "maximum": 1_048_576},
    },
    "required": ["document_id"],
    "additionalProperties": False,
}
_LIST_ECN = {
    "type": "object",
    "properties": {
        "product_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "status": {"type": "string", "maxLength": 32},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
    },
    "additionalProperties": False,
}


def _rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        rows = payload.get("items")
        if isinstance(rows, list):
            return [row for row in rows if isinstance(row, dict)]
    raise ConnectorError("UPSTREAM_INVALID_JSON", "PLM list payload has no items")


def build_plm_connector(
    *,
    server_name: str = "plm",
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

    async def get_item(
        ctx: ConnectorContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        item_id = optional_str(args, "item_id", max_length=128)
        item_no = optional_str(args, "item_no", max_length=128)
        if (bool(item_id)) == (bool(item_no)):
            raise ConnectorError(
                "INVALID_ARGUMENT", "provide exactly one of item_id or item_no"
            )
        plant = optional_str(args, "plant", max_length=64)
        if item_id:
            response = await upstream.request(
                "GET",
                f"/api/v1/items/{quote_path(item_id)}",
                headers=headers(ctx),
                params={"plant": plant} if plant else None,
            )
            data = response.json()
            if not isinstance(data, dict):
                raise ConnectorError(
                    "UPSTREAM_INVALID_JSON", "PLM item is not an object"
                )
            return {**pick(data, _ITEM_FIELDS), "item_id": item_id}
        params: dict[str, Any] = {"item_no": item_no}
        if plant:
            params["plant"] = plant
        response = await upstream.request(
            "GET", "/api/v1/items", headers=headers(ctx), params=params
        )
        rows = _rows(response.json())
        return {
            "items": [pick(row, _ITEM_FIELDS) for row in rows],
            "item_no": item_no,
            "truncated": False,
        }

    async def get_bom(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
        bom_id = required_str(args, "bom_id", max_length=128)
        depth = bounded_int(args, "depth", default=3, minimum=1, maximum=10)
        limit = bounded_int(
            args, "limit", default=DEFAULT_LIMIT, minimum=1, maximum=500
        )
        response = await upstream.request(
            "GET",
            f"/api/v1/boms/{quote_path(bom_id)}",
            headers=headers(ctx),
            params={"depth": depth},
        )
        data = response.json()
        if not isinstance(data, dict):
            raise ConnectorError("UPSTREAM_INVALID_JSON", "PLM BOM is not an object")
        rows = data.get("items")
        if not isinstance(rows, list):
            raise ConnectorError("UPSTREAM_INVALID_JSON", "PLM BOM has no items")
        total = data.get("total")
        total = total if isinstance(total, int) and total >= 0 else len(rows)
        items = [pick(row, _BOM_FIELDS) for row in rows[:limit] if isinstance(row, dict)]
        return {
            "bom_id": bom_id,
            "product_id": data.get("product_id"),
            "revision": data.get("revision"),
            "depth": depth,
            "items": items,
            "total": total,
            "truncated": total > len(items) or len(rows) > len(items),
        }

    async def get_document(
        ctx: ConnectorContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        document_id = required_str(args, "document_id", max_length=256)
        limit = bounded_int(
            args,
            "max_bytes",
            default=DEFAULT_DOC_BYTES,
            minimum=1024,
            maximum=1_048_576,
        )
        response = await upstream.request(
            "GET",
            f"/api/v1/documents/{quote_path(document_id)}",
            headers=headers(ctx),
        )
        data = response.json()
        if not isinstance(data, dict):
            raise ConnectorError(
                "UPSTREAM_INVALID_JSON", "PLM document is not an object"
            )
        raw = str(data.get("content") or "").encode()
        body = text_payload(raw, limit=limit)
        return {
            "document_id": document_id,
            "title": str(data.get("title") or "")[:300],
            "version": data.get("version"),
            "content": body["content"],
            "encoding": body["encoding"],
            "size": body["size"],
            "sha256": body["sha256"],
            "truncated": body["truncated"] or len(raw) > limit,
        }

    async def list_ecn(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
        limit = bounded_int(
            args, "limit", default=DEFAULT_LIMIT, minimum=1, maximum=200
        )
        params: dict[str, Any] = {"limit": limit}
        product_id = optional_str(args, "product_id", max_length=128)
        status = optional_str(args, "status", max_length=32)
        if product_id:
            params["product_id"] = product_id
        if status:
            params["status"] = status
        response = await upstream.request(
            "GET", "/api/v1/ecns", headers=headers(ctx), params=params
        )
        rows = _rows(response.json())
        items = [pick(row, _ECN_FIELDS) for row in rows[:limit]]
        return {"items": items, "truncated": len(rows) > len(items)}

    tools = (
        ToolSpec(
            "plm.get_item",
            "Look up one PLM item by id or item number, or search by item number "
            "(read-only).",
            _GET_ITEM,
            get_item,
        ),
        ToolSpec(
            "plm.get_bom",
            "Read a BOM header and its bounded item lines (read-only).",
            _GET_BOM,
            get_bom,
        ),
        ToolSpec(
            "plm.get_document",
            "Read one PLM document body, byte-bounded with a sha256 digest "
            "(read-only).",
            _GET_DOCUMENT,
            get_document,
        ),
        ToolSpec(
            "plm.list_ecn",
            "List engineering change notices for a product (read-only).",
            _LIST_ECN,
            list_ecn,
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


__all__ = ["build_plm_connector"]