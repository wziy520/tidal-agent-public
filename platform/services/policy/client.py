"""Stable policy client signature consumed by E2/E3/E4 and all four PEPs.

``PolicyClient.decide(request) -> Decision`` is the only entry point other
workstreams need.  Modes: ``off`` (dev only), ``shadow`` (record would-deny,
never block) and ``enforce``.  Engine failures always fail closed.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from services.policy.bundle import BundleStore, PolicyData
from services.policy.decision_log import DecisionLog
from services.policy.explain import PolicyExplanation, build_explanation
from services.policy.metrics import PolicyMetrics, pep_for
from services.policy.pdp import OpaStylePDP
from tidal.authz import (
    Decision,
    DecisionRequest,
    PolicyEngine,
    PolicyUnavailableError,
)
from tidal.config import TidalSettings

Clock = Callable[[], datetime]

_VALID_MODES = frozenset({"off", "shadow", "enforce"})


@dataclass(frozen=True)
class _CacheEntry:
    expires_at: datetime
    decision: Decision
    original: Decision
    would_deny: bool
    uid: str


class PolicyClient:
    """Caching, mode-aware, fail-closed wrapper around a policy engine."""

    def __init__(
        self,
        engine: PolicyEngine,
        *,
        mode: str = "enforce",
        cache_ttl_s: int = 30,
        fail_mode: str = "closed",
        clock: Clock | None = None,
        metrics: PolicyMetrics | None = None,
        decision_log: DecisionLog | None = None,
        bundle_store: BundleStore | None = None,
    ) -> None:
        if mode not in _VALID_MODES:
            raise ValueError(f"invalid policy mode: {mode!r}")
        if fail_mode != "closed":
            raise ValueError("only fail_mode='closed' is supported")
        if cache_ttl_s < 0:
            raise ValueError("cache_ttl_s must be >= 0")
        self._engine = engine
        self._mode = mode
        self._cache_ttl_s = cache_ttl_s
        self._clock = clock or (lambda: datetime.now(UTC))
        self._metrics = metrics
        self._decision_log = decision_log or DecisionLog()
        self._bundle_store = bundle_store
        self._cache: dict[str, _CacheEntry] = {}

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def decision_log(self) -> DecisionLog:
        return self._decision_log

    @property
    def policy_version(self) -> str:
        return self._bundle_store.version if self._bundle_store is not None else "builtin"

    @property
    def data(self) -> PolicyData:
        return self._bundle_store.data if self._bundle_store is not None else PolicyData()

    async def decide(
        self, req: DecisionRequest, *, pep: str | None = None
    ) -> Decision:
        now = self._clock()
        pep_name = pep or pep_for(req.operation)
        started = time.perf_counter()
        if self._mode == "off":
            return self._off_decision(
                req, now=now, pep=pep_name, started=started
            )
        key = _cache_key(req)
        cached = self._cache.get(key)
        if cached is not None and now < cached.expires_at:
            return self._cached_decision(
                req, cached, now=now, pep=pep_name, started=started
            )
        try:
            original = await self._engine.decide(req)
        except Exception:
            return self._fail_closed(req, now=now, pep=pep_name, started=started)
        effective, would_deny = self._apply_mode(original)
        self._cache_decision(key, req, effective, original, would_deny, now)
        self._finish(
            req,
            effective,
            now=now,
            pep=pep_name,
            started=started,
            logged=original,
            would_deny=would_deny,
        )
        return effective

    def _off_decision(
        self, req: DecisionRequest, *, now: datetime, pep: str, started: float
    ) -> Decision:
        decision = Decision(
            allowed=True,
            policy_version=self.policy_version,
            policy_id="policy.off",
            reason="policy_off",
        )
        self._finish(req, decision, now=now, pep=pep, started=started)
        return decision

    def _cached_decision(
        self,
        req: DecisionRequest,
        cached: _CacheEntry,
        *,
        now: datetime,
        pep: str,
        started: float,
    ) -> Decision:
        self._finish(
            req,
            cached.decision,
            now=now,
            pep=pep,
            started=started,
            logged=cached.original,
            would_deny=cached.would_deny,
        )
        return cached.decision

    def _fail_closed(
        self, req: DecisionRequest, *, now: datetime, pep: str, started: float
    ) -> Decision:
        decision = Decision(
            allowed=False,
            policy_version=self.policy_version,
            policy_id="fail.closed",
            reason="policy_unavailable",
        )
        self._finish(req, decision, now=now, pep=pep, started=started)
        return decision

    def _apply_mode(self, original: Decision) -> tuple[Decision, bool]:
        if self._mode != "shadow" or original.allowed:
            return original, False
        return (
            original.model_copy(
                update={"allowed": True, "reason": f"shadow:{original.reason}"}
            ),
            True,
        )

    def _cache_decision(
        self,
        key: str,
        req: DecisionRequest,
        decision: Decision,
        original: Decision,
        would_deny: bool,
        now: datetime,
    ) -> None:
        if self._cache_ttl_s <= 0:
            return
        self._cache[key] = _CacheEntry(
            expires_at=now + timedelta(seconds=self._cache_ttl_s),
            decision=decision,
            original=original,
            would_deny=would_deny,
            uid=req.subject.uid,
        )

    async def explain(self, req: DecisionRequest) -> PolicyExplanation:
        if self._mode == "off":
            return PolicyExplanation(
                allowed=True,
                decision_id="policy-off",
                policy_id="policy.off",
                policy_version=self.policy_version,
                reason="policy_off",
            )
        try:
            decision = await self._engine.decide(req)
        except Exception as exc:
            raise PolicyUnavailableError() from exc
        return build_explanation(
            req, decision, shadow=self._mode == "shadow" and not decision.allowed
        )

    async def invalidate_subject(self, uid: str) -> int:
        """Drop cached decisions for a subject (revocation hot path)."""

        stale = [key for key, entry in self._cache.items() if entry.uid == uid]
        for key in stale:
            del self._cache[key]
        return len(stale)

    def invalidate_all(self) -> None:
        self._cache.clear()

    def _finish(
        self,
        req: DecisionRequest,
        decision: Decision,
        *,
        now: datetime,
        pep: str,
        started: float,
        logged: Decision | None = None,
        would_deny: bool = False,
    ) -> None:
        seconds = time.perf_counter() - started
        if self._metrics is not None:
            self._metrics.observe(
                pep=pep,
                decision=logged or decision,
                seconds=seconds,
                mode=self._mode,
            )
            if self._bundle_store is not None:
                self._metrics.set_bundle_age(self._bundle_store.age_s(now))
        self._decision_log.record(
            req,
            logged or decision,
            mode=self._mode,
            now=now,
            would_deny=would_deny,
        )


def build_client(
    settings: TidalSettings,
    *,
    engine: PolicyEngine | None = None,
    clock: Clock | None = None,
    metrics: PolicyMetrics | None = None,
    bundle_store: BundleStore | None = None,
) -> PolicyClient:
    """Compose a client from settings; injectable engine for tests."""

    store = bundle_store or BundleStore()
    return PolicyClient(
        engine or OpaStylePDP(store),
        mode=settings.policy_mode,
        cache_ttl_s=settings.policy_cache_ttl_s,
        fail_mode=settings.policy_fail_mode,
        clock=clock,
        metrics=metrics,
        bundle_store=store,
    )


def _cache_key(req: DecisionRequest) -> str:
    payload = req.model_dump(mode="json", exclude={"request_id"})
    payload["context"].pop("request_ts", None)
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()