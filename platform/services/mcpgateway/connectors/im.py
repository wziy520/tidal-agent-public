"""IM connectors B06 (WeCom) and B07 (Feishu): notify the owner only.

There is deliberately no group-chat read or broadcast tool.  ``send_message``
requires the receiver to equal the authenticated owner (from the gateway's
server-side identity header), so a poisoned task cannot message arbitrary
employees.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from services.mcpgateway.connectors._util import (
    optional_str,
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

MAX_MESSAGE_CHARS = 4000

_SEND = {
    "type": "object",
    "properties": {
        "uid": {"type": "string", "minLength": 1, "maxLength": 128},
        "text": {"type": "string", "maxLength": MAX_MESSAGE_CHARS},
        "template_id": {"type": "string", "maxLength": 128},
        "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128},
    },
    "required": ["uid", "idempotency_key"],
    "additionalProperties": False,
}
_CONTACT = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}


def _message_text(
    args: dict[str, Any], templates: Mapping[str, str]
) -> str:
    template_id = optional_str(args, "template_id", max_length=128)
    text = optional_str(args, "text", max_length=MAX_MESSAGE_CHARS)
    if template_id:
        template = templates.get(template_id)
        if template is None:
            raise ConnectorError(
                "TEMPLATE_DENIED", f"template {template_id!r} is not allowlisted"
            )
        return template
    if not text.strip():
        raise ConnectorError("INVALID_ARGUMENT", "text or an allowlisted template is required")
    return text


def build_im_connector(
    *,
    server_name: str = "wecom",
    provider: str = "wecom",
    base_url: str,
    credentials: CredentialProvider,
    agent_id: str = "",
    templates: Mapping[str, str] | None = None,
    transport: Any | None = None,
    audit: AuditSink | None = None,
    gateway_token: str = "",
    pinned_uids: dict[str, str] | None = None,
) -> Connector:
    upstream = UpstreamHttp(base_url, transport=transport)
    template_map = dict(templates or {})

    async def send_message(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
        receiver = required_str(args, "uid", max_length=128)
        if not ctx.uid:
            raise ConnectorError("IDENTITY_REQUIRED", "owner identity is missing")
        if receiver != ctx.uid:
            raise ConnectorError(
                "RECEIVER_DENIED", "messages may only be sent to the task owner"
            )
        text = _message_text(args, template_map)
        headers = ctx.upstream_headers()
        access_token = headers.pop("access_token", "") or headers.pop(
            "x-access-token", ""
        )
        if provider == "feishu":
            body = {
                "receive_id": receiver,
                "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            }
            response = await upstream.request(
                "POST",
                "/open-apis/im/v1/messages",
                headers={**headers, "content-type": "application/json"},
                params={"receive_id_type": "open_id"},
                json_body=body,
            )
        else:
            body = {
                "touser": receiver,
                "msgtype": "text",
                "text": {"content": text},
            }
            if agent_id:
                body["agentid"] = agent_id
            params = {"access_token": access_token} if access_token else None
            response = await upstream.request(
                "POST",
                "/cgi-bin/message/send",
                headers={**headers, "content-type": "application/json"},
                params=params,
                json_body=body,
            )
        data: Any
        try:
            data = response.json()
        except Exception:  # noqa: BLE001 - providers differ; keep the status only
            data = {}
        message_id = None
        if isinstance(data, dict):
            message_id = data.get("message_id") or data.get("msgid")
            nested = data.get("data")
            if message_id is None and isinstance(nested, dict):
                message_id = nested.get("message_id")
        return {
            "receiver": receiver,
            "provider": provider,
            "message_id": message_id,
            "status": response.status,
            "sent": True,
        }

    async def get_contact(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
        if not ctx.uid:
            raise ConnectorError("IDENTITY_REQUIRED", "owner identity is missing")
        return {
            "uid": ctx.uid,
            "tenant_id": ctx.tenant_id,
            "provider": provider,
        }

    tools = (
        ToolSpec(
            "im.send_message",
            "Send a short text notification to the task owner only (L2; approval "
            "token and idempotency key required).",
            _SEND,
            send_message,
            level="L2",
            annotations={"readOnlyHint": False},
        ),
        ToolSpec(
            "im.get_contact",
            "Return the authenticated caller's own contact binding (read-only).",
            _CONTACT,
            get_contact,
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


__all__ = ["MAX_MESSAGE_CHARS", "build_im_connector"]