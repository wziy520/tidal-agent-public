"""Real PostgreSQL round-trips for review/feedback/SCIM production stores.

These tables were created by migration 0012 (review workbench) and 0013
(SCIM groups); the API server previously fell back to process-local memory in
production.  The tests below prove the PG stores persist every field and that
``RepoBundle.transaction()`` binds the PG repositories to one database
transaction, so a partial review decision rolls back as a whole.
"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text

from services.apiserver.settings import APISettings
from services.wiring.production import build_pg_api_bundle
from tidal.adapters.pg import (
    PgFeedbackStore,
    PgReviewActionStore,
    PgReviewItemStore,
    PgScimGroupStore,
    create_engine,
    create_session_factory,
)
from tidal.adapters.scim import ScimGroup
from tidal.errors import Conflict
from tidal.models import (
    FeedbackRecord,
    ReviewAction,
    ReviewItem,
    Task,
    TaskType,
    Tenant,
    TenantQuota,
)
from tidal.statemachine import TaskState

DSN = os.environ.get("TIDAL_TEST_PG_DSN")
REDIS_URL = os.environ.get("TIDAL_TEST_REDIS_URL")
PLATFORM = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not DSN or not REDIS_URL,
        reason="TIDAL_TEST_PG_DSN / TIDAL_TEST_REDIS_URL are not configured",
    ),
]



def _migrate() -> None:
    env = {**os.environ, "TIDAL_PG_DSN": DSN or "", "TIDAL_TEST_PG_DSN": DSN or ""}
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
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _item(
    *,
    item_id: str = "rv-int-1",
    task_id: str = "task-int-1",
    state: str = "pending",
) -> ReviewItem:
    return ReviewItem(
        id=item_id,
        tenant_id="t-int",
        owner_uid="u-int",
        task_id=task_id,
        task_type=TaskType.REVIEW,
        title="integration card",
        artifact_uri="s3://tidal-artifacts/t-int/task-int-1/report.md",
        diff_summary="diff --git a/x b/x",
        ai_self_review="looks fine",
        risk_level="high",
        state=state,
        created_at=NOW,
        updated_at=NOW,
    )


def _task(task_id: str) -> Task:
    return Task(
        id=task_id,
        tenant_id="t-int",
        owner_uid="u-int",
        task_type=TaskType.REVIEW,
        title="integration task",
        params={"instruction": "review"},
        state=TaskState.QUEUED,
        created_at=NOW,
        updated_at=NOW,
        queued_at=NOW,
    )


async def _cleanup(session_factory) -> None:
    async with session_factory() as session:
        for table in ("review_items", "review_actions", "feedback_records"):
            await session.execute(
                text(f"DELETE FROM {table} WHERE tenant_id = 't-int'")
            )
        await session.execute(
            text("DELETE FROM scim_groups WHERE group_id LIKE 'sg-int-%'")
        )
        await session.execute(
            text("DELETE FROM tasks WHERE tenant_id = 't-int'")
        )
        await session.execute(text("DELETE FROM tenants WHERE id = 't-int'"))
        await session.commit()


async def test_review_feedback_scim_pg_roundtrip() -> None:
    _migrate()
    engine = create_engine(DSN or "")
    session_factory = create_session_factory(engine)
    await _cleanup(session_factory)
    try:
        items = PgReviewItemStore(session_factory)
        item = _item()
        assert await items.get(item.id) is None
        await items.save(item)
        assert await items.get(item.id) == item
        assert await items.get_by_task(item.task_id) == item

        adopted = item.with_decision("adopted", NOW, adopted_at=NOW)
        await items.save(adopted)
        loaded = await items.get_by_task(item.task_id)
        assert loaded is not None
        assert loaded.state == "adopted"
        assert loaded.adopted_at == NOW
        mine = [row for row in await items.list() if row.task_id == item.task_id]
        assert [row.id for row in mine] == [item.id]

        actions = PgReviewActionStore(session_factory)
        action = ReviewAction(
            id="ra-int-1",
            tenant_id="t-int",
            owner_uid="u-int",
            task_id=item.task_id,
            actor_uid="u-int",
            action="adopt",
            request_id="req-int-1",
            created_at=NOW,
        )
        await actions.append(action)
        assert await actions.list_for_task(item.task_id) == [action]
        assert action in await actions.list()

        feedback = PgFeedbackStore(session_factory)
        record = FeedbackRecord(
            id="fb-int-1",
            tenant_id="t-int",
            owner_uid="u-int",
            task_id=item.task_id,
            time_saved_hours=2.5,
            quality_rating=5,
            usefulness=4,
            suggestions="add an idempotency case",
            created_at=NOW,
        )
        await feedback.append(record)
        assert await feedback.list_for_task(item.task_id) == [record]
        assert record in await feedback.list()

        groups = PgScimGroupStore(session_factory)
        group = ScimGroup(
            group_id="sg-int-1",
            display_name="integration-group",
            members=("u1", "u2"),
            external_id="ext-1",
            created_at=NOW,
            updated_at=NOW,
        )
        assert await groups.get(group.group_id) is None
        assert await groups.save(group) == group
        assert await groups.get(group.group_id) == group
        assert await groups.by_display_name("integration-group") == group
        assert group in await groups.list_all()

        updated = group.model_copy(
            update={
                "display_name": "integration-group-renamed",
                "members": ("u2",),
                "updated_at": NOW,
            }
        )
        await groups.save(updated)
        loaded_group = await groups.get(group.group_id)
        assert loaded_group is not None
        assert loaded_group.display_name == "integration-group-renamed"
        assert loaded_group.members == ("u2",)

        duplicate = group.model_copy(
            update={"group_id": "sg-int-2", "display_name": "integration-group-renamed"}
        )
        with pytest.raises(Conflict):
            await groups.save(duplicate)

        assert await groups.delete(group.group_id) is True
        assert await groups.delete(group.group_id) is False
        assert await groups.get(group.group_id) is None
    finally:
        await _cleanup(session_factory)
        await engine.dispose()


async def test_bundle_transaction_is_atomic_for_pg_review_stores() -> None:
    from redis import asyncio as redis_asyncio

    _migrate()
    engine = create_engine(DSN or "")
    session_factory = create_session_factory(engine)
    redis = redis_asyncio.from_url(REDIS_URL or "", decode_responses=True)
    await _cleanup(session_factory)
    try:
        bundle = build_pg_api_bundle(
            APISettings(),
            session_factory=session_factory,
            redis=redis,
            clock=lambda: NOW,
        )
        assert bundle.review_items is not None
        assert bundle.review_actions is not None
        assert bundle.feedback is not None
        assert bundle.scim_groups is not None

        async with bundle.transaction():
            await bundle.tenants.save(
                Tenant(
                    id="t-int",
                    owner_uid="u-int",
                    display_name="t-int",
                    namespace="tidal-u-u-int",
                    quota=TenantQuota(),
                    created_at=NOW,
                )
            )

        committed_task = _task("task-int-commit")
        committed_item = _item(item_id="rv-int-commit", task_id=committed_task.id)
        async with bundle.transaction():
            await bundle.tasks.save(committed_task)
            await bundle.review_items.save(committed_item)
        assert await bundle.tasks.get(committed_task.id) is not None
        assert await bundle.review_items.get(committed_item.id) is not None

        rolled_task = _task("task-int-rollback")
        rolled_item = _item(item_id="rv-int-rollback", task_id=rolled_task.id)
        with pytest.raises(RuntimeError):
            async with bundle.transaction():
                await bundle.tasks.save(rolled_task)
                await bundle.review_items.save(rolled_item)
                raise RuntimeError("boom")
        assert await bundle.tasks.get(rolled_task.id) is None
        assert await bundle.review_items.get(rolled_item.id) is None

        # SCIM group writes use the same RepoBundle transaction binding.
        assert bundle.scim_groups is not None
        rolled_group = ScimGroup(
            group_id="sg-int-rolled",
            display_name="integration-rolled",
            members=(),
            created_at=NOW,
            updated_at=NOW,
        )
        with pytest.raises(RuntimeError):
            async with bundle.transaction():
                await bundle.scim_groups.save(rolled_group)
                raise RuntimeError("boom")
        assert await bundle.scim_groups.get(rolled_group.group_id) is None
    finally:
        await _cleanup(session_factory)
        await redis.aclose()
        await engine.dispose()