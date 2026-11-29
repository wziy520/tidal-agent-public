"""Unified error hierarchy for TidalAgent.

Every error carries a stable machine-readable ``code`` and an HTTP status so
the API layer can map failures into the standard response envelope without
per-endpoint logic.  Domain code raises these errors directly; adapters
translate driver exceptions into them.
"""

from __future__ import annotations

from typing import Any


class TidalError(Exception):
    """Base class for all platform errors."""

    code: str = "tidal_error"
    http_status: int = 500

    def __init__(
        self,
        message: str = "",
        *,
        code: str | None = None,
        details: list[dict[str, Any]] | None = None,
    ) -> None:
        self.message = message
        self.details = details
        if code is not None:
            self.code = code
        super().__init__(message)

    def __str__(self) -> str:  # pragma: no cover - trivial formatting
        if not self.message:
            return self.code
        return f"{self.code}: {self.message}"


class ValidationError(TidalError):
    """Input failed boundary validation."""

    code = "validation_error"
    http_status = 400


class AuthError(TidalError):
    """Missing or invalid credentials."""

    code = "auth_error"
    http_status = 401


class ForbiddenError(TidalError):
    """Authenticated but not allowed to perform the action."""

    code = "forbidden"
    http_status = 403


class NotFound(TidalError):
    """Requested resource does not exist."""

    code = "not_found"
    http_status = 404


class Conflict(TidalError):
    """State conflict, including optimistic-lock failures."""

    code = "conflict"
    http_status = 409


class QuotaExceeded(TidalError):
    """Tenant quota or rate limit exceeded."""

    code = "quota_exceeded"
    http_status = 429


def _state_value(state: Any) -> str:
    return getattr(state, "value", str(state))


class InvalidTransition(Conflict):
    """A task state machine edge was attempted that the contract forbids."""

    code = "invalid_transition"

    def __init__(
        self,
        current: Any,
        target: Any | None = None,
        message: str | None = None,
    ) -> None:
        self.current = current
        self.target = target
        if message is None:
            if target is None:
                message = str(current)
            else:
                message = (
                    f"invalid transition: {_state_value(current)} -> {_state_value(target)}"
                )
        super().__init__(message)


class WindowClosed(Conflict):
    """Admission attempted while the tidal window is closed."""

    code = "window_closed"


class UpstreamError(TidalError):
    """An upstream dependency (K8s, object storage, gateway) failed."""

    code = "upstream_error"
    http_status = 502


class PreemptedError(TidalError):
    """Internal signal: the task was preempted and must be re-queued."""

    code = "preempted"
    http_status = 409