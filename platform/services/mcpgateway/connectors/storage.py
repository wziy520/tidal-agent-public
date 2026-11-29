"""Storage connectors B13 (tenant object store) and B14 (user file space).

Keys are forced under a server-derived prefix: ``tenants/{tenant}/tasks/{task}``
for artifacts and ``tenants/{tenant}/users/{uid}`` for the personal file space.
Task parameters can add a relative suffix but can never escape or override the
prefix, and ``..``/absolute paths are rejected before any network call.
"""

from __future__ import annotations

import base64
import binascii
import re
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import quote

from services.mcpgateway.connectors._util import (
    bounded_int,
    digest_text,
    optional_str,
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

DEFAULT_PUT_BYTES = 1_048_576
DEFAULT_GET_BYTES = 1_048_576
DEFAULT_LIMIT = 50
_IDENTITY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}$")

_PREFIX = {
    "type": "object",
    "properties": {
        "prefix": {"type": "string", "maxLength": 512},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
    },
    "additionalProperties": False,
}
_GET = {
    "type": "object",
    "properties": {
        "key": {"type": "string", "minLength": 1, "maxLength": 512},
        "max_bytes": {"type": "integer", "minimum": 1024, "maximum": 16777216},
    },
    "required": ["key"],
    "additionalProperties": False,
}
_PUT = {
    "type": "object",
    "properties": {
        "key": {"type": "string", "minLength": 1, "maxLength": 512},
        "content": {"type": "string", "maxLength": 2_100_000},
        "encoding": {"type": "string", "enum": ["utf-8", "base64"]},
        "content_type": {"type": "string", "maxLength": 128},
        "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128},
    },
    "required": ["key", "content", "idempotency_key"],
    "additionalProperties": False,
}


def _normalise_key(prefix: str, raw: str) -> str:
    key = raw.strip()
    if not key or len(key) > 512:
        raise ConnectorError("INVALID_ARGUMENT", "key is not valid")
    if key.startswith("/") or "\\" in key:
        raise ConnectorError("INVALID_ARGUMENT", "absolute keys are not allowed")
    if ".." in key.split("/"):
        raise ConnectorError("INVALID_ARGUMENT", "path traversal is not allowed")
    base = prefix.strip("/")
    candidate = key if key.startswith(base + "/") else f"{base}/{key.strip('/')}"
    if not candidate.startswith(base + "/"):
        raise ConnectorError("INVALID_ARGUMENT", "key escapes the mandatory prefix")
    return candidate


