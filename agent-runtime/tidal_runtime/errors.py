"""Runtime error taxonomy mapped to exit codes by ``main``."""

from __future__ import annotations


class RuntimeFailure(Exception):
    """Base class for all runtime failures."""

    code = "runtime_failure"

    def __init__(self, message: str = "") -> None:
        self.message = message
        super().__init__(message or self.code)

    def __str__(self) -> str:
        return self.message or self.code


class FatalError(RuntimeFailure):
    """Non-retryable failure -> exit 1."""

    code = "fatal"


class RetryableError(RuntimeFailure):
    """Transient dependency failure -> exit 2."""

    code = "retryable"


class ObjectNotFound(RuntimeFailure):
    """Object storage key is absent; callers decide whether that is fatal."""

    code = "object_not_found"


class DrainRequested(RuntimeFailure):
    """Drain observed at a step boundary -> exit 75."""

    code = "drain_requested"

    def __init__(self, step: int) -> None:
        self.step = step
        super().__init__(f"drain requested at step {step}")


class WatchdogTimeout(RuntimeFailure):
    """Local deadline watchdog fired at a step boundary -> exit 76."""

    code = "watchdog_timeout"

    def __init__(self, step: int) -> None:
        self.step = step
        super().__init__(f"runtime timeout at step {step}")


class CheckpointCorrupt(FatalError):
    code = "checkpoint_corrupt"


class CheckpointIncompatible(FatalError):
    code = "checkpoint_incompatible"