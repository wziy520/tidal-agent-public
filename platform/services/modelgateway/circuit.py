"""Per-endpoint, per-process circuit breaker.

CLOSED -> OPEN -> HALF_OPEN -> CLOSED/OPEN.  Time is injected so the state
machine is fully deterministic in tests.  State is intentionally not shared
across replicas at P0; the gateway relies on upstream health plus metrics.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from enum import StrEnum

RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
# Auth failures are tracked separately: they must not be silently dropped (a
# stale/revoked key would otherwise hammer the upstream forever) but they also
# must not be confused with transport/availability failures.
AUTH_ERROR_STATUSES = frozenset({401, 403})


class BreakerState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = 5,
        failure_rate: float = 0.5,
        min_samples: int = 10,
        window_size: int = 20,
        open_s: float = 30.0,
        max_open_s: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = name
        self._failure_threshold = failure_threshold
        self._failure_rate = failure_rate
        self._min_samples = min_samples
        self._window_size = window_size
        self._base_open_s = open_s
        self._max_open_s = max_open_s
        self._clock = clock
        self._state = BreakerState.CLOSED
        self._opened_at: float | None = None
        self._cooldown_s = open_s
        self._probe_in_flight = False
        self._consecutive_failures = 0
        self._auth_failures = 0
        self._auth_error = False
        self._window: deque[bool] = deque(maxlen=window_size)

    @property
    def state(self) -> BreakerState:
        self._refresh()
        return self._state

    @property
    def auth_error(self) -> bool:
        """True once an auth failure was recorded (spec 1.4 marker)."""

        return self._auth_error

    @property
    def probe_in_flight(self) -> bool:
        return self._probe_in_flight

    @property
    def cooldown_s(self) -> float:
        return self._cooldown_s

    def allow(self) -> bool:
        """Return True when a request may hit the upstream now."""

        self._refresh()
        if self._state is BreakerState.CLOSED:
            return True
        if self._state is BreakerState.HALF_OPEN and not self._probe_in_flight:
            self._probe_in_flight = True
            return True
        return False

    def record_success(self) -> None:
        was_half_open = self._state is BreakerState.HALF_OPEN
        self._window.append(False)
        self._consecutive_failures = 0
        self._auth_failures = 0
        self._auth_error = False
        self._state = BreakerState.CLOSED
        self._opened_at = None
        self._probe_in_flight = False
        self._cooldown_s = self._base_open_s
        if not was_half_open and self._failure_rate_exceeded():
            self._open()

    def record_failure(self, status: int | None = None) -> None:
        if status is not None and status not in RETRYABLE_STATUSES:
            if status in AUTH_ERROR_STATUSES:
                self._record_auth_failure()
                return
            # Non-retryable client error (400/404/422...): the upstream is
            # reachable.  A half-open probe therefore proved recovery; a
            # closed breaker simply ignores it.  Either way the probe slot is
            # always released so an endpoint can never wedge in HALF_OPEN.
            if self._state is BreakerState.HALF_OPEN:
                self.record_success()
            else:
                self._probe_in_flight = False
            return
        if self._state is BreakerState.HALF_OPEN:
            self._reopen()
            return
        self._window.append(True)
        self._consecutive_failures += 1
        if self._consecutive_failures >= self._failure_threshold or self._failure_rate_exceeded():
            self._open()

    def release_probe(self) -> None:
        """Release a half-open probe slot after an aborted request.

        Cancellation and unexpected exceptions must never leave the endpoint
        stuck in HALF_OPEN with ``_probe_in_flight=True``.
        """

        self._probe_in_flight = False

    def _record_auth_failure(self) -> None:
        self._auth_failures += 1
        self._auth_error = True
        if self._state is BreakerState.HALF_OPEN:
            self._reopen()
            return
        if self._auth_failures >= self._failure_threshold:
            self._open()

    def _failure_rate_exceeded(self) -> bool:
        if len(self._window) < self._min_samples:
            return False
        failures = sum(1 for failed in self._window if failed)
        return failures / len(self._window) >= self._failure_rate

    def _open(self) -> None:
        self._state = BreakerState.OPEN
        self._opened_at = self._clock()
        self._probe_in_flight = False

    def _reopen(self) -> None:
        self._cooldown_s = min(self._cooldown_s * 2, self._max_open_s)
        self._probe_in_flight = False
        self._open()

    def _refresh(self) -> None:
        if self._state is not BreakerState.OPEN or self._opened_at is None:
            return
        if self._clock() - self._opened_at >= self._cooldown_s:
            self._state = BreakerState.HALF_OPEN
            self._probe_in_flight = False


class BreakerRegistry:
    """Lazily creates breakers and shares one clock across them."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic, **breaker_kwargs) -> None:
        self._clock = clock
        self._kwargs = breaker_kwargs
        self._breakers: dict[str, CircuitBreaker] = {}

    def get(self, name: str) -> CircuitBreaker:
        breaker = self._breakers.get(name)
        if breaker is None:
            breaker = CircuitBreaker(name, clock=self._clock, **self._kwargs)
            self._breakers[name] = breaker
        return breaker

    def allow(self, name: str) -> bool:
        return self.get(name).allow()

    def record_success(self, name: str) -> None:
        self.get(name).record_success()

    def record_failure(self, name: str, status: int | None = None) -> None:
        self.get(name).record_failure(status)

    def release_probe(self, name: str) -> None:
        self.get(name).release_probe()

    def auth_error(self, name: str) -> bool:
        return self.get(name).auth_error

    def state(self, name: str) -> BreakerState:
        return self.get(name).state

    def open_names(self) -> set[str]:
        return {
            name
            for name in self._breakers
            if self.get(name).state is BreakerState.OPEN
        }