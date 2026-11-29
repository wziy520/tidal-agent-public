from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from tidal.adapters.s3 import (
    CHECKPOINT_PREFIX,
    LocalCheckpointStore,
    S3CheckpointStore,
    sign_v4,
)
from tidal.errors import NotFound, UpstreamError, ValidationError


def test_sign_v4__aws_documented_get_object_vector():
    headers = sign_v4(
        "GET",
        "https://examplebucket.s3.amazonaws.com/test.txt",
        body=b"",
        now=datetime(2013, 5, 24, tzinfo=UTC),
        access_key="AKIAIOSFODNN7EXAMPLE",
        secret_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        region="us-east-1",
        extra_headers={"range": "bytes=0-9"},
    )
    assert (
        "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
        in headers["authorization"]
    )
    assert headers["x-amz-date"] == "20130524T000000Z"
    assert headers["x-amz-content-sha256"] == (
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    )
    assert "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date" in headers[
        "authorization"
    ]


def test_sign_v4__put_payload_hash_changes():
    first = sign_v4(
        "PUT",
        "https://s3.example/bucket/key",
        body=b"a",
        now=datetime(2026, 11, 22, tzinfo=UTC),
        access_key="AK",
        secret_key="SK",
    )
    second = sign_v4(
        "PUT",
        "https://s3.example/bucket/key",
        body=b"b",
        now=datetime(2026, 11, 22, tzinfo=UTC),
        access_key="AK",
        secret_key="SK",
    )
    assert first["authorization"] != second["authorization"]
    assert first["x-amz-content-sha256"] != second["x-amz-content-sha256"]


@pytest.mark.asyncio
async def test_local_store__put_get_roundtrip(tmp_path):
    store = LocalCheckpointStore(tmp_path)
    uri = await store.put("task-1", 3, b"checkpoint")
    assert uri.startswith("file://")
    assert "task-1" in uri and "3" in uri
    assert await store.get(uri) == b"checkpoint"


@pytest.mark.asyncio
async def test_local_store__overwrite(tmp_path):
    store = LocalCheckpointStore(tmp_path)
    uri = await store.put("task-1", 1, b"old")
    assert await store.put("task-1", 1, b"new") == uri
    assert await store.get(uri) == b"new"


@pytest.mark.asyncio
async def test_local_store__missing__not_found(tmp_path):
    store = LocalCheckpointStore(tmp_path)
    with pytest.raises(NotFound):
        await store.get("file://" + str(tmp_path / "nope.bin"))


@pytest.mark.asyncio
async def test_local_store__path_traversal__validation_error(tmp_path):
    store = LocalCheckpointStore(tmp_path / "root")
    with pytest.raises(ValidationError):
        await store.put("../escape", 1, b"x")
    with pytest.raises(ValidationError):
        await store.put("task", -1, b"x")
    with pytest.raises(ValidationError):
        await store.get(f"file://{tmp_path}/outside.bin")


@pytest.mark.asyncio
async def test_local_store__artifact_roundtrip(tmp_path):
    store = LocalCheckpointStore(tmp_path)
    uri = await store.put_artifact("tenant-1", "task-1", "report.json", b"{}")
    assert await store.get(uri) == b"{}"
    with pytest.raises(ValidationError):
        await store.put_artifact("tenant-1", "task-1", "../x", b"{}")