def _decode_content(content: str, encoding: str) -> bytes:
    if encoding == "base64":
        try:
            return base64.b64decode(content, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ConnectorError("INVALID_ARGUMENT", "content is not valid base64") from exc
    return content.encode("utf-8")


def _parse_listing(body: bytes) -> list[dict[str, Any]]:
    text = body.decode("utf-8", errors="replace")
    if not text.strip():
        return []
    try:
        import json

        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        rows = data.get("contents") or data.get("Contents") or []
        return [
            {
                "key": str(row.get("key") or row.get("Key") or ""),
                "size": int(row.get("size") or row.get("Size") or 0),
                "last_modified": row.get("last_modified") or row.get("LastModified"),
            }
            for row in rows
            if isinstance(row, dict)
        ]
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ConnectorError("UPSTREAM_INVALID_JSON", "listing is not JSON or XML") from exc
    rows = []
    for item in root.iter():
        if item.tag.rsplit("}", 1)[-1] != "Contents":
            continue
        fields: dict[str, str] = {}
        for child in item:
            fields[child.tag.rsplit("}", 1)[-1]] = child.text or ""
        rows.append(
            {
                "key": fields.get("Key", ""),
                "size": int(fields.get("Size") or 0),
                "last_modified": fields.get("LastModified"),
            }
        )
    return rows


def build_storage_connector(
    *,
    server_name: str = "object-store",
    base_url: str,
    credentials: CredentialProvider,
    bucket: str = "tidal-artifacts",
    object_prefix: str = "tenants/{tenant}/tasks/{task}",
    file_prefix: str = "tenants/{tenant}/users/{uid}",
    transport: Any | None = None,
    audit: AuditSink | None = None,
    gateway_token: str = "",
    pinned_uids: dict[str, str] | None = None,
    max_put_bytes: int = DEFAULT_PUT_BYTES,
) -> Connector:
    if not bucket or "/" in bucket:
        raise ConnectorError("INVALID_CONFIG", "bucket must be a simple name")
    upstream = UpstreamHttp(base_url, transport=transport)

    def _prefix(template: str, ctx: ConnectorContext) -> str:
        if not ctx.tenant_id:
            raise ConnectorError("IDENTITY_REQUIRED", "tenant identity is missing")
        for name, value in (
            ("tenant", ctx.tenant_id),
            ("task", ctx.task_id),
            ("uid", ctx.uid),
        ):
            if value and not _IDENTITY.fullmatch(value):
                raise ConnectorError(
                    "INVALID_IDENTITY", f"{name} identity is not a safe path segment"
                )
        values = {"tenant": ctx.tenant_id, "task": ctx.task_id, "uid": ctx.uid}
        if "{task}" in template and not ctx.task_id:
            raise ConnectorError("IDENTITY_REQUIRED", "task identity is missing")
        if "{uid}" in template and not ctx.uid:
            raise ConnectorError("IDENTITY_REQUIRED", "user identity is missing")
        return template.format(**values)

    def _headers(ctx: ConnectorContext, *, content_type: str = "") -> dict[str, str]:
        headers = ctx.upstream_headers()
        if content_type:
            headers["content-type"] = content_type
        return headers

    def _make_list(template: str, tool_prefix: str):  # noqa: ANN202
        async def list_objects(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
            limit = bounded_int(args, "limit", default=DEFAULT_LIMIT, minimum=1, maximum=200)
            suffix = optional_str(args, "prefix", max_length=512).strip("/")
            prefix = _prefix(template, ctx)
            if suffix:
                if ".." in suffix.split("/") or suffix.startswith("/"):
                    raise ConnectorError("INVALID_ARGUMENT", "prefix is not allowed")
                prefix = f"{prefix}/{suffix}"
            response = await upstream.request(
                "GET",
                f"/{quote(bucket, safe='')}",
                headers=_headers(ctx),
                params={"list-type": "2", "prefix": prefix, "max-keys": limit},
            )
            rows = _parse_listing(response.content)
            return {
                "prefix": prefix,
                "items": rows[:limit],
                "truncated": len(rows) >= limit,
            }

        return list_objects

    def _make_get(template: str, tool_prefix: str):  # noqa: ANN202
        async def get_object(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
            key = _normalise_key(_prefix(template, ctx), required_str(args, "key"))
            limit = bounded_int(
                args, "max_bytes", default=DEFAULT_GET_BYTES, minimum=1024, maximum=16_777_216
            )
            response = await upstream.request(
                "GET",
                f"/{quote(bucket, safe='')}/{quote(key, safe='/')}",
                headers=_headers(ctx),
                max_bytes=limit + 1,
            )
            payload = text_payload(
                response.content, limit=limit, total_size=response.total_bytes
            )
            return {
                "bucket": bucket,
                "key": key,
                "uri": f"s3://{bucket}/{key}",
                **payload,
            }

        return get_object

    def _make_put(template: str, tool_prefix: str):  # noqa: ANN202
        async def put_object(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
            key = _normalise_key(_prefix(template, ctx), required_str(args, "key"))
            raw_content = args.get("content")
            if not isinstance(raw_content, str):
                raise ConnectorError("INVALID_ARGUMENT", "content must be a string")
            if len(raw_content) > 2_100_000:
                raise ConnectorError("INVALID_ARGUMENT", "content exceeds the size limit")
            content = _decode_content(
                raw_content, optional_str(args, "encoding", default="utf-8")
            )
            if len(content) > max_put_bytes:
                raise ConnectorError(
                    "RESULT_TOO_LARGE", f"content exceeds {max_put_bytes} bytes"
                )
            content_type = optional_str(args, "content_type", default="application/octet-stream")
            response = await upstream.request(
                "PUT",
                f"/{quote(bucket, safe='')}/{quote(key, safe='/')}",
                headers=_headers(ctx, content_type=content_type),
                content=content,
            )
            return {
                "bucket": bucket,
                "key": key,
                "uri": f"s3://{bucket}/{key}",
                "size": len(content),
                "sha256": digest_text(content),
                "etag": response.content.decode("utf-8", errors="replace")[:128] or None,
            }

        return put_object

    object_list = _make_list(object_prefix, "storage")
    object_get = _make_get(object_prefix, "storage")
    object_put = _make_put(object_prefix, "storage")
    file_list = _make_list(file_prefix, "files")
    file_get = _make_get(file_prefix, "files")
    file_put = _make_put(file_prefix, "files")

    tools = (
        ToolSpec(
            "storage.list_objects",
            "List artifact objects under the mandatory tenant/task prefix (read-only).",
            _PREFIX,
            object_list,
        ),
        ToolSpec(
            "storage.get_object",
            "Read one artifact object; result is byte-bounded (read-only).",
            _GET,
            object_get,
        ),
        ToolSpec(
            "storage.put_object",
            "Write one artifact object under the tenant/task prefix (L2; approval "
            "token and idempotency key required).",
            _PUT,
            object_put,
            level="L2",
            annotations={"readOnlyHint": False},
        ),
        ToolSpec(
            "files.list_files",
            "List files under the caller's personal file-space prefix (read-only).",
            _PREFIX,
            file_list,
        ),
        ToolSpec(
            "files.get_file",
            "Read one personal-space file; result is byte-bounded (read-only).",
            _GET,
            file_get,
        ),
        ToolSpec(
            "files.put_file",
            "Write one personal-space file under the caller prefix (L2; approval "
            "token and idempotency key required).",
            _PUT,
            file_put,
            level="L2",
            annotations={"readOnlyHint": False},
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


__all__ = ["build_storage_connector"]