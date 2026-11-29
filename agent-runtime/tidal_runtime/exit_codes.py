"""Frozen exit-code protocol (contract 01a section 11)."""

from __future__ import annotations

from tidal_runtime.handlers.base import HandlerStatus

EXIT_OK = 0
EXIT_FATAL = 1
EXIT_RETRYABLE = 2
EXIT_PREEMPTED = 75
EXIT_TIMEOUT = 76
# Approval gates suspend at a checkpoint boundary.  This is deliberately NOT
# exit 75: the runner must requeue without spending the preemption budget, so a
# human reviewer has the full approval window to sign.
EXIT_SUSPENDED = 77
VALID_EXIT_CODES = frozenset(
    {EXIT_OK, EXIT_FATAL, EXIT_RETRYABLE, EXIT_PREEMPTED, EXIT_TIMEOUT, EXIT_SUSPENDED}
)

STATUS_TO_EXIT: dict[HandlerStatus, int] = {
    HandlerStatus.SUCCEEDED: EXIT_OK,
    HandlerStatus.FATAL: EXIT_FATAL,
    HandlerStatus.RETRYABLE: EXIT_RETRYABLE,
    HandlerStatus.PREEMPTED: EXIT_PREEMPTED,
    HandlerStatus.TIMEOUT: EXIT_TIMEOUT,
}


def status_to_exit(status: HandlerStatus | str) -> int:
    try:
        resolved = HandlerStatus(status)
    except ValueError as exc:
        raise ValueError(f"unknown handler status: {status!r}") from exc
    return STATUS_TO_EXIT[resolved]