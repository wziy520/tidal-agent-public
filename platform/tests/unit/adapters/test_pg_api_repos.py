"""PG distribution/notification stores with a fake AsyncSession (no DSN)."""

from __future__ import annotations

from datetime import UTC, datetime

from tidal.adapters.pg_api import (
    PgDistributionRepo,
    PgNotificationPreferenceRepo,
)
from tidal.distribution import DistributionRecord, NotificationPreference

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)


class FakeMappings:
    def __init__(self, rows) -> None:
        self._rows = list(rows)

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self) -> list:
        return self._rows


class FakeResult:
    def __init__(self, rows) -> None:
        self._rows = list(rows)

    def mappings(self) -> FakeMappings:
        return FakeMappings(self._rows)


class FakeSession:
    def __init__(self, rows=()) -> None:
        self.rows = list(rows)
        self.executed: list = []

    async def execute(self, statement):  # noqa: ANN001
        self.executed.append(statement)
        return FakeResult(self.rows)


def _row() -> dict:
    return {
        "id": "d1",
        "task_id": "t1",
        "owner_uid": "u1",
        "kind": "console",
        "target": {"kind": "console"},
        "state": "pending",
        "attempts": 0,
        "result_ref": None,
        "error": None,
        "created_at": NOW,
        "updated_at": NOW,
    }


async def test_distribution_repo_reads_and_upserts() -> None:
    session = FakeSession([_row()])
    repo = PgDistributionRepo(lambda: None)
    record = await repo.get("d1", session=session)
    assert isinstance(record, DistributionRecord)
    assert record.target.kind == "console"
    listed = await repo.list_for_task("t1", session=session)
    assert [item.id for item in listed] == ["d1"]

    empty = PgDistributionRepo(lambda: None)
    assert await empty.get("missing", session=FakeSession()) is None

    await repo.save(record, session=session)
    assert len(session.executed) == 3


async def test_notification_preference_repo_reads_and_upserts() -> None:
    row = {
        "uid": "u1",
        "channels": ["inapp", "email"],
        "events": ["task.succeeded"],
        "im_webhook": None,
        "email": "u1@example.com",
    }
    session = FakeSession([row])
    repo = PgNotificationPreferenceRepo(lambda: None)
    preference = await repo.get("u1", session=session)
    assert preference == NotificationPreference(
        uid="u1",
        channels=["inapp", "email"],
        events=["task.succeeded"],
        email="u1@example.com",
    )
    assert await repo.get("missing", session=FakeSession()) is None
    await repo.save(preference, session=session)
    assert len(session.executed) == 2