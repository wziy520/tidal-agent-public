"""Result delivery: upstream result -> sanitised JSON-RPC success or SSE."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from services.mcpgateway.call_audit import CallAuditor
from services.mcpgateway.errors import UPSTREAM_UNAVAILABLE, JsonRpcError, success
from services.mcpgateway.outcomes import GatewayOutcome
from services.mcpgateway.proxy import ProxyResult
from services.mcpgateway.sanitize import (
    redact_document,
    sanitize_result,
    sanitize_text,
    wrap_untrusted_text,
)
from services.mcpgateway.schemas import McpServer

DenyFn = Callable[[str], Awaitable[None]]

_FRAME_SEPARATORS = (b"\n\n", b"\r\n\r\n")


@dataclass(frozen=True)
class _SseMeta:
    redactions: int = 0
    redaction_types: tuple[str, ...] = ()
    suspicious_patterns: int = 0
    truncated: bool = False

    def merge(self, other: _SseMeta) -> _SseMeta:
        return _SseMeta(
            redactions=self.redactions + other.redactions,
            redaction_types=tuple(
                sorted(set(self.redaction_types) | set(other.redaction_types))
            ),
            suspicious_patterns=self.suspicious_patterns + other.suspicious_patterns,
            truncated=self.truncated or other.truncated,
        )


def _meta_of(meta: dict[str, Any]) -> _SseMeta:
    return _SseMeta(
        redactions=int(meta.get("redactions", 0)),
        redaction_types=tuple(meta.get("redaction_types") or ()),
        suspicious_patterns=int(meta.get("suspicious_patterns", 0)),
        truncated=bool(meta.get("truncated", False)),
    )


def _next_boundary(buffer: bytes) -> tuple[int, int] | None:
    found = [
        (buffer.find(separator), len(separator))
        for separator in _FRAME_SEPARATORS
        if buffer.find(separator) >= 0
    ]
    return min(found, key=lambda item: item[0]) if found else None


class ResultDelivery:
    def __init__(self, settings, auditor: CallAuditor, metrics=None) -> None:  # noqa: ANN001
        self._settings = settings
        self._auditor = auditor
        self._metrics = metrics

    async def deliver(
        self,
        *,
        principal,
        server: McpServer,
        tool_name: str,
        tool_uid: str,
        ahash: str,
        request_id: str | int | None,
        trace_id: str,
        proxy_result: ProxyResult,
        latency_ms: int,
        deny: DenyFn,
    ) -> GatewayOutcome:
        policy_version = f"{server.version}:{tool_uid[:16]}"
        if proxy_result.stream is not None:
            # Fail-closed start record: the audit entry exists *before* the
            # first byte is handed to StreamingResponse, so a client that
            # disconnects immediately can never produce an unaudited call.
            await self._audit(
                principal, server, tool_name, tool_uid, ahash, trace_id,
                policy_version, proxy_result.status, latency_ms, 0,
                {"phase": "started"}, phase="started",
            )
            stream = self._sanitized_sse(
                principal=principal,
                server=server,
                tool_name=tool_name,
                tool_uid=tool_uid,
                ahash=ahash,
                trace_id=trace_id,
                policy_version=policy_version,
                upstream_status=proxy_result.status,
                latency_ms=latency_ms,
                source=proxy_result.stream,
            )
            return GatewayOutcome(
                headers={"content-type": "text/event-stream; charset=utf-8"},
                stream=stream,
            )
        body = proxy_result.body or {}
        upstream_result = body.get("result")
        if "error" in body or not isinstance(upstream_result, dict):
            await deny("upstream_error")
            raise JsonRpcError(UPSTREAM_UNAVAILABLE, "upstream returned an error")
        sanitized, meta, size = self.sanitize(server, tool_name, tool_uid, upstream_result)
        if meta.get("truncated") and self._metrics is not None:
            self._metrics.result_truncated(server.name)
        await self._audit(
            principal, server, tool_name, tool_uid, ahash, trace_id,
            policy_version, proxy_result.status, latency_ms, size, meta,
        )
        return GatewayOutcome(body=success(request_id, sanitized))

    def sanitize(
        self, server: McpServer, tool_name: str, tool_uid: str, result: dict
    ) -> tuple[dict[str, Any], dict[str, Any], int]:
        sanitized = sanitize_result(
            result,
            server=server.name,
            tool=tool_name,
            tool_uid=tool_uid,
            max_bytes=server.max_result_bytes,
            max_chars=self._settings.max_result_chars,
        )
        meta = sanitized["_meta"]["tidal"]
        size = len(
            json.dumps(sanitized, ensure_ascii=False, separators=(",", ":")).encode()
        )
        return sanitized, meta, size

    async def _sanitized_sse(
        self,
        *,
        principal,
        server: McpServer,
        tool_name: str,
        tool_uid: str,
        ahash: str,
        trace_id: str,
        policy_version: str,
        upstream_status: int,
        latency_ms: int,
        source: AsyncIterator[bytes],
    ) -> AsyncIterator[bytes]:
        """Relay SSE frames after sanitising each JSON-RPC ``result`` payload."""

        buffer = b""
        total = 0
        meta = _SseMeta()
        completed = False
        try:
            async for chunk in source:
                buffer += chunk
                while (boundary := _next_boundary(buffer)) is not None:
                    index, length = boundary
                    frame = buffer[:index]
                    separator = buffer[index : index + length]
                    buffer = buffer[index + length :]
                    transformed, frame_meta = self._sanitize_sse_frame(
                        server, tool_name, tool_uid, frame
                    )
                    meta = meta.merge(frame_meta)
                    total += len(transformed) + len(separator)
                    yield transformed + separator
            if buffer:
                transformed, frame_meta = self._sanitize_sse_frame(
                    server, tool_name, tool_uid, buffer
                )
                meta = meta.merge(frame_meta)
                total += len(transformed)
                yield transformed
            completed = True
        finally:
            # Runs on normal completion, GeneratorExit (client disconnect) and
            # upstream failure.  A supplementary record is best effort because
            # the start record above already established the audit trail.
            if meta.truncated and self._metrics is not None:
                self._metrics.result_truncated(server.name)
            phase = "completed" if completed else "interrupted"
            try:
                await self._audit(
                    principal,
                    server,
                    tool_name,
                    tool_uid,
                    ahash,
                    trace_id,
                    policy_version,
                    upstream_status,
                    latency_ms,
                    total,
                    {
                        "redactions": meta.redactions,
                        "redaction_types": list(meta.redaction_types),
                        "suspicious_patterns": meta.suspicious_patterns,
                        "truncated": meta.truncated,
                        "phase": phase,
                    },
                    phase=phase,
                )
            except Exception:  # noqa: BLE001 - stream already started
                report = getattr(self._metrics, "audit_failure", None)
                if report is not None:
                    report(server.name)

    def _sanitize_sse_frame(
        self, server: McpServer, tool_name: str, tool_uid: str, frame: bytes
    ) -> tuple[bytes, _SseMeta]:
        lines = frame.split(b"\n")
        output: list[bytes] = []
        meta = _SseMeta()
        index = 0
        while index < len(lines):
            line = lines[index]
            core = line[:-1] if line.endswith(b"\r") else line
            if not core.startswith(b"data:"):
                output.append(line)
                index += 1
                continue
            payload_lines: list[bytes] = []
            while index < len(lines):
                line = lines[index]
                core = line[:-1] if line.endswith(b"\r") else line
                if not core.startswith(b"data:"):
                    break
                payload_lines.append(core[5:].lstrip(b" "))
                index += 1
            body, frame_meta = self._sanitize_sse_payload(
                server, tool_name, tool_uid, b"\n".join(payload_lines)
            )
            output.append(b"data: " + body)
            meta = meta.merge(frame_meta)
        return b"\n".join(output), meta

    def _sanitize_sse_payload(
        self, server: McpServer, tool_name: str, tool_uid: str, raw: bytes
    ) -> tuple[bytes, _SseMeta]:
        """Sanitise one ``data:`` payload; never pass raw bytes through.

        Expected shape (``{"result": {...}}``) gets the full result
        sanitiser.  Anything else is still untrusted: non-dict results and
        non-JSON payloads are text-redacted and wrapped as an error result,
        while envelopes without ``result`` (JSON-RPC notifications/errors)
        have every string redacted recursively.
        """

        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return self._fallback_frame(
                server, tool_name, tool_uid, raw.decode("utf-8", errors="replace")
            )
        if not isinstance(payload, dict):
            return self._fallback_frame(server, tool_name, tool_uid, json.dumps(payload))
        if isinstance(payload.get("result"), dict):
            sanitized, meta, _size = self.sanitize(
                server, tool_name, tool_uid, payload["result"]
            )
            envelope = {**payload, "result": sanitized}
            encoded = json.dumps(
                envelope, ensure_ascii=False, separators=(",", ":")
            ).encode()
            return encoded, _meta_of(meta)
        if "result" in payload:
            try:
                rendered = json.dumps(
                    payload["result"], ensure_ascii=False, default=str
                )
            except (TypeError, ValueError):
                rendered = str(payload["result"])
            return self._fallback_frame(server, tool_name, tool_uid, rendered)
        redacted, stats = redact_document(payload)
        encoded = json.dumps(
            redacted, ensure_ascii=False, separators=(",", ":")
        ).encode()
        return encoded, _meta_of(
            {
                "redactions": stats.redactions,
                "redaction_types": list(stats.redaction_types),
                "suspicious_patterns": stats.suspicious_patterns,
                "truncated": False,
            }
        )

    def _fallback_frame(
        self, server: McpServer, tool_name: str, tool_uid: str, text: str
    ) -> tuple[bytes, _SseMeta]:
        cleaned, stats = sanitize_text(text)
        wrapped = wrap_untrusted_text(
            cleaned, server=server.name, tool=tool_name, tool_uid=tool_uid
        )
        document = {
            "result": {
                "content": [{"type": "text", "text": wrapped}],
                "isError": True,
                "_meta": {
                    "tidal": {
                        "untrusted": True,
                        "redactions": stats.redactions,
                        "redaction_types": list(stats.redaction_types),
                        "suspicious_patterns": stats.suspicious_patterns + 1,
                        "truncated": False,
                    }
                },
            }
        }
        encoded = json.dumps(
            document, ensure_ascii=False, separators=(",", ":")
        ).encode()
        return encoded, _SseMeta(
            redactions=stats.redactions,
            redaction_types=stats.redaction_types,
            suspicious_patterns=stats.suspicious_patterns + 1,
        )

    async def _audit(
        self,
        principal,
        server: McpServer,
        tool_name: str,
        tool_uid: str,
        ahash: str,
        trace_id: str,
        policy_version: str,
        upstream_status: int,
        latency_ms: int,
        result_bytes: int,
        meta: dict,
        *,
        phase: str = "",
    ) -> None:
        await self._auditor.allowed(
            principal=principal,
            server_name=server.name,
            tool_name=tool_name,
            tool_uid=tool_uid,
            args_hash=ahash,
            trace_id=trace_id,
            policy_version=policy_version,
            upstream_status=upstream_status,
            latency_ms=latency_ms,
            result_bytes=result_bytes,
            meta=meta,
            phase=phase,
        )