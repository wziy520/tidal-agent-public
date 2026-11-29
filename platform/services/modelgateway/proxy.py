"""Failover/retry execution for non-stream and pre-first-byte streaming.

Retry policy (spec 1.4): transport errors and 408/429/5xx are retryable before
anything reaches the client; parameter/auth 4xx are final.  Once an SSE stream
has been handed to the caller this module is never asked to retry.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from services.modelgateway.circuit import RETRYABLE_STATUSES
from services.modelgateway.errors import (
    OpenAIError,
    no_healthy_endpoint,
    upstream_timeout,
    upstream_unavailable,
)
from services.modelgateway.mock import MockUpstream
from services.modelgateway.schemas import EndpointConfig
from services.modelgateway.upstream import StreamSession, UpstreamClient


@dataclass(frozen=True)
class CompletionResult:
    endpoint: EndpointConfig
    body: dict[str, Any]
    latency_s: float


def build_attempt_plan(
    ordered: Sequence[EndpointConfig], max_attempts: int
) -> tuple[EndpointConfig, ...]:
    """Build an interleaved attempt plan under a *global* attempt budget.

    Round 0 visits every endpoint once; later rounds add one retry per
    endpoint, never exceeding that endpoint's own ``max_attempts``.  The
    global ``max_attempts`` truncates the result, so with a two-endpoint
    deployment and the default budget of 2 no retry is scheduled (failover is
    preferred); a larger budget makes same-endpoint retries reachable instead
    of silently discarding ``EndpointConfig.max_attempts``.
    """

    if max_attempts <= 0 or not ordered:
        return ()
    plan: list[EndpointConfig] = []
    rounds = max((endpoint.max_attempts for endpoint in ordered), default=0) + 1
    for round_index in range(rounds):
        for endpoint in ordered:
            if round_index > endpoint.max_attempts:
                continue
            plan.append(endpoint)
            if len(plan) >= max_attempts:
                return tuple(plan)
    return tuple(plan)


class ProxyExecutor:
    def __init__(
        self,
        settings,
        upstream: UpstreamClient,
        mock: MockUpstream,
        breakers,
        metrics,
        *,
        sleep=asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        rng=None,
    ) -> None:
        self._settings = settings
        self._upstream = upstream
        self._mock = mock
        self._breakers = breakers
        self._metrics = metrics
        self._sleep = sleep
        self._monotonic = monotonic
        self._rng = rng
        self._semaphores: dict[str, asyncio.Semaphore] = {}

    def _semaphore(self, name: str) -> asyncio.Semaphore:
        """Per-endpoint concurrency guard (spec 1.3.2 #5)."""

        limit = int(getattr(self._settings, "per_endpoint_concurrency", 0) or 0)
        if limit <= 0:
            limit = 1
        semaphore = self._semaphores.get(name)
        if semaphore is None:
            semaphore = asyncio.Semaphore(limit)
            self._semaphores[name] = semaphore
        return semaphore

    # --- non-stream --------------------------------------------------------
    async def complete(
        self,
        plan: Sequence[EndpointConfig],
        payload: dict[str, Any],
        headers_for: Callable[[EndpointConfig], dict[str, str]],
    ) -> CompletionResult:
        deadline = self._monotonic() + self._settings.total_timeout_s
        last: tuple[str, int | None, dict[str, Any] | None] | None = None
        for index, endpoint in enumerate(plan):
            if self._monotonic() >= deadline:
                raise upstream_timeout()
            if not self._breakers.allow(endpoint.name):
                continue
            started = self._monotonic()
            semaphore = self._semaphore(endpoint.name)
            await semaphore.acquire()
            try:
                try:
                    response = await asyncio.wait_for(
                        self._dispatch_post(endpoint, payload, headers_for(endpoint)),
                        timeout=max(0.001, deadline - self._monotonic()),
                    )
                except (TimeoutError, httpx.TimeoutException):
                    self._breakers.record_failure(endpoint.name)
                    last = ("timeout", None, None)
                    continue
                except httpx.TransportError:
                    self._breakers.record_failure(endpoint.name)
                    last = ("transport", None, None)
                    continue
                except asyncio.CancelledError:
                    self._breakers.release_probe(endpoint.name)
                    raise
                except Exception:
                    self._breakers.release_probe(endpoint.name)
                    raise
                latency = self._monotonic() - started
                if response.status_code >= 400:
                    error = await _status_error(response)
                    last = ("status", response.status_code, error.usage)
                    if not self._handle_failure(endpoint, response.status_code):
                        raise error
                    if index + 1 < len(plan) and await self._backoff(
                        index, response.status_code, deadline, endpoint.name
                    ):
                        continue
                    raise error
                body = _json_body(response)
                self._breakers.record_success(endpoint.name)
                return CompletionResult(endpoint, body, latency)
            finally:
                semaphore.release()
        raise _exhausted_error(last)

    # --- streaming (pre-first-byte only) ------------------------------------
    async def open_stream(
        self,
        plan: Sequence[EndpointConfig],
        payload: dict[str, Any],
        headers_for: Callable[[EndpointConfig], dict[str, str]],
    ) -> StreamSession:
        deadline = self._monotonic() + self._settings.total_timeout_s
        last: tuple[str, int | None, dict[str, Any] | None] | None = None
        for index, endpoint in enumerate(plan):
            if self._monotonic() >= deadline:
                raise upstream_timeout()
            if not self._breakers.allow(endpoint.name):
                continue
            started = self._monotonic()
            semaphore = self._semaphore(endpoint.name)
            await semaphore.acquire()
            try:
                try:
                    session = await self._dispatch_stream(
                        endpoint, payload, headers_for(endpoint), deadline
                    )
                except (TimeoutError, httpx.TimeoutException):
                    self._breakers.record_failure(endpoint.name)
                    last = ("timeout", None, None)
                    continue
                except httpx.TransportError:
                    self._breakers.record_failure(endpoint.name)
                    last = ("transport", None, None)
                    continue
                except asyncio.CancelledError:
                    self._breakers.release_probe(endpoint.name)
                    raise
                except Exception:
                    self._breakers.release_probe(endpoint.name)
                    raise
                latency = self._monotonic() - started
                if session.response.status_code >= 400:
                    status = session.response.status_code
                    # Build the OpenAI-compatible error while the response is
                    # still open: after aclose() httpx raises ResponseNotRead
                    # from .json() and the client would see a FastAPI 500.
                    error = await _status_error(session.response)
                    await session.aclose()
                    last = ("status", status, error.usage)
                    if not self._handle_failure(endpoint, status):
                        raise error
                    if index + 1 < len(plan) and await self._backoff(
                        index, status, deadline, endpoint.name
                    ):
                        continue
                    raise error
                self._breakers.record_success(endpoint.name)
            except BaseException:
                semaphore.release()
                raise

            async def close(
                original=session.close,
                gate=semaphore,
            ) -> None:
                try:
                    await original()
                finally:
                    gate.release()

            return StreamSession(endpoint, session.response, close, latency)
        raise _exhausted_error(last)

    # --- internals ----------------------------------------------------------
    async def _dispatch_post(
        self,
        endpoint: EndpointConfig,
        payload: dict[str, Any],
        headers: dict[str, str],
    ) -> httpx.Response:
        if self._settings.mock or endpoint.mock:
            return await self._mock.complete(payload, endpoint.mock_behavior)
        return await self._upstream.post(
            endpoint, payload, headers, timeout_s=self._settings.total_timeout_s
        )

    async def _dispatch_stream(
        self,
        endpoint: EndpointConfig,
        payload: dict[str, Any],
        headers: dict[str, str],
        deadline: float,
    ) -> StreamSession:
        if self._settings.mock or endpoint.mock:
            response = await self._mock.stream(payload, endpoint.mock_behavior)
            return StreamSession(endpoint, response, response.aclose)
        context = self._upstream.stream(endpoint, payload, headers)
        response = await asyncio.wait_for(
            context.__aenter__(), timeout=max(0.001, deadline - self._monotonic())
        )

        async def close() -> None:
            await context.__aexit__(None, None, None)

        return StreamSession(endpoint, response, close)

    def _handle_failure(self, endpoint: EndpointConfig, status: int) -> bool:
        # Record every >=400 outcome: retryable statuses count toward the
        # window, 401/403 set the auth marker, and non-retryable client errors
        # release a half-open probe (they prove the upstream is reachable).
        self._breakers.record_failure(endpoint.name, status)
        return status in RETRYABLE_STATUSES

    async def _backoff(
        self, index: int, status: int, deadline: float, endpoint_name: str
    ) -> bool:
        base = self._settings.retry_backoff_ms * (2**index) / 1000.0
        jitter = 0.8 + (self._rng.uniform(0.0, 0.4) if self._rng is not None else 0.2)
        delay = base * jitter
        if status == 429:
            delay = min(delay, 1.0)
        if delay <= 0:
            return True
        if self._monotonic() + delay >= deadline:
            return False
        self._metrics.retry(endpoint_name)
        await self._sleep(delay)
        return True


def _json_body(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError as exc:
        raise upstream_unavailable("invalid JSON from upstream") from exc
    if not isinstance(body, dict):
        raise upstream_unavailable("upstream returned a non-object body")
    return body


async def _status_error(response: httpx.Response) -> OpenAIError:
    """Build the OpenAI error for an upstream >=400 response.

    A streaming response that has not been consumed raises
    ``httpx.ResponseNotRead`` (a ``RuntimeError``, not a ``ValueError``) from
    ``.json()``; we read it first (bounded by the transport timeout) and fall
    back to the status summary if the body is unavailable.  Any parsing
    problem must never escape as an unhandled 500.
    """

    status = response.status_code
    message = f"upstream returned status {status}"
    code = "upstream_error"
    usage: dict[str, Any] | None = None
    try:
        if not response.is_stream_consumed and not response.is_closed:
            await response.aread()
        body = response.json()
    except Exception:  # noqa: BLE001 - never fail on an error-body read
        body = None
    if isinstance(body, dict):
        if isinstance(body.get("error"), dict):
            error = body["error"]
            message = str(error.get("message") or message)
            code = str(error.get("code") or code)
        raw_usage = body.get("usage")
        if isinstance(raw_usage, dict):
            usage = raw_usage
    if status in (408, 504):
        return upstream_timeout()
    if status == 429:
        return OpenAIError(
            message,
            status=429,
            error_type="rate_limit_error",
            code="upstream_rate_limited",
            retry_after=1,
            usage=usage,
        )
    if status >= 500:
        return OpenAIError(message, status=502, code="upstream_unavailable", usage=usage)
    return OpenAIError(
        message,
        status=status,
        error_type="invalid_request_error" if status < 500 else "upstream_error",
        code=code,
        usage=usage,
    )


def _exhausted_error(
    last: tuple[str, int | None, dict[str, Any] | None] | None,
) -> OpenAIError:
    if last is None:
        return no_healthy_endpoint()
    kind, status, usage = last
    if kind == "timeout":
        return upstream_timeout()
    if kind == "transport":
        return upstream_unavailable()
    if status is None:  # pragma: no cover - defensive
        return upstream_unavailable()
    if status in (408, 504):
        return upstream_timeout()
    if status == 429:
        return OpenAIError(
            "upstream rate limited",
            status=429,
            error_type="rate_limit_error",
            code="upstream_rate_limited",
            retry_after=1,
            usage=usage,
        )
    return OpenAIError(
        f"upstream status {status}",
        status=502,
        code="upstream_unavailable",
        usage=usage,
    )