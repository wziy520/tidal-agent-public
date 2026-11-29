"""QMS connector (read-only inspection, NCR, 8D and PPAP evidence).

Upstream contract (tenant QMS gateway, ``/api/v1``):

* ``GET /api/v1/inspections/{inspection_id}``
* ``GET /api/v1/nonconformances``
* ``GET /api/v1/8d/{report_id}``
* ``GET /api/v1/ppap?part_id=``

Quality evidence is sensitive: free-text fields are bounded, only structured
fields are returned, and the adapter is read-only.  Credential injection,
``tool_uid`` pinning and fail-closed auditing are inherited from the shared
connector runtime.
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
MAX_TEXT = 2000
_INSPECTION_FIELDS = (
    "inspection_id",
    "result",
    "defects",
    "work_order_id",
    "lot_id",
    "inspected_at",
)
_NCR_FIELDS = ("ncr_id", "severity", "status", "product_id", "opened_at")
_8D_FIELDS = ("report_id", "status", "step", "due_at")
_PPAP_FIELDS = ("part_id", "level", "complete", "submitted_at", "approved_at")

_GET_INSPECTION = {
    "type": "object",
    "properties": {
        "inspection_id": {"type": "string", "minLength": 1, "maxLength": 128}
    },
    "required": ["inspection_id"],
    "additionalProperties": False,
}
_LIST_NCR = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "maxLength": 32},
        "severity": {"type": "string", "enum": ["critical", "major", "minor"]},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
    },
    "additionalProperties": False,
}
_GET_8D = {
    "type": "object",
    "properties": {"report_id": {"type": "string", "minLength": 1, "maxLength": 128}},
    "required": ["report_id"],
    "additionalProperties": False,
}
_GET_PPAP = {
    "type": "object",
    "properties": {"part_id": {"type": "string", "minLength": 1, "maxLength": 128}},
    "required": ["part_id"],
    "additionalProperties": False,
}


def _rows(payload: Any, *, what: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        rows = payload.get("items")
        if isinstance(rows, list):
            return [row for row in rows if isinstance(row, dict)]
    raise ConnectorError("UPSTREAM_INVALID_JSON", f"QMS {what} payload has no items")


def _bounded_text(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)[:MAX_TEXT]


def build_qms_connector(
    *,
    server_name: str = "qms",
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

    async def get_inspection(
        ctx: ConnectorContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        inspection_id = required_str(args, "inspection_id", max_length=128)
        response = await upstream.request(
            "GET",
            f"/api/v1/inspections/{quote_path(inspection_id)}",
            headers=headers(ctx),
        )
        data = response.json()
        if not isinstance(data, dict):
            raise ConnectorError(
                "UPSTREAM_INVALID_JSON", "QMS inspection is not an object"
            )
        return {**pick(data, _INSPECTION_FIELDS), "inspection_id": inspection_id}

    async def list_nonconformances(
        ctx: ConnectorContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        limit = bounded_int(
            args, "limit", default=DEFAULT_LIMIT, minimum=1, maximum=200
        )
        params: dict[str, Any] = {"limit": limit}
        status = optional_str(args, "status", max_length=32)
        severity = optional_str(args, "severity", max_length=16)
        if status:
            params["status"] = status
        if severity:
            params["severity"] = severity
        response = await upstream.request(
            "GET", "/api/v1/nonconformances", headers=headers(ctx), params=params
        )
        rows = _rows(response.json(), what="nonconformance")
        items = [pick(row, _NCR_FIELDS) for row in rows[:limit]]
        return {"items": items, "truncated": len(rows) > len(items)}

    async def get_8d(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
        report_id = required_str(args, "report_id", max_length=128)
        response = await upstream.request(
            "GET",
            f"/api/v1/8d/{quote_path(report_id)}",
            headers=headers(ctx),
        )
        data = response.json()
        if not isinstance(data, dict):
            raise ConnectorError("UPSTREAM_INVALID_JSON", "QMS 8D is not an object")
        return {
            "report": pick(data, _8D_FIELDS),
            "root_cause": _bounded_text(data.get("root_cause")),
            "corrective_action": _bounded_text(data.get("corrective_action")),
            "report_id": report_id,
        }

    async def get_ppap(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
        part_id = required_str(args, "part_id", max_length=128)
        response = await upstream.request(
            "GET",
            "/api/v1/ppap",
            headers=headers(ctx),
            params={"part_id": part_id},
        )
        data = response.json()
        if not isinstance(data, dict):
            raise ConnectorError("UPSTREAM_INVALID_JSON", "QMS PPAP is not an object")
        missing = data.get("missing")
        return {
            **pick(data, _PPAP_FIELDS),
            "missing": [str(item)[:128] for item in missing]
            if isinstance(missing, list)
            else [],
        }

    tools = (
        ToolSpec(
            "qms.get_inspection",
            "Read one QMS inspection result (read-only).",
            _GET_INSPECTION,
            get_inspection,
        ),
        ToolSpec(
            "qms.list_nonconformances",
            "List nonconformance reports filtered by status and severity "
            "(read-only).",
            _LIST_NCR,
            list_nonconformances,
        ),
        ToolSpec(
            "qms.get_8d",
            "Read one 8D report with bounded root-cause and corrective-action "
            "text (read-only).",
            _GET_8D,
            get_8d,
        ),
        ToolSpec(
            "qms.get_ppap",
            "Read PPAP completeness evidence for one part (read-only).",
            _GET_PPAP,
            get_ppap,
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


__all__ = ["build_qms_connector"]