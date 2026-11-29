"""Real PG e2e: preview → partial execution → reconcile after a restart.

The first service instance writes plans and per-repo changesets to PostgreSQL;
a second, freshly constructed instance reconciles them, proving the state
survives process replacement.
"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from services.distributor.changeset import ChangesetService
from tests.unit.changeset.conftest import Clock, FakePusher, Stack
from tidal.adapters.pg import create_session_factory
from tidal.adapters.pg_changeset import PgChangesetStore
from tidal.changeset import ChangesetState, PlanState

DSN = os.environ.get("TIDAL_TEST_PG_DSN")
PLATFORM = Path(__file__).resolve().parents[2]
TASK_ID = "1" * 32

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not DSN, reason="TIDAL_TEST_PG_DSN is not configured"),
]


def _migrate() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(PLATFORM / "alembic.ini"),
            "upgrade",
            "heads",
        ],
        cwd=PLATFORM,
        env={**os.environ, "TIDAL_PG_DSN": DSN or ""},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture(scope="module", autouse=True)
def migrated() -> None:
    _migrate()


class StatusSource:
    async def status(self, *, repo: str, pr_url: str) -> str | None:
        del pr_url
        return "merged" if repo != "org/b" else "open"


class DbMonotonicClock(Clock):
    """DB-clock-seeded monotonic clock (matches the domain-core CAS protocol).

    ``PgChangesetStore`` enforces strict ``updated_at`` advancement (P2-4).
    A frozen test clock makes every service transition share one timestamp, so
    the second ``save_plan`` is correctly rejected as stale.  Production uses
    the database clock; the integration test seeds from ``SELECT now()`` and
    advances one microsecond per observation, which is how the domain core's
    CAS (``updated_at = now()``) behaves across successive transactions.
    """

    def __init__(self, base: datetime) -> None:
        super().__init__(base)
        self._tick = 0

    def now(self) -> datetime:
        self._tick += 1
        return self.value + timedelta(microseconds=self._tick)


async def _db_now(sessions) -> datetime:
    async with sessions() as session:
        value = await session.scalar(text("SELECT now()"))
    assert isinstance(value, datetime), value
    return value


def _service(store, stack: Stack, *, status_source=None) -> ChangesetService:
    return ChangesetService(
        store=store,
        tasks=stack.tasks,
        vault=stack.vault,
        results=stack.results,
        pusher=stack.pusher,
        previewer=stack.previewer,
        audit=stack.audit,
        notifier=stack.notifier,
        clock=stack.clock.now,
        status_source=status_source,
    )


async def test_preview_partial_reconcile_survives_service_restart() -> None:
    engine = create_async_engine(DSN or "")
    sessions = create_session_factory(engine)
    try:
        async with sessions() as session:
            await session.execute(
                text(
                    "DELETE FROM changeset WHERE plan_id IN "
                    "(SELECT plan_id FROM distribution_plan WHERE task_id = :task)"
                ),
                {"task": TASK_ID},
            )
            await session.execute(
                text("DELETE FROM distribution_plan WHERE task_id = :task"),
                {"task": TASK_ID},
            )
            await session.commit()

        stack = Stack(
            clock=DbMonotonicClock(await _db_now(sessions)),
            repos=("org/a", "org/b", "org/c"),
            pusher=FakePusher(failing={"org/b"}),
        )
        await stack.register_credential()
        task = await stack.add_task(task_id=TASK_ID)
        store = PgChangesetStore(sessions)
        first = _service(store, stack)

        plan = await first.create_plan(
            task=task,
            owner_uid=task.owner_uid,
            spec=_spec(),
        )
        preview = await first.preview(plan.plan_id, owner_uid=task.owner_uid)
        assert preview.expected_prs == 3
        report = await first.execute(plan.plan_id, owner_uid=task.owner_uid)
        assert report.plan.state is PlanState.PARTIAL
        assert report.succeeded == 2 and report.failed == 1

        persisted = await store.changesets(plan.plan_id)
        assert {row.repo for row in persisted} == {"org/a", "org/b", "org/c"}
        assert (
            next(row for row in persisted if row.repo == "org/b").state
            is ChangesetState.FAILED
        )

        # New process, same database: reconcile the open MRs.
        second = _service(store, stack, status_source=StatusSource())
        reconcile = await second.reconcile(plan.plan_id)
        assert reconcile.checked == 2
        assert reconcile.merged == 2
        after = await store.changesets(plan.plan_id)
        merged = {row.repo for row in after if row.state is ChangesetState.MERGED}
        assert merged == {"org/a", "org/c"}
        assert (await store.get_plan(plan.plan_id)).state is PlanState.PARTIAL
    finally:
        await engine.dispose()


def _spec():  # noqa: ANN202
    from tidal.changeset import BatchSpec

    return BatchSpec(
        repos=("org/a", "org/b", "org/c"),
        base_branch="main",
        head_branch_template="tidal/{task_id}/{repo_name}",
        change_source="artifact:patch.diff",
        max_targets=10,
    )