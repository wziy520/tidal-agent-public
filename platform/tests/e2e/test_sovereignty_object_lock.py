"""Real MinIO Object Lock evidence for the WORM audit backend (iter4-A1).

Gated by ``TIDAL_TEST_MINIO_URL``.  The drill creates a dedicated bucket with
COMPLIANCE default retention, writes an anchor-shaped object, and proves that
(a) identical writes are idempotent, (b) different content cannot overwrite,
and (c) deletion is refused by Object Lock while the object remains readable.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from services.apiserver.audit_anchor import MemoryWormStore, WormViolation
from tidal.adapters.s3 import LayeredWormStore, S3ObjectLockStore

pytestmark = pytest.mark.skipif(
    not os.environ.get("TIDAL_TEST_MINIO_URL"),
    reason="set TIDAL_TEST_MINIO_URL to run the Object Lock drill",
)


def _store() -> S3ObjectLockStore:
    return S3ObjectLockStore(
        os.environ["TIDAL_TEST_MINIO_URL"],
        f"tidal-worm-test-{uuid.uuid4().hex[:12]}",
        access_key=os.environ.get("TIDAL_TEST_MINIO_ACCESS_KEY", "tidal-test"),
        secret_key=os.environ.get("TIDAL_TEST_MINIO_SECRET_KEY", "tidal-test-secret"),
        retention_days=1,
    )


async def test_object_lock_compliance_refuses_delete_and_overwrite() -> None:
    store = _store()
    key = "audit-anchors/2026-11-22/anchor.json"
    body = b'{"root":"' + b"a" * 64 + b'","count":4}'
    retain_until = datetime.now(UTC) + timedelta(days=1)
    try:
        await store.ensure_bucket()
        assert store.bucket_lock_verified is True

        digest = await store.put_immutable(
            key,
            body,
            retain_until=retain_until,
            metadata={"anchor_id": "anchor-1", "root": "a" * 64},
        )
        assert await store.get(key) == body
        assert await store.put_immutable(
            key, body, retain_until=retain_until, metadata={"anchor_id": "anchor-1"}
        ) == digest
        with pytest.raises(WormViolation):
            await store.put_immutable(
                key, b"tampered", retain_until=retain_until, metadata={}
            )
        with pytest.raises(WormViolation, match="refused deletion"):
            await store.delete(key)
        assert await store.get(key) == body
    finally:
        await store.aclose()


async def test_layered_postgres_and_object_lock_keep_anchor_recoverable() -> None:
    object_lock = _store()
    hot = MemoryWormStore()
    layered = LayeredWormStore(hot, object_lock)
    key = "audit-anchors/2026-11-22/layered.json"
    try:
        await layered.put_immutable(
            key,
            b"layered-anchor",
            retain_until=datetime.now(UTC) + timedelta(days=1),
            metadata={"anchor_id": "layered"},
        )
        assert await layered.get(key) == b"layered-anchor"
        assert await layered.verify_mirror(key) is True
        with pytest.raises(WormViolation):
            await layered.delete(key)
        recovered = LayeredWormStore(MemoryWormStore(), object_lock)
        assert await recovered.get(key) == b"layered-anchor"
    finally:
        await object_lock.aclose()


@pytest.mark.skipif(
    not os.environ.get("TIDAL_TEST_PG_DSN"),
    reason="set TIDAL_TEST_PG_DSN to prove the PG+Object-Lock double layer",
)
async def test_postgres_and_object_lock_double_layer() -> None:
    from tidal.adapters.pg import create_engine, create_session_factory
    from tidal.adapters.pg_worm import PgWormStore

    engine = create_engine(os.environ["TIDAL_TEST_PG_DSN"])
    sessions = create_session_factory(engine)
    object_lock = _store()
    layered = LayeredWormStore(PgWormStore(sessions), object_lock)
    key = f"audit-anchors/2026-11-22/double-{uuid.uuid4().hex}.json"
    try:
        await layered.put_immutable(
            key,
            b"double-layer-anchor",
            retain_until=datetime.now(UTC) + timedelta(days=1),
            metadata={"anchor_id": "double"},
        )
        assert await layered.get(key) == b"double-layer-anchor"
        assert await layered.verify_mirror(key) is True
        with pytest.raises(WormViolation):
            await layered.delete(key)
        with pytest.raises(WormViolation):
            await object_lock.delete(key)
        pg_copy = PgWormStore(sessions)
        assert await pg_copy.get(key) == b"double-layer-anchor"
    finally:
        await object_lock.aclose()
        await engine.dispose()