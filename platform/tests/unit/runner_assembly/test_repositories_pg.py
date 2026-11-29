"""PG runner repositories: optimistic lock, conversions, queue contract (E4-T8).

The production adapter lives in :mod:`services.runner.wiring.pg_metadata`; the
wiring module re-exports it.  These unit tests pin the contract without a
database; the real PG path is covered by ``tests/integration`` when a DSN is
configured.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from services.runner.models import RunMetadata
from services.runner.repositories_pg import (
    PgRunMetadataRepo,
    build_runner_repositories,
    build_session_factory,
)
from services.wiring.pg_convert import run_metadata_from_mapping, run_metadata_to_values
from tidal.adapters.pg_sql import DEQUEUE_FILL_SQL, DEQUEUE_HEADS_SQL
from tidal.errors import Conflict

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


def _meta(**overrides: Any) -> RunMetadata:
    data: dict[str, Any] = {
        "task_id": "t" * 32,
        "tenant_id": "tenant-1",
        "job_name": "tidal-tttttttt",
        "namespace": "tidal-u-tenant-1",
        "attempt": 1,
        "updated_at": NOW,
    }
    data.update(overrides)
    return RunMetadata(**data)


def _row(meta: RunMetadata) -> SimpleNamespace:
    return SimpleNamespace(**run_metadata_to_values(meta))


class _Result:
    def __init__(self, row: Any = None) -> None:
        self._row = row

    def first(self) -> Any:
        return self._row

    def scalar_one_or_none(self) -> Any:
        return self._row

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return [] if self._row is None else [self._row]


class _Begin:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *args: Any) -> bool:
        return False


class _Session:
    def __init__(self, *, row: Any = None, get_row: Any = None) -> None:
        self.row = row
        self.get_row = get_row
        self.statements: list[Any] = []

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    def begin(self) -> _Begin:
        return _Begin()

    async def get(self, _model: Any, _pk: Any) -> Any:
        return self.get_row

    async def execute(self, statement: Any) -> _Result:
        self.statements.append(statement)
        return _Result(self.row)


class _Factory:
    def __init__(self, session: _Session) -> None:
        self.session = session

    def __call__(self) -> _Session:
        return self.session


def test_conversion_round_trip_preserves_fields() -> None:
    meta = _meta(
        drain_reason="window_closing",
        drain_deadline_at=NOW + timedelta(minutes=5),
        last_heartbeat_at=NOW,
        checkpoint_uri="s3://bucket/ckpt",
        tokens_used=42,
    )
    values = run_metadata_to_values(meta)
    assert run_metadata_from_mapping(values) == meta


async def test_save_raises_conflict_when_lock_rejects() -> None:
    repo = PgRunMetadataRepo(_Factory(_Session(row=None)))  # type: ignore[arg-type]
    with pytest.raises(Conflict):
        await repo.save(_meta())


async def test_save_accepts_newer_row() -> None:
    repo = PgRunMetadataRepo(_Factory(_Session(row=("t" * 32,))))  # type: ignore[arg-type]
    await repo.save(_meta())


async def test_get_list_and_by_job_name_handle_empty_results() -> None:
    repo = PgRunMetadataRepo(_Factory(_Session()))  # type: ignore[arg-type]
    assert await repo.get("t" * 32) is None
    assert await repo.by_job_name("tidal-x") is None
    assert await repo.list_all() == []


async def test_mark_drain_and_heartbeat_update_metadata() -> None:
    meta = _meta()
    session = _Session(row=_row(meta), get_row=_row(meta))
    repo = PgRunMetadataRepo(_Factory(session))  # type: ignore[arg-type]
    drained = await repo.mark_drain(
        meta.task_id, "window", NOW + timedelta(seconds=30), NOW + timedelta(seconds=1)
    )
    assert drained is not None and drained.drain_reason == "window"
    heartbeat = await repo.record_heartbeat(
        meta.task_id,
        NOW + timedelta(seconds=2),
        5,
        120,
        3.5,
        NOW + timedelta(seconds=3),
    )
    assert heartbeat is not None and heartbeat.last_step == 5
    assert heartbeat.tokens_used == 120


async def test_mark_drain_returns_none_when_metadata_is_missing() -> None:
    repo = PgRunMetadataRepo(_Factory(_Session()))  # type: ignore[arg-type]
    assert (
        await repo.mark_drain("t" * 32, "drain", NOW + timedelta(seconds=5), NOW)
        is None
    )
    assert await repo.record_heartbeat("t" * 32, NOW, 1, 0, 0.0, NOW) is None


def test_runner_repository_bundle_uses_pg_adapters() -> None:
    class Factory:
        pass

    repos = build_runner_repositories(Factory(), claim_lease_s=15)  # type: ignore[arg-type]
    assert set(repos) == {"tasks", "queue", "meta", "audit", "usage"}
    assert isinstance(repos["meta"], PgRunMetadataRepo)


async def test_build_session_factory_constructs_engine() -> None:
    engine, factory = build_session_factory(
        "postgresql+asyncpg://tidal:tidal@localhost:5432/tidal"
    )
    assert engine is not None and callable(factory)
    await engine.dispose()


def test_queue_claim_contract_keeps_skip_locked() -> None:
    assert "FOR UPDATE SKIP LOCKED" in str(DEQUEUE_HEADS_SQL)
    assert "FOR UPDATE SKIP LOCKED" in str(DEQUEUE_FILL_SQL)