"""ChatService: auth-agnostic request pipeline for chat completions.

Fixed order (Spec 10 §4.2.1): authentication (``main.py``) -> model alias
resolution -> key model whitelist -> rate/budget/daily-quota -> routing ->
upstream/failover -> usage metering.  Budgets are evaluated on the *resolved*
model, so an alias cannot reach a deployment with a different budget.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from services.modelgateway.auth import Principal
from services.modelgateway.budget import MultiBudgetGuard
from services.modelgateway.circuit import BreakerRegistry, BreakerState, CircuitBreaker
from services.modelgateway.errors import (
    OpenAIError,
    alias_unresolved,
    budget_unavailable,
    model_not_allowed,
    model_not_found,
    no_healthy_endpoint,
)
from services.modelgateway.metering import (
    StreamUsageCollector,
    Usage,
    UsageMeter,
    estimate_tokens,
    prompt_text_from_payload,
    usage_from_payload,
)
from services.modelgateway.metrics import NullMetrics
from services.modelgateway.mock import MockUpstream
from services.modelgateway.proxy import CompletionResult, ProxyExecutor, build_attempt_plan
from services.modelgateway.quota import BudgetUnavailable, DailyQuotaGuard
from services.modelgateway.ratelimit import TenantRateLimiter
from services.modelgateway.routing import (
    healthy_candidates,
    is_alias,
    ordered_candidates,
    resolve_model,
)
from services.modelgateway.schemas import ChatCompletionRequest, EndpointConfig, EndpointSet
from services.modelgateway.upstream import UpstreamClient, endpoint_headers
from services.modelgateway.virtual_keys import KeyRateLimiter
from tidal.adapters.vault_crypto import append_audit
from tidal.errors import QuotaExceeded
from tidal.ports import AuditRepo

logger = logging.getLogger(__name__)

STREAM_ERROR_EVENT = (
    b'data: {"error":{"message":"upstream stream interrupted",'
    b'"type":"upstream_error","code":"stream_interrupted"}}\n\n'
)


@dataclass(frozen=True)
class CompletionOutcome:
    status: int
    body: dict[str, Any]
    headers: dict[str, str]


@dataclass
class StreamOutcome:
    headers: dict[str, str]
    chunks: AsyncIterator[bytes]


class ChatService:
    def __init__(
        self,
        settings,
        endpoints: EndpointSet,
        *,
        usage_repo=None,
        redis=None,
        metrics=None,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock=None,
        monotonic=time.monotonic,
        sleep=asyncio.sleep,
        rng=None,
        mock: MockUpstream | None = None,
        audit: AuditRepo | None = None,
    ) -> None:
        self.settings = settings
        self.endpoints = endpoints
        self.metrics = metrics or NullMetrics()
        self._audit = audit
        self._clock = clock or (lambda: datetime.now(UTC))
        self._monotonic = monotonic
        self._rng = rng or random.Random()
        self.breakers = BreakerRegistry(
            clock=monotonic,
            failure_threshold=settings.breaker_failures,
            open_s=settings.breaker_open_s,
        )
        self._init_routing(settings, http_client, transport, sleep, monotonic, mock)
        self._init_guards(settings, usage_repo, redis, sleep)

    def _init_routing(
        self,
        settings,
        http_client: httpx.AsyncClient | None,
        transport: httpx.AsyncBaseTransport | None,
        sleep,
        monotonic,
        mock: MockUpstream | None,
    ) -> None:
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(settings.total_timeout_s),
            trust_env=False,
            follow_redirects=False,
        )
        self._mock = mock or MockUpstream(latency_ms=settings.mock_latency_ms)
        self._executor = ProxyExecutor(
            settings,
            UpstreamClient(self._client, settings),
            self._mock,
            self.breakers,
            self.metrics,
            sleep=sleep,
            monotonic=monotonic,
            rng=self._rng,
        )

    def _init_guards(self, settings, usage_repo, redis, sleep) -> None:
        self.rate_limiter = (
            TenantRateLimiter(
                redis,
                rps=settings.ratelimit_rps,
                burst=settings.ratelimit_burst,
                fail_open=settings.ratelimit_fail_open,
                metrics=self.metrics,
            )
            if redis is not None
            else None
        )
        self.key_limiter = (
            KeyRateLimiter(
                redis,
                fail_open=settings.ratelimit_fail_open,
                metrics=self.metrics,
            )
            if redis is not None
            else None
        )
        self._budget_breaker = (
            CircuitBreaker(
                "budget",
                failure_threshold=settings.budget_breaker_failures,
                open_s=settings.budget_breaker_open_s,
            )
            if redis is not None
            else None
        )
        self.budget = (
            MultiBudgetGuard(
                redis,
                model_limits=settings.model_token_budgets,
                fail_mode=settings.budget_fail_mode,
                breaker=self._budget_breaker,
                metrics=self.metrics,
                clock=self._clock,
            )
            if redis is not None
            else None
        )
        self.meter = (
            UsageMeter(usage_repo, clock=self._clock, sleep=sleep)
            if usage_repo is not None
            else None
        )
        self.quota = (
            DailyQuotaGuard(
                usage_repo,
                redis,
                daily_limit=settings.daily_token_quota,
                clock=self._clock,
                fail_mode=settings.budget_fail_mode,
                degrade_to_usage_repo=settings.degrade_to_usage_repo,
                breaker=self._budget_breaker,
                metrics=self.metrics,
            )
            if usage_repo is not None
            else None
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    # --- public API ---------------------------------------------------------
    async def complete(
        self, principal: Principal, request: ChatCompletionRequest
    ) -> CompletionOutcome:
        model, plan, rate_headers = await self._admit(principal, request)
        # Write the canonical model (alias target / endpoint's declared model
        # ID) back into the payload.  A real upstream does not know gateway
        # aliases and would answer 404 model_not_found.
        payload = _with_model(request.to_upstream_payload(), model)
        request_id = uuid.uuid4().hex
        try:
            result = await self._executor.complete(
                plan, payload, lambda endpoint: self._headers(endpoint, stream=False)
            )
        except OpenAIError as exc:
            await self._meter_error(exc, principal, model)
            raise
        usage = usage_from_payload(result.body)
        estimated = usage is None
        if usage is None:
            usage = _estimated_usage(payload, result.body)
            result = _with_usage(result, usage)
        await self._meter(usage, principal, model)
        self.metrics.request(result.endpoint.name, model, 200)
        self.metrics.observe_latency(result.endpoint.name, model, result.latency_s)
        return CompletionOutcome(
            200,
            result.body,
            _headers(request_id, result.endpoint, model, estimated, rate_headers),
        )

    async def stream(
        self, principal: Principal, request: ChatCompletionRequest
    ) -> StreamOutcome:
        model, plan, rate_headers = await self._admit(principal, request)
        payload = _with_model(request.to_upstream_payload(), model)
        try:
            session = await self._executor.open_stream(
                plan, payload, lambda endpoint: self._headers(endpoint, stream=True)
            )
        except OpenAIError as exc:
            await self._meter_error(exc, principal, model)
            raise
        request_id = uuid.uuid4().hex
        # The header cannot be changed once bytes flow.  Be conservative:
        # unless the endpoint is known to emit stream usage events and the
        # caller asked for them, report the value as estimated.
        estimated_header = not (
            _asks_for_usage(payload) and session.endpoint.stream_usage_supported
        )
        headers = _headers(
            request_id, session.endpoint, model, estimated_header, rate_headers
        )
        headers["cache-control"] = "no-cache"
        headers["x-accel-buffering"] = "no"
        chunks = self._relay(session, payload, principal, model, request_id)
        return StreamOutcome(headers, chunks)

    def healthy_endpoint_names(self) -> tuple[str, ...]:
        return tuple(
            endpoint.name
            for endpoint in self.endpoints.enabled_endpoints()
            if self.breakers.state(endpoint.name) is not BreakerState.OPEN
        )

    # --- pipeline -----------------------------------------------------------
    async def _admit(
        self, principal: Principal, request: ChatCompletionRequest
    ) -> tuple[str, tuple[EndpointConfig, ...], dict[str, str]]:
        """Resolve -> whitelist -> budget/quota -> route (never calls upstream)."""

        model, candidates = self._resolve(request.model)
        await self._check_model_allowed(principal, model, request.model)
        rate_headers = await self._preflight(principal, model)
        return model, self._plan(candidates), rate_headers

    def _resolve(self, requested_model: str) -> tuple[str, tuple[EndpointConfig, ...]]:
        resolved = resolve_model(requested_model, self.endpoints)
        if resolved is None:
            if is_alias(requested_model, self.endpoints):
                raise alias_unresolved(requested_model)
            raise model_not_found(requested_model)
        return resolved

    async def _check_model_allowed(
        self, principal: Principal, model: str, requested_model: str
    ) -> None:
        allowed = principal.allowed_models
        if allowed is not None and model not in allowed:
            self.metrics.model_denied("not_allowed")
            await self._write_audit(
                "model.denied",
                principal,
                {
                    "model": model,
                    "requested_model": requested_model,
                    "reason": "not_allowed",
                    "key_id": principal.key_id,
                },
            )
            raise model_not_allowed(model)

    async def _write_audit(
        self, action: str, principal: Principal, payload: dict[str, Any]
    ) -> None:
        if self._audit is None:
            return
        try:
            await append_audit(
                self._audit,
                action,
                principal.uid,
                {**payload, "tenant_id": principal.tenant_id, "task_id": principal.task_id},
                now=self._clock(),
            )
        except Exception:  # noqa: BLE001 - the denial already stands
            logger.warning("gateway decision audit failed for %s", action)

    async def _preflight(
        self, principal: Principal, model: str
    ) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.rate_limiter is not None:
            result = await self.rate_limiter.check(principal.tenant_id)
            headers["x-ratelimit-limit"] = str(self.settings.ratelimit_burst)
            headers["x-ratelimit-remaining"] = str(max(0, result.remaining))
            if not result.allowed:
                raise OpenAIError(
                    "tenant request rate limit exceeded",
                    status=429,
                    error_type="rate_limit_error",
                    code="rate_limit_exceeded",
                    retry_after=max(1, math.ceil(result.retry_after_ms / 1000)),
                )
        if (
            self.key_limiter is not None
            and principal.key_id is not None
            and principal.rpm is not None
        ):
            result = await self.key_limiter.check(principal.key_id, principal.rpm)
            headers["x-tidal-key-limit"] = str(principal.rpm)
            headers["x-tidal-key-remaining"] = str(max(0, result.remaining))
            if not result.allowed:
                raise OpenAIError(
                    "virtual key rate limit exceeded",
                    status=429,
                    error_type="rate_limit_error",
                    code="key_rate_limited",
                    retry_after=max(1, math.ceil(result.retry_after_ms / 1000)),
                )
        if self.budget is not None:
            budget = await self.budget.check(principal, model)
            if not budget.allowed:
                await self._write_audit(
                    "budget.denied",
                    principal,
                    {
                        "model": model,
                        "code": budget.code,
                        "scope": principal.budget_scope,
                    },
                )
                if budget.code == "budget_unavailable":
                    raise budget_unavailable(budget.retry_after_s or 5)
                raise OpenAIError(
                    "token budget exceeded",
                    status=429,
                    error_type="rate_limit_error",
                    code=budget.code or "token_budget_exceeded",
                )
        if self.quota is not None:
            try:
                await self.quota.check(principal.tenant_id)
            except BudgetUnavailable as exc:
                await self._write_audit(
                    "budget.denied",
                    principal,
                    {"model": model, "code": "budget_unavailable", "scope": "tenant"},
                )
                raise budget_unavailable(exc.retry_after_s) from exc
            except QuotaExceeded:
                await self._write_audit(
                    "budget.denied",
                    principal,
                    {"model": model, "code": "quota_exceeded", "scope": "tenant"},
                )
                raise
        return headers

    def _plan(
        self, candidates: tuple[EndpointConfig, ...]
    ) -> tuple[EndpointConfig, ...]:
        healthy = healthy_candidates(
            candidates,
            lambda name: self.breakers.state(name) is not BreakerState.OPEN,
        )
        ordered = ordered_candidates(healthy, self._rng)
        plan = build_attempt_plan(ordered, self.settings.max_attempts)
        if not plan:
            raise no_healthy_endpoint()
        return plan

    def _headers(self, endpoint: EndpointConfig, *, stream: bool) -> dict[str, str]:
        return endpoint_headers(endpoint, stream=stream)

    async def _meter(self, usage: Usage, principal: Principal, model: str) -> None:
        if self.meter is not None:
            await self.meter.record(usage, principal)
        try:
            self.metrics.add_tokens(
                principal.tenant_id, model, "prompt", usage.prompt_tokens
            )
            self.metrics.add_tokens(
                principal.tenant_id, model, "completion", usage.completion_tokens
            )
        except Exception:  # noqa: BLE001 - metrics never block a response
            logger.warning("token metrics update failed", exc_info=True)
        if self.budget is not None:
            await self.budget.add(principal, model, usage.total_tokens)

    async def _meter_error(
        self, exc: OpenAIError, principal: Principal, model: str
    ) -> None:
        """Meter usage carried by an upstream error body (spec 1.6)."""

        if not exc.usage:
            return
        usage = usage_from_payload({"usage": exc.usage})
        if usage is None:
            return
        try:
            await self._meter(usage, principal, model)
        except Exception:  # noqa: BLE001 - the original error wins
            logger.warning("failed to meter upstream error usage", exc_info=True)

    async def _relay(
        self,
        session,
        payload: dict[str, Any],
        principal: Principal,
        model: str,
        request_id: str = "",
    ) -> AsyncIterator[bytes]:
        collector = StreamUsageCollector(prompt_text_from_payload(payload))
        started = self._monotonic()
        first = True
        interrupted = False
        try:
            iterator = session.response.aiter_raw()
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        iterator.__anext__(),
                        timeout=self.settings.stream_idle_timeout_s,
                    )
                except StopAsyncIteration:
                    break
                except asyncio.CancelledError:
                    interrupted = True
                    raise
                except Exception:  # noqa: BLE001 - any read failure ends the stream
                    interrupted = True
                    self.metrics.stream_interrupted(session.endpoint.name)
                    yield STREAM_ERROR_EVENT
                    break
                if first:
                    self.metrics.observe_first_token(
                        session.endpoint.name, self._monotonic() - started
                    )
                    first = False
                collector.feed(chunk)
                yield chunk
        finally:
            # Metering or metrics failures must never skip closing the
            # upstream stream (resource leak on cancellation/exception).
            try:
                if collector.parse_errors:
                    self.metrics.collector_error()
                usage = collector.finish()
                if usage.estimated and _asks_for_usage(payload):
                    self._metric("usage_missing", session.endpoint.name)
                await self._meter(usage, principal, model)
            except Exception:  # noqa: BLE001 - close must still run
                logger.warning("stream metering failed", exc_info=True)
            finally:
                try:
                    await session.aclose()
                except Exception:  # noqa: BLE001 - client already gone
                    logger.warning("upstream stream close failed", exc_info=True)
            if interrupted:
                await self._log_stream_interrupted(
                    principal, model, request_id, session.endpoint.name
                )

    async def _log_stream_interrupted(
        self, principal: Principal, model: str, request_id: str, endpoint: str
    ) -> None:
        logger.info(
            "model stream interrupted",
            extra={
                "request_id": request_id,
                "endpoint": endpoint,
                "model": model,
                "tenant_id": principal.tenant_id,
            },
        )
        await self._write_audit(
            "model.stream_interrupted",
            principal,
            {
                "request_id": request_id,
                "endpoint": endpoint,
                "model": model,
                "reason": "upstream_stream_interrupted",
            },
        )

    def _metric(self, name: str, *args: Any) -> None:
        method = getattr(self.metrics, name, None)
        if method is not None:
            method(*args)


def _with_model(payload: dict[str, Any], model: str) -> dict[str, Any]:
    """Return a new payload whose ``model`` is the resolved canonical model."""

    return {**payload, "model": model}


def _estimated_usage(payload: dict[str, Any], body: dict[str, Any]) -> Usage:
    prompt = estimate_tokens(prompt_text_from_payload(payload))
    completion = 0
    choices = body.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            completion = estimate_tokens(message["content"])
    return Usage(prompt, completion, prompt + completion, estimated=True)


def _with_usage(result: CompletionResult, usage: Usage) -> CompletionResult:
    return CompletionResult(
        result.endpoint,
        {**result.body, "usage": usage.as_openai()["usage"]},
        result.latency_s,
    )


def _asks_for_usage(payload: dict[str, Any]) -> bool:
    options = payload.get("stream_options")
    return isinstance(options, dict) and options.get("include_usage") is True


def _headers(
    request_id: str,
    endpoint: EndpointConfig,
    model: str,
    estimated: bool,
    extra: dict[str, str],
) -> dict[str, str]:
    headers = {
        "x-tidal-request-id": request_id,
        "x-tidal-endpoint": endpoint.name,
        "x-tidal-model": model,
        "x-tidal-usage-estimated": "true" if estimated else "false",
    }
    headers.update(extra)
    return headers