"""T08-10: artifact manifest verification."""

from __future__ import annotations

import hashlib
import json

from services.runner.artifacts import ArtifactCollector
from tests.conftest import make_task
from tests.unit.runner.conftest import FIXED_NOW, TASK_ID, InMemoryObjectReader
from tidal.errors import NotFound

BUCKET = "tidal-artifacts"


def _root(tenant_id: str = "10086", task_id: str = TASK_ID) -> str:
    return f"s3://{BUCKET}/tenants/{tenant_id}/{task_id}/artifacts"


def _task():
    return make_task(
        id=TASK_ID, tenant_id="10086", created_at=FIXED_NOW, updated_at=FIXED_NOW
    )


def _payload(manifest: dict, files: dict[str, bytes]) -> dict[str, bytes]:
    objects = {f"{_root()}/manifest.json": json.dumps(manifest).encode()}
    objects.update(files)
    return objects


def _manifest(files: list[dict]) -> dict:
    return {
        "task_id": TASK_ID,
        "tenant_id": "10086",
        "handler": "code_dev",
        "files": files,
        "created_at": "2026-11-22T21:00:00Z",
    }


def _collector(reader: InMemoryObjectReader, verify_files: bool = True):
    return ArtifactCollector(
        reader=reader,
        bucket=BUCKET,
        clock=lambda: FIXED_NOW,
        verify_files=verify_files,
    )


async def test_manifest_verified_and_result_uri_set() -> None:
    body = b"patch"
    uri = f"{_root()}/fix.patch"
    manifest = _manifest(
        [
            {
                "name": "fix.patch",
                "uri": uri,
                "size": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
            }
        ]
    )
    reader = InMemoryObjectReader(_payload(manifest, {uri: body}))
    result = await _collector(reader).collect(_task())
    assert result.valid is True
    assert result.result_uri == f"{_root()}/manifest.json"
    assert result.error is None


async def test_custom_tenant_prefix__scopes_artifact_root() -> None:
    body = b"patch"
    uri = f"s3://{BUCKET}/orgs/10086/{TASK_ID}/artifacts/fix.patch"
    manifest = _manifest(
        [
            {
                "name": "fix.patch",
                "uri": uri,
                "size": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
            }
        ]
    )
    reader = InMemoryObjectReader(
        {f"s3://{BUCKET}/orgs/10086/{TASK_ID}/artifacts/manifest.json": json.dumps(manifest).encode(), uri: body}
    )
    collector = ArtifactCollector(
        reader=reader,
        bucket=BUCKET,
        tenant_prefix="orgs",
        clock=lambda: FIXED_NOW,
    )
    result = await collector.collect(_task())
    assert result.valid is True
    assert result.result_uri == f"s3://{BUCKET}/orgs/10086/{TASK_ID}/artifacts/manifest.json"


async def test_missing_manifest_fails() -> None:
    reader = InMemoryObjectReader()
    result = await _collector(reader).collect(_task())
    assert result.valid is False
    assert result.error == "artifact_manifest_invalid"


async def test_sha_mismatch_fails() -> None:
    uri = f"{_root()}/fix.patch"
    manifest = _manifest(
        [
            {
                "name": "fix.patch",
                "uri": uri,
                "size": 5,
                "sha256": "0" * 64,
            }
        ]
    )
    reader = InMemoryObjectReader(_payload(manifest, {uri: b"patch"}))
    result = await _collector(reader).collect(_task())
    assert result.valid is False
    assert result.error == "artifact_manifest_invalid"


async def test_size_mismatch_fails() -> None:
    body = b"patch"
    uri = f"{_root()}/fix.patch"
    manifest = _manifest(
        [
            {
                "name": "fix.patch",
                "uri": uri,
                "size": 99,
                "sha256": hashlib.sha256(body).hexdigest(),
            }
        ]
    )
    reader = InMemoryObjectReader(_payload(manifest, {uri: body}))
    assert (await _collector(reader).collect(_task())).valid is False


async def test_cross_tenant_uri_rejected() -> None:
    body = b"patch"
    uri = "s3://tidal-artifacts/tenants/9999/other/artifacts/fix.patch"
    manifest = _manifest(
        [
            {
                "name": "fix.patch",
                "uri": uri,
                "size": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
            }
        ]
    )
    reader = InMemoryObjectReader(_payload(manifest, {uri: body}))
    result = await _collector(reader).collect(_task())
    assert result.valid is False
    assert "9999" not in (result.result_uri or "")


async def test_manifest_only_mode_skips_file_verification() -> None:
    manifest = _manifest([])
    reader = InMemoryObjectReader(_payload(manifest, {}))
    result = await _collector(reader, verify_files=False).collect(_task())
    assert result.valid is True
    assert reader.reads == [f"{_root()}/manifest.json"]


async def test_upstream_error_is_invalid() -> None:
    class Broken:
        async def get_bytes(self, uri: str) -> bytes:
            raise NotFound("gone")

    result = await ArtifactCollector(
        reader=Broken(), bucket=BUCKET, clock=lambda: FIXED_NOW
    ).collect(_task())
    assert result.valid is False