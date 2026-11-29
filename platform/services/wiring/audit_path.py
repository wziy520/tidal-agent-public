"""Wire the Merkle anchor into the live audit write path (E2).

The API server appends to ``RepoBundle.audits`` on every high-risk action.  The
:class:`AnchoringAuditRepo` decorator keeps that contract but, whenever the
first entry of a new day is written, it anchors the previous day's batch into
WORM.  Anchor failure propagates, so the original action fails closed even
though the hash-chain entry itself was already written.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta

from services.apiserver.audit_anchor import AuditAnchorService
from tidal.models import AuditEntry
from tidal.ports import AuditRepo

PAGE_SIZE = 500
MAX_BACKFILL_DAYS = 31


class RepoAuditEntryReader:
    """Read individual entries and full days through the paged audit port."""

    def __init__(self, repo: AuditRepo) -> None:
        self._repo = repo

    async def get(self, entry_id: str) -> AuditEntry | None:
        for entry in await self._all():
            if entry.entry_id == entry_id:
                return entry
        return None

    async def entries_for_day(self, day: date) -> tuple[AuditEntry, ...]:
        entries = [entry for entry in await self._all() if entry.ts.date() == day]
        entries.sort(key=lambda entry: entry.ts)
        return tuple(entries)

    async def latest(self, count: int) -> list[AuditEntry]:
        entries, _ = await self._repo.query(None, 1, max(1, count))
        return list(entries)

    async def _all(self) -> list[AuditEntry]:
        newest, total = await self._repo.query(None, 1, 1)
        if total == 0:
            return []
        entries, _ = await self._repo.query(None, 1, total)
        return list(reversed(entries))


class AuditAnchorCoordinator:
    """Anchor every closed day exactly once, with at most 31 days of backfill."""

    def __init__(
        self,
        service: AuditAnchorService,
        reader: RepoAuditEntryReader,
        *,
        max_backfill_days: int = MAX_BACKFILL_DAYS,
    ) -> None:
        self._service = service
        self._reader = reader
        self._max_backfill = max_backfill_days
        self._anchored: set[date] = set()

    async def after_append(self, now: datetime) -> None:
        latest = await self._reader.latest(2)
        if len(latest) < 2:
            return
        newest_day = latest[0].ts.date()
        previous_day = latest[1].ts.date()
        if previous_day >= newest_day:
            return
        first = max(previous_day, newest_day - timedelta(days=self._max_backfill))
        day = first
        while day < newest_day:
            if day not in self._anchored:
                await self._anchor(day, now)
            day += timedelta(days=1)

    async def _anchor(self, day: date, now: datetime) -> None:
        entries = await self._reader.entries_for_day(day)
        if entries:
            await self._service.anchor_day(entries, day, now=now)
        self._anchored.add(day)


class AnchoringAuditRepo:
    """AuditRepo decorator that anchors a closed day after the first new entry."""

    def __init__(
        self,
        repo: AuditRepo,
        coordinator: AuditAnchorCoordinator,
        *,
        clock: Callable[[], datetime],
    ) -> None:
        self._repo = repo
        self._coordinator = coordinator
        self._clock = clock

    async def append(self, entry: AuditEntry) -> str:
        digest = await self._repo.append(entry)
        await self._coordinator.after_append(self._clock())
        return digest

    async def query(
        self, tenant_id: str | None, page: int, limit: int
    ):
        return await self._repo.query(tenant_id, page, limit)

    async def verify_chain(self) -> bool:
        verify = getattr(self._repo, "verify_chain", None)
        if verify is None:
            return False
        return bool(await verify())


__all__ = [
    "AnchoringAuditRepo",
    "AuditAnchorCoordinator",
    "RepoAuditEntryReader",
]


def chronological(entries: Sequence[AuditEntry]) -> tuple[AuditEntry, ...]:
    return tuple(sorted(entries, key=lambda entry: entry.ts))