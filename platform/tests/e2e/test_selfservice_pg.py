"""Real PostgreSQL round-trip for the E6b self-service tables.

Skipped unless ``TIDAL_TEST_PG_DSN`` points at a database where the Alembic
head (0007_selfservice) can be applied.
"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from services.apiserver.repository.pg_selfservice import (
    PgMcpConfigStore,
    PgPatStore,
)
from tidal.adapters.pg import create_session_factory
from tidal.errors import Conflict
from tidal.selfservice import PersonalAccessToken, UserConnectorConfig

DSN = os.environ.get("TIDAL_TEST_PG_DSN")
PLATFORM = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)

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
            "head",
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


@pytest.fixture
async def sessions():
    engine = create_async_engine(DSN or "")
    try:
        yield create_session_factory(engine)
    finally:
        await engine.dispose()


async def _clean(sessions) -> None:
    async with sessions() as session:
        await session.execute(
            text("DELETE FROM personal_access_token WHERE owner_uid LIKE 'e6b-%'")
        )
        await session.execute(
            text("DELETE FROM user_connector_config WHERE owner_uid LIKE 'e6b-%'")
        )
        await session.commit()


def _token(pat_id: str = "e6b-pat-1") -> PersonalAccessToken:
    return PersonalAccessToken(
        id=pat_id,
        owner_uid="e6b-user",
        name="e2e",
        token_hash=f"hash-{pat_id}",
        scopes=("tasks:read", "tasks:write"),
        tenant_id="t-e6b",
        role="employee",
        expires_at=NOW + timedelta(days=30),
        created_at=NOW,
    )


def _config(config_id: str = "e6b-cfg-1") -> UserConnectorConfig:
    return UserConnectorConfig(
        id=config_id,
        owner_uid="e6b-user",
        connector_id="A01",
        credential_id="cred-1",
        allowed_tools=("list_repos",),
        defaults={"ref": "main"},
        created_at=NOW,
        updated_at=NOW,
    )


async def test_pat_store_round_trip(sessions) -> None:
    await _clean(sessions)
    store = PgPatStore(sessions)
    record = _token()
    await store.create(record)
    assert await store.get(record.id) == record
    assert await store.get_by_hash(record.token_hash) == record

    used = record.used(NOW + timedelta(minutes=1))
    await store.save(used)
    assert (await store.get(record.id)).last_used_at == used.last_used_at

    listed = await store.list_by_owner("e6b-user")
    assert [row.id for row in listed] == [record.id]

    revoked = await store.revoke(record.id, owner_uid="different", now=NOW)
    assert revoked is None
    revoked = await store.revoke(record.id, owner_uid="e6b-user", now=NOW)
    assert revoked is not None and revoked.revoked
    assert await store.revoke_prefix("e6b-user", reason="offboard", now=NOW) == 0

    with pytest.raises(Conflict):
        await store.create(_token("e6b-pat-2").model_copy(update={"token_hash": record.token_hash}))


async def test_pat_revoke_prefix(sessions) -> None:
    await _clean(sessions)
    store = PgPatStore(sessions)
    await store.create(_token("e6b-pat-a"))
    await store.create(
        _token("e6b-pat-b").model_copy(update={"token_hash": "hash-e6b-pat-b"})
    )
    assert await store.revoke_prefix("e6b-user", reason="offboard", now=NOW) == 2
    assert all(row.revoked for row in await store.list_by_owner("e6b-user"))


async def test_connector_config_round_trip_and_uniqueness(sessions) -> None:
    await _clean(sessions)
    store = PgMcpConfigStore(sessions)
    config = _config()
    await store.save(config)
    assert await store.get(config.id) == config
    assert await store.get_by_connector("e6b-user", "A01") == config

    updated = config.updated_with(
        now=NOW + timedelta(minutes=5),
        credential_id=None,
        allowed_tools=("list_repos", "get_file"),
        defaults={"ref": "develop"},
    )
    await store.save(updated)
    assert (await store.get(config.id)).allowed_tools == (
        "list_repos",
        "get_file",
    )

    with pytest.raises(Conflict):
        await store.save(
            config.model_copy(update={"id": "e6b-cfg-2", "allowed_tools": ()})
        )

    await store.delete(config.id)
    assert await store.get(config.id) is None