@pytest.mark.asyncio
async def test_s3_store__put_signs_and_returns_uri():
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = request.content
        return httpx.Response(200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    store = S3CheckpointStore(
        "http://minio:9000",
        "tidal-artifacts",
        access_key="AK",
        secret_key="SK",
        client=client,
        clock=lambda: datetime(2026, 11, 22, tzinfo=UTC),
    )
    uri = await store.put("task-1", 2, b"blob")
    assert uri == f"s3://tidal-artifacts/{CHECKPOINT_PREFIX}/task-1/00000002.bin"
    assert seen["method"] == "PUT"
    assert str(seen["url"]).endswith("/tidal-artifacts/checkpoints/task-1/00000002.bin")
    assert seen["auth"] and "AWS4-HMAC-SHA256" in str(seen["auth"])
    assert seen["body"] == b"blob"
    await store.aclose()


@pytest.mark.asyncio
async def test_s3_store__get_roundtrip():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        return httpx.Response(200, content=b"payload")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    store = S3CheckpointStore(
        "http://minio:9000", "bucket", client=client
    )
    uri = "s3://bucket/checkpoints/task-1/00000001.bin"
    assert await store.get(uri) == b"payload"
    await store.aclose()


@pytest.mark.asyncio
async def test_s3_store__unsigned_when_no_credentials():
    captured: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    store = S3CheckpointStore("http://minio:9000", "bucket", client=client)
    await store.put("task-1", 1, b"x")
    assert captured["auth"] is None
    await store.aclose()


@pytest.mark.asyncio
async def test_s3_store__http_errors_mapped():
    def not_found(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(not_found))
    store = S3CheckpointStore("http://minio:9000", "bucket", client=client)
    with pytest.raises(NotFound):
        await store.get("s3://bucket/key")
    with pytest.raises(UpstreamError):
        await store.put("task-1", 1, b"x")
    await store.aclose()


@pytest.mark.asyncio
async def test_s3_store__invalid_uri_and_bucket():
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    store = S3CheckpointStore("http://minio:9000", "bucket", client=client)
    with pytest.raises(ValidationError):
        await store.get("http://minio:9000/bucket/key")
    with pytest.raises(ValidationError):
        await store.get("s3://other-bucket/key")
    with pytest.raises(ValidationError):
        await store.put("../escape", 1, b"x")
    await store.aclose()


@pytest.mark.asyncio
async def test_s3_store__artifact_upload():
    def handler(request: httpx.Request) -> httpx.Response:
        assert b"artifact" in request.content
        return httpx.Response(200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    store = S3CheckpointStore("http://minio:9000", "bucket", client=client)
    uri = await store.put_artifact("tenant-1", "task-1", "result.json", b"artifact")
    assert uri == "s3://bucket/artifacts/tenant-1/task-1/result.json"
    await store.aclose()


def test_sign_v4__naive_time__validation_error():
    with pytest.raises(ValidationError):
        sign_v4(
            "GET",
            "https://example.com/x",
            now=datetime(2026, 1, 1),
            access_key="AK",
            secret_key="SK",
        )


def test_sign_v4__url_without_host__validation_error():
    with pytest.raises(ValidationError):
        sign_v4(
            "GET",
            "not-a-url",
            now=datetime(2026, 1, 1, tzinfo=UTC),
            access_key="AK",
            secret_key="SK",
        )


@pytest.mark.asyncio
async def test_s3_store__invalid_endpoint__validation_error():
    with pytest.raises(ValidationError):
        S3CheckpointStore("ftp://nope", "bucket")


@pytest.mark.asyncio
async def test_s3_store__uri_without_key__validation_error():
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    store = S3CheckpointStore("http://minio:9000", "bucket", client=client)
    with pytest.raises(ValidationError):
        await store.get("s3://bucket/")
    await store.aclose()


@pytest.mark.asyncio
async def test_s3_store__owned_client_close():
    store = S3CheckpointStore("http://minio:9000", "bucket")
    await store.aclose()

@pytest.mark.asyncio
async def test_local_store__unsupported_uri_scheme(tmp_path):
    store = LocalCheckpointStore(tmp_path)
    with pytest.raises(ValidationError):
        await store.get("http://minio:9000/bucket/key")


@pytest.mark.asyncio
async def test_s3_store__get_server_error_mapped():
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(500))
    )
    store = S3CheckpointStore("http://minio:9000", "bucket", client=client)
    with pytest.raises(UpstreamError):
        await store.get("s3://bucket/key")
    await store.aclose()
