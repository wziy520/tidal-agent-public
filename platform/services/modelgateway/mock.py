"""Deterministic mock upstream for development, tests and demos.

No socket is opened.  Identical requests always produce identical bytes; fault
behaviors let tests exercise failover, breakers and stream interruption.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any

import httpx

from services.modelgateway.metering import estimate_tokens
from services.modelgateway.routing import MODEL_CREATED_TS

MOCK_TEXT_TEMPLATE = "[mock:{digest}] deterministic response"
CHUNK_CHARS = 8


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    ).encode()


def request_digest(payload: dict[str, Any]) -> str:
    material = {
        "model": payload.get("model"),
        "messages": payload.get("messages", []),
        "tools": payload.get("tools"),
    }
    return hashlib.sha256(canonical_json(material)).hexdigest()


def mock_text(digest: str) -> str:
    return MOCK_TEXT_TEMPLATE.format(digest=digest[:12])


def _usage(payload: dict[str, Any], text: str) -> dict[str, int]:
    prompt = estimate_tokens(
        json.dumps(payload.get("messages", []), sort_keys=True, ensure_ascii=False)
    )
    completion = estimate_tokens(text)
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }


def _completion_body(payload: dict[str, Any], digest: str) -> dict[str, Any]:
    text = mock_text(digest)
    return {
        "id": f"chatcmpl-mock-{digest[:16]}",
        "object": "chat.completion",
        "created": MODEL_CREATED_TS,
        "model": payload.get("model", ""),
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": _usage(payload, text),
    }


def stream_events(payload: dict[str, Any], digest: str) -> list[bytes]:
    """Build the deterministic SSE event sequence (each item is raw bytes)."""

    text = mock_text(digest)
    base = {
        "id": f"chatcmpl-mock-{digest[:16]}",
        "object": "chat.completion.chunk",
        "created": MODEL_CREATED_TS,
        "model": payload.get("model", ""),
    }

    def event(delta: dict[str, Any], finish: str | None = None) -> bytes:
        body = {
            **base,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        return f"data: {json.dumps(body, ensure_ascii=False)}\n\n".encode()

    events = [event({"role": "assistant"})]
    pieces = [text[i : i + CHUNK_CHARS] for i in range(0, len(text), CHUNK_CHARS)]
    events.extend(event({"content": piece}) for piece in pieces)
    events.append(event({}, "stop"))
    usage_body = {**base, "choices": [], "usage": _usage(payload, text)}
    events.append(f"data: {json.dumps(usage_body)}\n\n".encode())
    events.append(b"data: [DONE]\n\n")
    return events


class _MockStream(httpx.AsyncByteStream):
    def __init__(
        self,
        events: list[bytes],
        *,
        sleep,
        latency_ms: int,
        abort: bool,
    ) -> None:
        self._events = events
        self._sleep = sleep
        self._latency_s = latency_ms / 1000.0
        self._abort = abort
        self.closed = False

    async def __aiter__(self):
        for index, event in enumerate(self._events):
            if index > 0 and self._latency_s > 0:
                await self._sleep(self._latency_s)
            if self._abort and index == 2:
                raise httpx.RemoteProtocolError("mock stream aborted")
            yield event

    async def aclose(self) -> None:
        self.closed = True


class MockUpstream:
    def __init__(self, *, latency_ms: int = 0, sleep=asyncio.sleep) -> None:
        self._latency_ms = latency_ms
        self._sleep = sleep

    async def complete(self, payload: dict[str, Any], behavior: str = "ok") -> httpx.Response:
        fault = self._fault_response(behavior)
        if fault is not None:
            return fault
        digest = request_digest(payload)
        return httpx.Response(
            200,
            json=_completion_body(payload, digest),
            headers={"content-type": "application/json"},
        )

    async def stream(self, payload: dict[str, Any], behavior: str = "ok") -> httpx.Response:
        fault = self._fault_response(behavior)
        if fault is not None:
            return fault
        digest = request_digest(payload)
        stream = _MockStream(
            stream_events(payload, digest),
            sleep=self._sleep,
            latency_ms=self._latency_ms,
            abort=behavior == "stream_abort",
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream; charset=utf-8"},
            stream=stream,
        )

    @staticmethod
    def _fault_response(behavior: str) -> httpx.Response | None:
        if behavior == "timeout":
            raise httpx.ReadTimeout("mock upstream timeout")
        if behavior == "fail_5xx":
            return httpx.Response(
                503,
                json={
                    "error": {
                        "message": "mock upstream failure",
                        "type": "upstream_error",
                        "code": "mock_failure",
                    }
                },
            )
        if behavior == "rate_limit":
            return httpx.Response(
                429,
                json={
                    "error": {
                        "message": "mock upstream rate limit",
                        "type": "rate_limit_error",
                        "code": "mock_rate_limit",
                    }
                },
            )
        return None