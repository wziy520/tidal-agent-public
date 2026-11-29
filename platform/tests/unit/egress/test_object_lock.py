"""Iter4-A1: S3 Object Lock WORM store and PG+Object-Lock layering."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from services.apiserver.audit_anchor import MemoryWormStore, WormViolation
from tidal.adapters.s3 import (
    LayeredWormStore,
    S3ObjectLockStore,
    WormMirrorConfig,
    build_layered_worm_store,
    worm_mirror_from_env,
)

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
LOCK_XML = (
    "<ObjectLockConfiguration>"
    "<ObjectLockEnabled>Enabled</ObjectLockEnabled>"
    "<Rule><DefaultRetention><Mode>COMPLIANCE</Mode><Days>1095</Days>"
    "</DefaultRetention></Rule></ObjectLockConfiguration>"
)


class FakeS3:
    """Minimal Object Lock aware S3 endpoint (SigV4 headers are not verified)."""

    def __init__(self, *, lock_mode: str = "COMPLIANCE") -> None:
        self.objects: dict[str, dict[str, object]] = {}
        self.versions: dict[str, int] = {}
        self.lock_mode = lock_mode
        self.fail_put_with = 0
        self.bucket_created = False
        self.delete_attempts: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert "authorization" in {key.lower() for key in request.headers}
        path = urlsplit(str(request.url)).path
        query = parse_qs(urlsplit(str(request.url)).query, keep_blank_values=True)
        segments = [item for item in path.split("/") if item]
        if "object-lock" in query:
            if request.method == "PUT":
                return httpx.Response(200)
            return httpx.Response(
                200,
                text=LOCK_XML.replace("COMPLIANCE", self.lock_mode)
                if self.lock_mode != "COMPLIANCE"
                else LOCK_XML,
                headers={"content-type": "application/xml"},
            )
        if len(segments) == 1 and request.method == "PUT":
            self.bucket_created = True
            assert request.headers["x-amz-bucket-object-lock-enabled"] == "true"
            return httpx.Response(200)
        key = "/".join(segments[1:])
        if request.method == "HEAD":
            record = self.objects.get(key)
            if record is None:
                return httpx.Response(404)
            return httpx.Response(
                200,
                headers={
                    "x-amz-meta-sha256": str(record["sha256"]),
                    "x-amz-version-id": str(record["version_id"]),
                },
            )
        if request.method == "PUT":
            if self.fail_put_with:
                return httpx.Response(self.fail_put_with)
            if key in self.objects and request.headers.get("if-none-match") == "*":
                return httpx.Response(412)
            self.versions[key] = self.versions.get(key, 0) + 1
            self.objects[key] = {
                "body": request.content,
                "sha256": hashlib.sha256(request.content).hexdigest(),
                "version_id": f"v{self.versions[key]}",
                "mode": request.headers.get("x-amz-object-lock-mode"),
                "retain": request.headers.get("x-amz-object-lock-retain-until-date"),
                "metadata": {
                    name.removeprefix("x-amz-meta-"): value
                    for name, value in request.headers.items()
                    if name.lower().startswith("x-amz-meta-")
                },
            }
            return httpx.Response(
                200, headers={"x-amz-version-id": str(self.objects[key]["version_id"])}
            )
        if request.method == "GET":
            record = self.objects.get(key)
            if record is None:
                return httpx.Response(404)
            return httpx.Response(
                200,
                content=record["body"],
                headers={
                    "x-amz-meta-sha256": str(record["sha256"]),
                    "x-amz-version-id": str(record["version_id"]),
                },
            )
        if request.method == "DELETE":
            self.delete_attempts.append(key)
            if "versionId" not in query:
                return httpx.Response(204)
            return httpx.Response(403, text="<Error><Code>AccessDenied</Code></Error>")
        return httpx.Response(500)


def store(handler: FakeS3, **overrides) -> S3ObjectLockStore:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    values = {
        "endpoint": "http://minio.corp.internal:9000",
        "bucket": "tidal-audit-worm",
        "access_key": "AK",
        "secret_key": "SK",
        "client": client,
        "clock": lambda: NOW,
        "retention_days": 30,
    }
    values.update(overrides)
    return S3ObjectLockStore(**values)


async def test_ensure_bucket_creates_with_object_lock_and_verifies_compliance() -> None:
    handler = FakeS3()
    s3 = store(handler)
    await s3.ensure_bucket()
    assert handler.bucket_created is True
    assert s3.bucket_lock_verified is True


async def test_ensure_bucket_rejects_bucket_without_compliance_default() -> None:
    handler = FakeS3(lock_mode="GOVERNANCE")
    s3 = store(handler)
    with pytest.raises(WormViolation):
        await s3.ensure_bucket()


async def test_put_immutable_sets_compliance_retention_and_metadata() -> None:
    handler = FakeS3()
    s3 = store(handler)
    retain_until = NOW + timedelta(days=30)
    digest = await s3.put_immutable(
        "audit-anchors/2026-11-22/a.json",
        b'{"root":"abc"}',
        retain_until=retain_until,
        metadata={"anchor_id": "a-1", "root": "abc"},
    )
    record = handler.objects["audit-anchors/2026-11-22/a.json"]
    assert digest == hashlib.sha256(b'{"root":"abc"}').hexdigest()
    assert record["mode"] == "COMPLIANCE"
    assert record["retain"] == "2026-12-22T12:00:00Z"
    assert record["metadata"]["anchor-id"] == "a-1"
    assert await s3.get("audit-anchors/2026-11-22/a.json") == b'{"root":"abc"}'


async def test_same_content_is_idempotent_but_overwrite_is_rejected() -> None:
    handler = FakeS3()
    s3 = store(handler)
    key = "audit-anchors/day/a.json"
    first = await s3.put_immutable(
        key, b"body", retain_until=NOW + timedelta(days=1), metadata={}
    )
    second = await s3.put_immutable(
        key, b"body", retain_until=NOW + timedelta(days=1), metadata={}
    )
    assert first == second
    with pytest.raises(WormViolation):
        await s3.put_immutable(
            key, b"tampered", retain_until=NOW + timedelta(days=1), metadata={}
        )
    assert await s3.get(key) == b"body"


async def test_conditional_put_conflict_is_a_worm_violation() -> None:
    handler = FakeS3()
    handler.fail_put_with = 412
    s3 = store(handler)
    with pytest.raises(WormViolation):
        await s3.put_immutable(
            "audit-anchors/day/a.json",
            b"body",
            retain_until=NOW + timedelta(days=1),
            metadata={},
        )


async def test_delete_is_refused_by_object_lock_and_object_stays_readable() -> None:
    handler = FakeS3()
    s3 = store(handler)
    key = "audit-anchors/day/a.json"
    await s3.put_immutable(
        key, b"body", retain_until=NOW + timedelta(days=1), metadata={}
    )
    with pytest.raises(WormViolation):
        await s3.delete(key)
    assert handler.delete_attempts == [key]
    assert await s3.get(key) == b"body"


async def test_delete_of_missing_object_never_silently_succeeds() -> None:
    s3 = store(FakeS3())
    with pytest.raises(WormViolation):
        await s3.delete("audit-anchors/day/missing.json")


async def test_get_detects_tampered_object_body() -> None:
    handler = FakeS3()
    s3 = store(handler)
    key = "audit-anchors/day/a.json"
    await s3.put_immutable(
        key, b"body", retain_until=NOW + timedelta(days=1), metadata={}
    )
    handler.objects[key]["body"] = b"tampered"
    with pytest.raises(WormViolation):
        await s3.get(key)


async def test_unknown_bucket_lock_configuration_fails_closed() -> None:
    handler = FakeS3()
    handler.bucket_created = True
    handler_response = handler

    def handler_without_lock(request: httpx.Request) -> httpx.Response:
        if "object-lock" in request.url.query.decode():
            return httpx.Response(404)
        return handler_response(request)

    s3 = store(handler_without_lock)
    with pytest.raises(WormViolation):
        await s3.ensure_bucket()


async def test_layered_store_writes_both_and_reads_fallback() -> None:
    handler = FakeS3()
    memory = MemoryWormStore()
    object_lock = store(handler)
    layered = LayeredWormStore(memory, object_lock)
    retain = NOW + timedelta(days=1)
    await layered.put_immutable("k", b"body", retain_until=retain, metadata={"a": "b"})
    assert await memory.get("k") == b"body"
    assert await object_lock.get("k") == b"body"
    assert await layered.get("k") == b"body"
    assert await layered.exists("k") is True

    # The mirror alone can recover the anchor if the hot store is lost.
    fallback = LayeredWormStore(MemoryWormStore(), object_lock)
    assert await fallback.get("k") == b"body"

    with pytest.raises(WormViolation):
        await layered.delete("k")
    assert await layered.get("k") == b"body"


async def test_layered_store_fails_closed_when_mirror_fails() -> None:
    class FailingMirror:
        async def put_immutable(self, *args, **kwargs):  # noqa: ANN002, ANN003
            raise RuntimeError("mirror down")

        async def get(self, key):  # noqa: ANN001, ARG002
            return None

        async def delete(self, key):  # noqa: ANN001, ARG002
            raise WormViolation("locked")

        async def exists(self, key):  # noqa: ANN001, ARG002
            return False

    layered = LayeredWormStore(MemoryWormStore(), FailingMirror())
    with pytest.raises(Exception, match="mirror"):
        await layered.put_immutable(
            "k", b"body", retain_until=NOW + timedelta(days=1), metadata={}
        )


def test_worm_mirror_from_env_is_opt_in() -> None:
    assert worm_mirror_from_env({}) is None
    config = worm_mirror_from_env(
        {
            "TIDAL_AUDIT_WORM_S3_ENDPOINT": "http://minio.corp.internal:9000",
            "TIDAL_AUDIT_WORM_BUCKET": "audit-lock",
            "TIDAL_AUDIT_WORM_ACCESS_KEY": "AK",
            "TIDAL_AUDIT_WORM_SECRET_KEY": "SK",
            "TIDAL_AUDIT_WORM_RETENTION_DAYS": "365",
        }
    )
    assert isinstance(config, WormMirrorConfig)
    assert config.bucket == "audit-lock"
    assert config.retention_days == 365


def test_build_layered_worm_store_returns_primary_when_disabled() -> None:
    primary = MemoryWormStore()
    assert build_layered_worm_store(primary, {}) is primary


def test_build_layered_worm_store_layers_when_configured() -> None:
    layered = build_layered_worm_store(
        MemoryWormStore(),
        {
            "TIDAL_AUDIT_WORM_S3_ENDPOINT": "http://minio.corp.internal:9000",
            "TIDAL_AUDIT_WORM_ACCESS_KEY": "AK",
            "TIDAL_AUDIT_WORM_SECRET_KEY": "SK",
        },
    )
    assert isinstance(layered, LayeredWormStore)


def test_mirror_config_rejects_invalid_retention() -> None:
    with pytest.raises(ValueError):
        worm_mirror_from_env(
            {
                "TIDAL_AUDIT_WORM_S3_ENDPOINT": "http://minio:9000",
                "TIDAL_AUDIT_WORM_RETENTION_DAYS": "0",
            }
        )


def test_put_rejects_naive_retention() -> None:
    import asyncio

    s3 = store(FakeS3())
    with pytest.raises(Exception, match="timezone-aware"):
        asyncio.run(
            s3.put_immutable(
                "k", b"body", retain_until=datetime(2026, 11, 22), metadata={}
            )
        )


def test_signature_contains_conditional_put_header() -> None:
    from datetime import datetime as dt

    from tidal.adapters.s3 import sign_v4

    headers = sign_v4(
        "PUT",
        "http://minio:9000/bucket/key",
        body=b"x",
        now=dt(2026, 11, 22, tzinfo=UTC),
        access_key="AK",
        secret_key="SK",
        extra_headers={"if-none-match": "*"},
    )
    assert "if-none-match" in headers["authorization"]