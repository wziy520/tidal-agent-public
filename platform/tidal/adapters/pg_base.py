"""Shared session-scope helper for PG repositories.

A production :class:`~services.apiserver.repository.protocols.RepoBundle`
exposes ``transaction()`` so a service can group several repository writes.
The context variable below binds one :class:`AsyncSession` to that block: every
repository opened inside it joins the same database transaction, so a partial
review decision (task + card + action + audit) rolls back as a whole.  Outside
a block each operation keeps its own short transaction, which is what the
runner and read-only paths rely on.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_ACTIVE_SESSION: ContextVar[AsyncSession | None] = ContextVar(
    "tidal_pg_active_session", default=None
)


@asynccontextmanager
async def bind_session(session: AsyncSession) -> AsyncIterator[None]:
    """Make ``session`` the ambient session for repositories in this block."""

    token = _ACTIVE_SESSION.set(session)
    try:
        yield
    finally:
        _ACTIVE_SESSION.reset(token)


class PgRepoBase:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    @asynccontextmanager
    async def _scope(
        self, session: AsyncSession | None
    ) -> AsyncIterator[AsyncSession]:
        """Use a caller session, the bound transaction, or a short own one."""

        if session is not None:
            yield session
            return
        active = _ACTIVE_SESSION.get()
        if active is not None:
            yield active
            return
        async with self._session_factory() as own, own.begin():
            yield own


__all__ = ["PgRepoBase", "bind_session"]
