"""PostgreSQL repository bundle for the production runner.

The runner must never fall back to in-memory repositories in production.  The
``run_metadata`` adapter already exists in :mod:`services.runner.wiring.pg_metadata`
(with ``updated_at`` optimistic locking); this module is the single stable
import surface for the composition root and adds the shared PG bundle.

Queue claims keep using ``FOR UPDATE SKIP LOCKED`` (``PgQueueRepo``); the
runner itself does not own the queue, but the scheduler is wired from the same
repository bundle.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from services.runner.wiring.pg_metadata import PgRunMetadataRepo
from tidal.adapters.pg import (
    PgAuditRepo,
    PgQueueRepo,
    PgTaskRepo,
    PgUsageRepo,
    create_engine,
    create_session_factory,
)

RUNNER_REPO_NAMES = ("tasks", "queue", "meta", "audit", "usage")


def build_runner_repositories(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    claim_lease_s: int | None = None,
) -> dict[str, Any]:
    """Construct the PG-backed repository bundle used by the runner wiring."""

    queue_kwargs = {} if claim_lease_s is None else {"claim_lease_s": claim_lease_s}
    return {
        "tasks": PgTaskRepo(session_factory),
        "queue": PgQueueRepo(session_factory, **queue_kwargs),
        "meta": PgRunMetadataRepo(session_factory),
        "audit": PgAuditRepo(session_factory),
        "usage": PgUsageRepo(session_factory),
    }


def build_session_factory(dsn: str) -> tuple[Any, async_sessionmaker[AsyncSession]]:
    """Return ``(engine, session_factory)`` for a production DSN."""

    engine = create_engine(dsn)
    return engine, create_session_factory(engine)


__all__ = [
    "RUNNER_REPO_NAMES",
    "PgAuditRepo",
    "PgQueueRepo",
    "PgRunMetadataRepo",
    "PgTaskRepo",
    "PgUsageRepo",
    "build_runner_repositories",
    "build_session_factory",
]