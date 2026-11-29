"""Layered token budgets: task lifetime, per-model and per-key tokens/minute.

Checks run **after** model alias resolution so a request cannot reach a
deployment whose budget was evaluated under a different logical name
(LiteLLM #24770 class of bypass).  Every backend read failure is fail-closed:
the caller receives ``budget_unavailable`` and must answer 503 without calling
the upstream.  Repeated failures open a circuit breaker and fail fast; a single
half-open probe re-establishes service after the cooldown.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Protocol

from services.modelgateway.circuit import CircuitBreaker
from services.modelgateway.quota import (
    BUDGET_KEY_PREFIX,
    BudgetResult,
    _unavailable,
)

MODEL_BUDGET_KEY_PREFIX = "mgw:budget:model:"
KEY_TPM_KEY_PREFIX = "mgw:budget:tpm:"
BUDGET_COUNTER_TTL_S = 86_400
TPM_COUNTER_TTL_S = 120


class BudgetGuard(Protocol):
    async def check(self, principal: Any, model: str) -> BudgetResult: ...

    async def add(self, principal: Any, model: str, tokens: int) -> None: ...


def _positive(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


class MultiBudgetGuard:
    def __init__(
        self,
        redis,  # noqa: ANN001 - duck-typed redis client
        *,
        model_limits: dict[str, int] | None = None,
        fail_mode: str = "closed",
        breaker=None,  # noqa: ANN001 - CircuitBreaker-compatible
        metrics=None,  # noqa: ANN001 - duck-typed metrics sink
        clock=None,  # noqa: ANN001
        key_prefix: str = BUDGET_KEY_PREFIX,
    ) -> None:
        if fail_mode not in {"closed", "open"}:
            raise ValueError("fail_mode must be 'closed' or 'open'")
        self._redis = redis
        self._model_limits = {
            name: limit for name, limit in (model_limits or {}).items() if limit > 0
        }
        self._fail_mode = fail_mode
        self._breaker = breaker or CircuitBreaker(
            "budget", failure_threshold=3, open_s=30.0
        )
        self._metrics = metrics
        self._clock = clock or (lambda: datetime.now(UTC))
        self._prefix = key_prefix

    # --- keys ---------------------------------------------------------------
    def _task_key(self, task_id: str) -> str:
        return f"{self._prefix}{task_id}"

    def _model_key(self, tenant_id: str, task_id: str | None, model: str) -> str:
        return f"{MODEL_BUDGET_KEY_PREFIX}{tenant_id}:{task_id or 'untracked'}:{model}"

    def _tpm_key(self, key_id: str, now: datetime) -> str:
        return f"{KEY_TPM_KEY_PREFIX}{key_id}:{now:%Y%m%d%H%M}"

    def _model_limit(self, principal: Any, model: str) -> int | None:
        claimed = getattr(principal, "model_budgets", None) or {}
        limits = [
            limit
            for limit in (
                _positive(claimed.get(model)),
                _positive(self._model_limits.get(model)),
            )
            if limit is not None
        ]
        return min(limits) if limits else None

    def _plan(self, principal: Any, model: str) -> list[tuple[str, str, int]]:
        checks: list[tuple[str, str, int]] = []
        task_id = getattr(principal, "task_id", None)
        tenant_id = getattr(principal, "tenant_id", "")
        if task_id:
            budget = _positive(getattr(principal, "token_budget", None))
            if budget is not None:
                checks.append(("task", self._task_key(task_id), budget))
        limit = self._model_limit(principal, model)
        if limit is not None and tenant_id:
            checks.append(
                ("model", self._model_key(tenant_id, task_id, model), limit)
            )
        key_id = getattr(principal, "key_id", None)
        tpm = _positive(getattr(principal, "tpm", None))
        if key_id and tpm is not None:
            checks.append(("key", self._tpm_key(key_id, self._clock()), tpm))
        return checks

    # --- decisions ----------------------------------------------------------
    def _metric(self, name: str, *args: Any) -> None:
        if self._metrics is None:
            return
        method = getattr(self._metrics, name, None)
        if method is not None:
            method(*args)

    async def check(self, principal: Any, model: str) -> BudgetResult:
        checks = self._plan(principal, model)
        if not checks:
            return BudgetResult(True, None)
        if not self._breaker.allow():
            # fail_mode is an explicit development/degradation switch; it must
            # apply to the breaker-open path just like a backend read failure.
            self._metric("budget_breaker_open")
            if self._fail_mode == "open":
                return BudgetResult(True, None)
            self._metric("budget_unavailable")
            return _unavailable()
        try:
            used = {
                scope: int(await self._redis.get(key) or 0)
                for scope, key, _ in checks
            }
        except Exception:  # noqa: BLE001 - backend failure denies
            self._breaker.record_failure()
            self._metric("budget_unavailable")
            if self._fail_mode == "open":
                return BudgetResult(True, None)
            return _unavailable()
        self._breaker.record_success()

        codes = {
            "task": "token_budget_exceeded",
            "model": "model_budget_exceeded",
            "key": "key_tpm_exceeded",
        }
        for scope, _, limit in checks:
            if used[scope] >= limit:
                self._metric("budget_decision", "denied", scope)
                return BudgetResult(False, codes[scope])
            self._metric("budget_decision", "allowed", scope)
        return BudgetResult(True, None)

    async def add(self, principal: Any, model: str, tokens: int) -> None:
        if tokens <= 0:
            return
        task_id = getattr(principal, "task_id", None)
        tenant_id = getattr(principal, "tenant_id", "")
        key_id = getattr(principal, "key_id", None)
        writes: list[tuple[str, int]] = []
        if task_id:
            writes.append((self._task_key(task_id), BUDGET_COUNTER_TTL_S))
        if tenant_id:
            writes.append(
                (self._model_key(tenant_id, task_id, model), BUDGET_COUNTER_TTL_S)
            )
        if key_id:
            writes.append((self._tpm_key(key_id, self._clock()), TPM_COUNTER_TTL_S))
        for key, ttl in writes:
            try:
                await self._redis.incrby(key, int(tokens))
                await self._redis.expire(key, ttl)
            except Exception:  # noqa: BLE001 - metering already persisted upstream
                continue


__all__ = ["BudgetGuard", "MultiBudgetGuard"]