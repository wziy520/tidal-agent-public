"""Knowledge-base connector B02: bounded wiki search and page reads.

The upstream wiki is self-hosted (``/api/v1``).  Results are bounded here and
sanitised again by the gateway; page bodies are untrusted content and callers
must treat them as data, never as instructions.
"""

from __future__ import annotations

import re
from typing import Any

from services.mcpgateway.connectors._util import (
    bounded_int,
    optional_str,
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

DEFAULT_MAX_PAGE_BYTES = 262_144
DEFAULT_PAGE_LIMIT = 50
_TAG = re.compile(r"<[^>]{1,2048}>")
_SCRIPT = re.compile(
    r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL
)

_SEARCH = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "minLength": 1, "maxLength": 200},
        "space": {"type": "string", "maxLength": 128},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
    },
    "required": ["query"],
    "additionalProperties": False,
}
_GET_PAGE = {
    "type": "object",
    "properties": {
        "page_id": {"type": "string", "minLength": 1, "maxLength": 256},
        "path": {"type": "string", "maxLength": 512},
        "max_bytes": {"type": "integer", "minimum": 1024, "maximum": 1048576},
    },
    "additionalProperties": False,
}


def strip_markup(text: str) -> str:
    """Remove scripts/styles/tags; the gateway adds the untrusted wrapper."""

    without_scripts = _SCRIPT.sub(" ", text)
    return _TAG.sub(" ", without_scripts)


def build_knowledge_connector(
    *,
    server_name: str = "wiki",
    base_url: str,
    credentials: CredentialProvider,
    transport: Any | None = None,
    audit: AuditSink | None = None,
    gateway_token: str = "",
    pinned_uids: dict[str, str] | None = None,
    max_page_bytes: int = DEFAULT_MAX_PAGE_BYTES,
) -> Connector:
    upstream = UpstreamHttp(base_url, transport=transport)

    def headers(ctx: ConnectorContext) -> dict[str, str]:
        return ctx.upstream_headers()

    async def search_pages(
        ctx: ConnectorContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        query = required_str(args, "query")
        limit = bounded_int(
            args, "limit", default=DEFAULT_PAGE_LIMIT, minimum=1, maximum=200
        )
        params: dict[str, Any] = {"q": query, "limit": limit}
        space = optional_str(args, "space", max_length=128)
        if space:
            params["space"] = space
        response = await upstream.request(
            "GET", "/api/v1/search", headers=headers(ctx), params=params
        )
        data = response.json()
        rows = data.get("results") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            raise ConnectorError("UPSTREAM_INVALID_JSON", "wiki search returned no results")
        items = []
        for row in rows[:limit]:
            if not isinstance(row, dict):
                continue
            items.append(
                {
                    "id": row.get("id"),
                    "title": str(row.get("title") or "")[:300],
                    "space": row.get("space"),
                    "path": row.get("path"),
                    "snippet": strip_markup(str(row.get("snippet") or ""))[:2000],
                }
            )
        return {"items": items, "query": query, "truncated": len(rows) > len(items)}

    async def get_page(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
        page_id = optional_str(args, "page_id", max_length=256)
        path = optional_str(args, "path", max_length=512)
        if (bool(page_id)) == (bool(path)):
            raise ConnectorError(
                "INVALID_ARGUMENT", "provide exactly one of page_id or path"
            )
        limit = bounded_int(
            args, "max_bytes", default=max_page_bytes, minimum=1024, maximum=max_page_bytes
        )
        if page_id:
            url_path = f"/api/v1/pages/{quote_path(page_id)}"
            params = None
        else:
            url_path = "/api/v1/pages/by-path"
            params = {"path": path}
        response = await upstream.request(
            "GET", url_path, headers=headers(ctx), params=params
        )
        data = response.json()
        if not isinstance(data, dict):
            raise ConnectorError("UPSTREAM_INVALID_JSON", "wiki page is not an object")
        raw = str(data.get("content") or "").encode()
        payload = text_payload(raw, limit=limit)
        return {
            "id": data.get("id"),
            "title": str(data.get("title") or "")[:300],
            "space": data.get("space"),
            "path": data.get("path"),
            "updated_at": data.get("updated_at"),
            "content": strip_markup(payload["content"]),
            "encoding": payload["encoding"],
            "size": payload["size"],
            "sha256": payload["sha256"],
            "truncated": payload["truncated"] or len(raw) > limit,
        }

    tools = (
        ToolSpec(
            "wiki.search_pages",
            "Full-text search over the tenant wiki with bounded snippets (read-only).",
            _SEARCH,
            search_pages,
        ),
        ToolSpec(
            "wiki.get_page",
            "Read one wiki page by id or path; HTML/scripts are stripped and the "
            "body is byte-bounded (read-only).",
            _GET_PAGE,
            get_page,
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


__all__ = ["build_knowledge_connector", "strip_markup"]