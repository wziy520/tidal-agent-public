"""Checkpoint/artifact stores and the S3 Object Lock WORM mirror.

``LocalCheckpointStore`` is the development fallback (filesystem, path-traversal
safe).  ``S3CheckpointStore`` talks to any S3-compatible endpoint over httpx
and signs requests with SigV4 using only the standard library.
``S3ObjectLockStore`` is the compliance WORM backend: objects are written with
``COMPLIANCE`` retention, overwrites use ``If-None-Match: *`` and deletes are
verified to be refused by the object-lock layer.  ``LayeredWormStore`` keeps
the PostgreSQL append-only copy and the Object Lock copy in lockstep so the
audit anchor is durable in two independent media.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urlsplit
from xml.etree import ElementTree

import httpx

from services.apiserver.audit_anchor import WormViolation
from tidal.errors import NotFound, UpstreamError, ValidationError

CHECKPOINT_PREFIX = "checkpoints"
ARTIFACT_PREFIX = "artifacts"
DEFAULT_REGION = "us-east-1"
DEFAULT_WORM_BUCKET = "tidal-audit-worm"
DEFAULT_WORM_RETENTION_DAYS = 1095
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_WORM_KEY_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
_METADATA_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_LOCK_MODES = frozenset({"COMPLIANCE"})
_SERVICE = "s3"
_ALGORITHM = "AWS4-HMAC-SHA256"


def _validate_segment(value: str, field: str) -> str:
    if not isinstance(value, str) or not _SEGMENT_RE.match(value):
        raise ValidationError(f"invalid {field}: {value!r}")
    return value


def _validate_step(step: int) -> int:
    if not isinstance(step, int) or step < 0:
        raise ValidationError("checkpoint step must be a non-negative integer")
    return step


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode(), hashlib.sha256).digest()


def _canonical_uri(url: str) -> str:
    path = urlsplit(url).path or "/"
    return quote(path, safe="/~")


def _canonical_query(url: str) -> str:
    pairs = sorted(parse_qsl(urlsplit(url).query, keep_blank_values=True))
    return "&".join(f"{quote(k, safe='~')}={quote(v, safe='~')}" for k, v in pairs)


def sign_v4(
    method: str,
    url: str,
    body: bytes = b"",
    *,
    now: datetime,
    access_key: str,
    secret_key: str,
    region: str = DEFAULT_REGION,
    service: str = _SERVICE,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return SigV4 headers (including Authorization) for one request."""

    if now.tzinfo is None or now.utcoffset() is None:
        raise ValidationError("signing time must be timezone-aware")
    amz_date = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    datestamp = amz_date[:8]
    parsed = urlsplit(url)
    if not parsed.netloc:
        raise ValidationError(f"invalid URL for signing: {url!r}")
    host = parsed.netloc
    payload_hash = _sha256_hex(body)
    headers = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    for name, value in (extra_headers or {}).items():
        headers[name.lower()] = value.strip()
    signed_headers = ";".join(sorted(headers))
    canonical_headers = "".join(
        f"{name}:{headers[name]}\n" for name in sorted(headers)
    )
    canonical_request = "\n".join(
        [
            method.upper(),
            _canonical_uri(url),
            _canonical_query(url),
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )
    scope = f"{datestamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        [_ALGORITHM, amz_date, scope, _sha256_hex(canonical_request.encode())]
    )
    key = _hmac(f"AWS4{secret_key}".encode(), datestamp)
    key = _hmac(key, region)
    key = _hmac(key, service)
    key = _hmac(key, "aws4_request")
    signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = (
        f"{_ALGORITHM} Credential={access_key}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return headers


def _write_atomic(path: Path, blob: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_bytes(blob)
    os.replace(temporary, path)


def _read_bytes(path: Path) -> bytes:
    return path.read_bytes()


class LocalCheckpointStore:
    """Filesystem-backed CheckpointStore for development and tests."""

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root).expanduser().resolve()
        self._root.mkdir(parents=True, exist_ok=True)

    def _path(self, *segments: str) -> Path:
        candidate = self._root.joinpath(*segments).resolve()
        if candidate != self._root and self._root not in candidate.parents:
            raise ValidationError("path escapes checkpoint root")
        return candidate

    def _checkpoint_path(self, task_id: str, step: int) -> Path:
        _validate_segment(task_id, "task_id")
        _validate_step(step)
        return self._path(CHECKPOINT_PREFIX, task_id, f"{step:08d}.bin")

    async def put(self, task_id: str, step: int, blob: bytes) -> str:
        path = self._checkpoint_path(task_id, step)
        await asyncio.to_thread(_write_atomic, path, blob)
        return f"file://{path}"

    def _from_uri(self, uri: str) -> Path:
        parsed = urlsplit(uri)
        if parsed.scheme != "file" or not parsed.path:
            raise ValidationError(f"unsupported checkpoint uri: {uri!r}")
        path = Path(unquote(parsed.path)).resolve()
        if path != self._root and self._root not in path.parents:
            raise ValidationError("uri escapes checkpoint root")
        return path

    async def get(self, uri: str) -> bytes:
        path = self._from_uri(uri)
        if not path.is_file():
            raise NotFound(f"checkpoint not found: {uri}")
        return await asyncio.to_thread(_read_bytes, path)

    def _artifact_path(
        self, tenant_id: str, task_id: str, name: str
    ) -> Path:
        _validate_segment(tenant_id, "tenant_id")
        _validate_segment(task_id, "task_id")
        _validate_segment(name, "artifact name")
        return self._path(ARTIFACT_PREFIX, tenant_id, task_id, name)

    async def put_artifact(
        self, tenant_id: str, task_id: str, name: str, blob: bytes
    ) -> str:
        path = self._artifact_path(tenant_id, task_id, name)
        await asyncio.to_thread(_write_atomic, path, blob)
        return f"file://{path}"


class S3CheckpointStore:
    """S3-compatible store; unsigned mode when credentials are absent."""

    def __init__(
        self,
        endpoint: str,
        bucket: str,
        *,
        access_key: str = "",
        secret_key: str = "",
        region: str = DEFAULT_REGION,
        client: httpx.AsyncClient | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not endpoint.startswith(("http://", "https://")):
            raise ValidationError(f"invalid S3 endpoint: {endpoint!r}")
        self._endpoint = endpoint.rstrip("/")
        self._bucket = _validate_segment(bucket, "bucket")
        self._access_key = access_key
        self._secret_key = secret_key
        self._region = region
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=30.0, trust_env=False)
        self._clock = clock or (lambda: datetime.now(UTC))

    def _url(self, key: str) -> str:
        return f"{self._endpoint}/{self._bucket}/{key}"

    def _signed_headers(self, method: str, url: str, body: bytes) -> dict[str, str]:
        if not (self._access_key and self._secret_key):
            return {}
        return sign_v4(
            method,
            url,
            body,
            now=self._clock(),
            access_key=self._access_key,
            secret_key=self._secret_key,
            region=self._region,
        )

    async def _put_key(self, key: str, blob: bytes) -> str:
        url = self._url(key)
        response = await self._client.put(
            url, content=blob, headers=self._signed_headers("PUT", url, blob)
        )
        if response.status_code >= 300:
            raise UpstreamError(
                f"S3 PUT {key} failed with status {response.status_code}"
            )
        return f"s3://{self._bucket}/{key}"

    async def put(self, task_id: str, step: int, blob: bytes) -> str:
        _validate_segment(task_id, "task_id")
        _validate_step(step)
        key = f"{CHECKPOINT_PREFIX}/{task_id}/{step:08d}.bin"
        return await self._put_key(key, blob)

    def _parse_uri(self, uri: str) -> str:
        parsed = urlsplit(uri)
        if parsed.scheme != "s3" or parsed.netloc != self._bucket:
            raise ValidationError(f"uri does not belong to bucket {self._bucket!r}")
        key = unquote(parsed.path.lstrip("/"))
        if not key:
            raise ValidationError("uri is missing an object key")
        return key

    async def get_bytes(self, uri: str) -> bytes:
        """Reader-protocol alias used by the artifact collector/review cache."""

        return await self.get(uri)

    async def get(self, uri: str) -> bytes:
        key = self._parse_uri(uri)
        url = self._url(key)
        response = await self._client.get(url, headers=self._signed_headers("GET", url, b""))
        if response.status_code == 404:
            raise NotFound(f"object not found: {uri}")
        if response.status_code >= 300:
            raise UpstreamError(
                f"S3 GET {key} failed with status {response.status_code}"
            )
        return response.content

    async def put_artifact(
        self, tenant_id: str, task_id: str, name: str, blob: bytes
    ) -> str:
        _validate_segment(tenant_id, "tenant_id")
        _validate_segment(task_id, "task_id")
        _validate_segment(name, "artifact name")
        key = f"{ARTIFACT_PREFIX}/{tenant_id}/{task_id}/{name}"
        return await self._put_key(key, blob)

    async def put_object(self, key: str, blob: bytes) -> str:
        """Upload one pre-scoped object key (console uploads, imports)."""

        normalized = key.lstrip("/")
        if not normalized or ".." in normalized.split("/"):
            raise ValidationError(f"invalid object key: {key!r}")
        return await self._put_key(normalized, blob)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

def _validate_worm_key(key: str) -> str:
    if not isinstance(key, str) or not _WORM_KEY_RE.match(key):
        raise ValidationError(f"invalid WORM object key: {key!r}")
    if ".." in key.split("/"):
        raise ValidationError(f"invalid WORM object key: {key!r}")
    return key


def _validate_metadata(metadata: Mapping[str, str]) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for name, value in (metadata or {}).items():
        lowered = str(name).strip().lower().replace("_", "-")
        if not _METADATA_KEY_RE.match(lowered):
            raise ValidationError(f"invalid WORM metadata key: {name!r}")
        text = str(value)
        if any(char in text for char in ("\r", "\n", "\x00")):
            raise ValidationError(f"invalid WORM metadata value for {name!r}")
        cleaned[lowered] = text
    return cleaned


def _iso_seconds(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class S3ObjectLockStore:
    """S3-compatible WORM store using COMPLIANCE object lock.

    The store never trusts the bucket configuration implicitly: ``ensure_bucket``
    creates the bucket with object lock enabled, sets a default COMPLIANCE rule
    and re-reads the configuration.  A bucket that cannot prove COMPLIANCE mode
    raises :class:`WormViolation` instead of silently accepting writes.
    """

    def __init__(
        self,
        endpoint: str,
        bucket: str = DEFAULT_WORM_BUCKET,
        *,
        access_key: str = "",
        secret_key: str = "",
        region: str = DEFAULT_REGION,
        retention_days: int = DEFAULT_WORM_RETENTION_DAYS,
        lock_mode: str = "COMPLIANCE",
        client: httpx.AsyncClient | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not isinstance(endpoint, str) or not endpoint.startswith(("http://", "https://")):
            raise ValidationError(f"invalid S3 endpoint: {endpoint!r}")
        if not isinstance(retention_days, int) or retention_days < 1:
            raise ValidationError("WORM retention_days must be a positive integer")
        if lock_mode not in _LOCK_MODES:
            raise ValidationError(f"unsupported object lock mode: {lock_mode!r}")
        self._endpoint = endpoint.rstrip("/")
        self._bucket = _validate_segment(bucket, "bucket")
        self._access_key = access_key
        self._secret_key = secret_key
        self._region = region
        self._retention_days = retention_days
        self._lock_mode = lock_mode
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=30.0, trust_env=False)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._ensured = False
        self._lock: asyncio.Lock | None = None

    @property
    def bucket(self) -> str:
        return self._bucket

    @property
    def bucket_lock_verified(self) -> bool:
        return self._ensured

    def _url(self, key: str = "") -> str:
        base = f"{self._endpoint}/{quote(self._bucket, safe='')}"
        return f"{base}/{quote(key, safe='/')}" if key else base

    def _headers(
        self, method: str, url: str, body: bytes = b"", extra: Mapping[str, str] | None = None
    ) -> dict[str, str]:
        if not (self._access_key and self._secret_key):
            return dict(extra or {})
        return sign_v4(
            method,
            url,
            body,
            now=self._clock(),
            access_key=self._access_key,
            secret_key=self._secret_key,
            region=self._region,
            extra_headers=dict(extra or {}),
        )

    async def _request(
        self,
        method: str,
        url: str,
        *,
        body: bytes = b"",
        extra: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        headers = self._headers(method, url, body, extra)
        try:
            return await self._client.request(method, url, content=body, headers=headers)
        except httpx.HTTPError as exc:
            raise UpstreamError("S3 object lock request failed") from exc

    async def ensure_bucket(self) -> None:
        if self._ensured:
            return
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._ensured:
                return
            await self._create_bucket()
            await self._set_default_retention()
            await self._verify_lock_configuration()
            self._ensured = True

    async def _create_bucket(self) -> None:
        response = await self._request(
            "PUT",
            self._url(),
            extra={"x-amz-bucket-object-lock-enabled": "true"},
        )
        if response.status_code not in (200, 204, 409):
            raise UpstreamError(
                f"failed to create WORM bucket {self._bucket!r}: {response.status_code}"
            )

    def _object_lock_xml(self) -> bytes:
        return (
            '<ObjectLockConfiguration xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            "<ObjectLockEnabled>Enabled</ObjectLockEnabled>"
            "<Rule><DefaultRetention>"
            f"<Mode>{self._lock_mode}</Mode><Days>{self._retention_days}</Days>"
            "</DefaultRetention></Rule></ObjectLockConfiguration>"
        ).encode()

    async def _set_default_retention(self) -> None:
        body = self._object_lock_xml()
        response = await self._request(
            "PUT",
            f"{self._url()}?object-lock",
            body=body,
            extra={"content-type": "application/xml"},
        )
        if response.status_code not in (200, 204, 400, 404, 409):
            raise UpstreamError(
                f"failed to set WORM retention: {response.status_code}"
            )

    async def _verify_lock_configuration(self) -> None:
        response = await self._request("GET", f"{self._url()}?object-lock")
        if response.status_code != 200:
            raise WormViolation(
                f"bucket {self._bucket!r} does not expose an object-lock configuration"
            )
        try:
            root = ElementTree.fromstring(response.text)
        except ElementTree.ParseError as exc:
            raise WormViolation("object-lock configuration is not valid XML") from exc
        enabled = root.findtext(".//{*}ObjectLockEnabled")
        mode = root.findtext(".//{*}DefaultRetention/{*}Mode")
        if enabled != "Enabled" or mode != self._lock_mode:
            raise WormViolation(
                f"bucket {self._bucket!r} is not in {self._lock_mode} object-lock mode"
            )

    async def _head(self, key: str) -> httpx.Response:
        return await self._request("HEAD", self._url(key))

    async def _head_digest(self, key: str) -> str | None:
        response = await self._head(key)
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise UpstreamError(f"S3 HEAD {key} failed with status {response.status_code}")
        return response.headers.get("x-amz-meta-sha256")

    async def put_immutable(
        self,
        key: str,
        body: bytes,
        *,
        retain_until: datetime,
        metadata: Mapping[str, str],
    ) -> str:
        if not isinstance(body, bytes):
            raise ValidationError("WORM body must be bytes")
        if retain_until.tzinfo is None or retain_until.utcoffset() is None:
            raise ValidationError("retain_until must be timezone-aware")
        _validate_worm_key(key)
        cleaned = _validate_metadata(metadata)
        digest = hashlib.sha256(body).hexdigest()
        await self.ensure_bucket()

        existing = await self._head_digest(key)
        if existing is not None:
            if existing == digest:
                return digest
            raise WormViolation(f"WORM object {key!r} cannot be overwritten")

        extra = {
            "if-none-match": "*",
            "content-type": "application/octet-stream",
            "x-amz-object-lock-mode": self._lock_mode,
            "x-amz-object-lock-retain-until-date": _iso_seconds(retain_until),
            "x-amz-meta-sha256": digest,
            **{f"x-amz-meta-{name}": value for name, value in cleaned.items()},
        }
        response = await self._request("PUT", self._url(key), body=body, extra=extra)
        if response.status_code in (409, 412):
            raise WormViolation(f"WORM object {key!r} cannot be overwritten")
        if response.status_code >= 300:
            raise UpstreamError(
                f"S3 PUT {key} failed with status {response.status_code}"
            )
        return digest

    async def get(self, key: str) -> bytes | None:
        _validate_worm_key(key)
        response = await self._request("GET", self._url(key))
        if response.status_code == 404:
            return None
        if response.status_code >= 300:
            raise UpstreamError(f"S3 GET {key} failed with status {response.status_code}")
        expected = response.headers.get("x-amz-meta-sha256")
        if expected is not None:
            actual = hashlib.sha256(response.content).hexdigest()
            if not hmac.compare_digest(expected, actual):
                raise WormViolation(f"WORM object {key!r} failed integrity verification")
        return response.content

    async def exists(self, key: str) -> bool:
        _validate_worm_key(key)
        response = await self._head(key)
        if response.status_code == 404:
            return False
        if response.status_code >= 300:
            raise UpstreamError(f"S3 HEAD {key} failed with status {response.status_code}")
        return True

    async def delete(self, key: str) -> None:
        """Always refuse deletion; Object Lock must also refuse it remotely."""

        _validate_worm_key(key)
        await self.ensure_bucket()
        response = await self._head(key)
        if response.status_code == 404:
            raise WormViolation(f"WORM object {key!r} cannot be deleted (missing)")
        if response.status_code >= 300:
            raise UpstreamError(f"S3 HEAD {key} failed with status {response.status_code}")
        version_id = response.headers.get("x-amz-version-id")
        if not version_id:
            raise WormViolation(
                f"WORM object {key!r} has no version id; refusing unverifiable delete"
            )
        url = f"{self._url(key)}?versionId={quote(version_id, safe='')}"
        response = await self._request("DELETE", url)
        if response.status_code < 300:
            raise WormViolation(
                f"Object Lock failed to prevent deletion of {key!r}; fail-closed"
            )
        if response.status_code in (400, 403, 409):
            raise WormViolation(
                f"Object Lock refused deletion of {key!r} (status {response.status_code})"
            )
        raise UpstreamError(
            f"S3 DELETE {key} failed with status {response.status_code}"
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


class LayeredWormStore:
    """Write to both WORM media; reads prefer the hot store and verify the mirror."""

    def __init__(self, primary: object, mirror: object) -> None:
        self._primary = primary
        self._mirror = mirror

    @property
    def primary(self) -> object:
        return self._primary

    @property
    def mirror(self) -> object:
        return self._mirror

    async def put_immutable(
        self,
        key: str,
        body: bytes,
        *,
        retain_until: datetime,
        metadata: Mapping[str, str],
    ) -> str:
        digest = await self._primary.put_immutable(  # type: ignore[attr-defined]
            key, body, retain_until=retain_until, metadata=metadata
        )
        try:
            mirrored = await self._mirror.put_immutable(  # type: ignore[attr-defined]
                key, body, retain_until=retain_until, metadata=metadata
            )
        except Exception as exc:  # noqa: BLE001 - mirror outage fails closed
            raise UpstreamError(f"WORM object-lock mirror write failed: {exc}") from exc
        if mirrored != digest:
            raise WormViolation("WORM layers disagree on the content digest")
        return digest

    async def get(self, key: str) -> bytes | None:
        primary = await self._primary.get(key)  # type: ignore[attr-defined]
        mirror = await self._mirror.get(key)  # type: ignore[attr-defined]
        if primary is not None and mirror is not None and primary != mirror:
            raise WormViolation(f"WORM layers disagree on object {key!r}")
        return primary if primary is not None else mirror

    async def exists(self, key: str) -> bool:
        if await self._primary.exists(key):  # type: ignore[attr-defined]
            return True
        return bool(await self._mirror.exists(key))  # type: ignore[attr-defined]

    async def delete(self, key: str) -> None:
        await self._primary.delete(key)  # type: ignore[attr-defined]
        raise WormViolation(f"layered WORM object {key!r} cannot be deleted")

    async def verify_mirror(self, key: str) -> bool:
        primary = await self._primary.get(key)  # type: ignore[attr-defined]
        mirror = await self._mirror.get(key)  # type: ignore[attr-defined]
        return primary is not None and primary == mirror


@dataclass(frozen=True)
class WormMirrorConfig:
    endpoint: str
    bucket: str = DEFAULT_WORM_BUCKET
    access_key: str = ""
    secret_key: str = ""
    region: str = DEFAULT_REGION
    retention_days: int = DEFAULT_WORM_RETENTION_DAYS
    lock_mode: str = "COMPLIANCE"


def _env(environ: Mapping[str, str], name: str, default: str = "") -> str:
    return (environ.get(name) or default).strip()


def worm_mirror_from_env(environ: Mapping[str, str] | None = None) -> WormMirrorConfig | None:
    """Return the Object Lock mirror config; disabled when no endpoint is set."""

    env = os.environ if environ is None else environ
    endpoint = _env(env, "TIDAL_AUDIT_WORM_S3_ENDPOINT")
    if not endpoint:
        return None
    raw_days = _env(env, "TIDAL_AUDIT_WORM_RETENTION_DAYS", str(DEFAULT_WORM_RETENTION_DAYS))
    try:
        retention_days = int(raw_days)
    except ValueError as exc:
        raise ValueError("TIDAL_AUDIT_WORM_RETENTION_DAYS must be an integer") from exc
    if retention_days < 1:
        raise ValueError("TIDAL_AUDIT_WORM_RETENTION_DAYS must be positive")
    lock_mode = _env(env, "TIDAL_AUDIT_WORM_LOCK_MODE", "COMPLIANCE").upper()
    if lock_mode not in _LOCK_MODES:
        raise ValueError(f"unsupported TIDAL_AUDIT_WORM_LOCK_MODE: {lock_mode!r}")
    return WormMirrorConfig(
        endpoint=endpoint,
        bucket=_env(env, "TIDAL_AUDIT_WORM_BUCKET", DEFAULT_WORM_BUCKET),
        access_key=_env(env, "TIDAL_AUDIT_WORM_ACCESS_KEY"),
        secret_key=_env(env, "TIDAL_AUDIT_WORM_SECRET_KEY"),
        region=_env(env, "TIDAL_AUDIT_WORM_REGION", DEFAULT_REGION),
        retention_days=retention_days,
        lock_mode=lock_mode,
    )


def build_layered_worm_store(
    primary: object,
    environ: Mapping[str, str] | None = None,
    *,
    client: httpx.AsyncClient | None = None,
    clock: Callable[[], datetime] | None = None,
) -> object:
    """Wrap the hot WORM store with an Object Lock mirror when configured."""

    config = worm_mirror_from_env(environ)
    if config is None:
        return primary
    mirror = S3ObjectLockStore(
        config.endpoint,
        config.bucket,
        access_key=config.access_key,
        secret_key=config.secret_key,
        region=config.region,
        retention_days=config.retention_days,
        lock_mode=config.lock_mode,
        client=client,
        clock=clock,
    )
    return LayeredWormStore(primary, mirror)
