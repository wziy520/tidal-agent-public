"""Production API bundle: review/feedback/SCIM stores never fall back to memory."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from services.apiserver.app import create_app
from services.apiserver.repository.review import (
    MemoryFeedbackStore,
    MemoryReviewActionStore,
    MemoryReviewItemStore,
)
from services.wiring.production import build_pg_api_bundle
from tests.unit.apiserver.conftest import make_settings
from tidal.adapters.pg import (
    PgFeedbackStore,
    PgReviewActionStore,
    PgReviewItemStore,
    PgScimGroupStore,
)
from tidal.adapters.scim import MemoryScimGroupStore

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)


class _UnusedSessionFactory:
    """Construction-time probe: repositories must not connect eagerly."""

    def __call__(self) -> Any:  # pragma: no cover - a connection is a bug here
        raise AssertionError("production bundle must not connect at construction")


class _UnusedRedis:
    """Only ``register_script`` runs while the bundle is assembled."""

    def register_script(self, script: str):  # noqa: ARG002
        return lambda *args, **kwargs: None  # pragma: no cover - never called


def test_pg_api_bundle_wires_pg_review_feedback_and_scim_stores() -> None:
    session_factory = _UnusedSessionFactory()
    bundle = build_pg_api_bundle(
        make_settings(),
        session_factory=session_factory,
        redis=_UnusedRedis(),
        clock=lambda: NOW,
    )
    assert isinstance(bundle.review_items, PgReviewItemStore)
    assert isinstance(bundle.review_actions, PgReviewActionStore)
    assert isinstance(bundle.feedback, PgFeedbackStore)
    assert isinstance(bundle.scim_groups, PgScimGroupStore)
    forbidden = (
        MemoryReviewItemStore,
        MemoryReviewActionStore,
        MemoryFeedbackStore,
        MemoryScimGroupStore,
    )
    for name in ("review_items", "review_actions", "feedback", "scim_groups"):
        store = getattr(bundle, name)
        assert store is not None
        assert not isinstance(store, forbidden), f"{name} fell back to memory"


def test_create_app_keeps_the_pg_stores_from_the_bundle() -> None:
    bundle = build_pg_api_bundle(
        make_settings(),
        session_factory=_UnusedSessionFactory(),
        redis=_UnusedRedis(),
        clock=lambda: NOW,
    )
    app = create_app(make_settings(), bundle)
    repos = app.state.repos
    assert repos.review_items is bundle.review_items
    assert repos.review_actions is bundle.review_actions
    assert repos.feedback is bundle.feedback
    assert repos.scim_groups is bundle.scim_groups


def test_session_factory_upgrades_missing_api_stores_to_pg() -> None:
    """``_with_api_stores`` must prefer PG over memory when a factory exists."""

    from services.apiserver.repository.memory import memory_bundle

    bundle = memory_bundle()
    app = create_app(
        make_settings(), bundle, session_factory=_UnusedSessionFactory()
    )
    repos = app.state.repos
    # The memory bundle already owns its review stores; only the missing SCIM
    # store is upgraded to PG.  Production uses build_pg_api_bundle above.
    assert repos.review_items is bundle.review_items
    assert isinstance(repos.scim_groups, PgScimGroupStore)