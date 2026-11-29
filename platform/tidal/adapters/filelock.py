"""Cross-process file locking for shared-volume durable state.

File-backed approval and notifier stores are written by every replica.  An
atomic ``os.replace`` prevents torn files but not lost updates: two processes
can read the same document and each write back its own version.  ``file_lock``
takes an exclusive ``flock`` on a sibling ``.lock`` file for the whole
read-modify-write window, which makes those stores consistent on a shared
volume (the deployment's supported multi-replica option for file state).
"""

from __future__ import annotations

import contextlib
import errno
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import TracebackType

try:  # pragma: no cover - POSIX is the supported deployment platform
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]


class LockTimeout(TimeoutError):
    pass


@contextmanager
def file_lock(path: str | Path, *, timeout_s: float = 10.0) -> Iterator[None]:
    """Hold an exclusive advisory lock for ``path``'s sibling lock file."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(target.name + ".lock")
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if fcntl is not None:
            deadline = time.monotonic() + max(0.0, timeout_s)
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                        raise
                    if time.monotonic() >= deadline:
                        raise LockTimeout(
                            f"timed out waiting for {lock_path.name}"
                        ) from exc
                    time.sleep(0.01)
        yield
    finally:
        if fcntl is not None:
            with contextlib.suppress(OSError):  # pragma: no cover - teardown
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


class LockedFile:
    """Context helper that exposes both the lock and an explicit unlock check."""

    def __init__(self, path: str | Path, *, timeout_s: float = 10.0) -> None:
        self._path = Path(path)
        self._timeout_s = timeout_s
        self._context = None

    def __enter__(self) -> LockedFile:
        self._context = file_lock(self._path, timeout_s=self._timeout_s)
        self._context.__enter__()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._context is not None:
            self._context.__exit__(exc_type, exc, tb)
            self._context = None


__all__ = ["LockTimeout", "LockedFile", "file_lock"]