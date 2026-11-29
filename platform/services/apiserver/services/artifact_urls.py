"""Short-lived GET URLs for task artifacts (S3 SigV4 query signing).

The control plane owns the object-store credentials, so presigning here keeps
secrets out of the browser.  When object storage is not configured the caller
receives the raw ``s3://`` URI instead (explicit degradation) rather than a
signed URL that cannot work.
"""

from __future__ import annotations

import hashlib
import hmac
from datetime import UTC, datetime
from urllib.parse import quote, urlsplit

from tidal.errors import ValidationError

ALGORITHM = "AWS4-HMAC-SHA256"
SERVICE = "s3"
MAX_EXPIRES_S = 7 * 24 * 3600
UNSIGNED_PAYLOAD = "UNSIGNED-PAYLOAD"


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode(), hashlib.sha256).digest()


def _canonical_query(params: dict[str, str]) -> str:
    return "&".join(
        f"{quote(name, safe='-_.~')}={quote(value, safe='-_.~')}"
        for name, value in sorted(params.items())
    )


def presign_get_url(
    *,
    endpoint: str,
    bucket: str,
    key: str,
    access_key: str,
    secret_key: str,
    region: str,
    ttl_s: int,
    now: datetime,
) -> str:
    """Return a browser-usable presigned GET URL for one object key."""

    if not endpoint.startswith(("http://", "https://")):
        raise ValidationError("artifact endpoint is not an http(s) URL")
    if not access_key or not secret_key:
        raise ValidationError("object storage credentials are not configured")
    if not 0 < ttl_s <= MAX_EXPIRES_S:
        raise ValidationError("presign ttl is outside bounds")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValidationError("presign time must be timezone-aware")
    if not bucket or not key or key.startswith("/"):
        raise ValidationError("invalid artifact bucket or key")

    parsed = urlsplit(endpoint)
    host = parsed.netloc
    if not host:
        raise ValidationError("artifact endpoint has no host")
    raw_path = f"{parsed.path.rstrip('/')}/{bucket}/{key}"
    canonical_uri = quote(raw_path, safe="/~")
    amz_date = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    datestamp = amz_date[:8]
    scope = f"{datestamp}/{region}/{SERVICE}/aws4_request"
    params = {
        "X-Amz-Algorithm": ALGORITHM,
        "X-Amz-Credential": f"{access_key}/{scope}",
        "X-Amz-Date": amz_date,
        "X-Amz-Expires": str(ttl_s),
        "X-Amz-SignedHeaders": "host",
    }
    canonical_query = _canonical_query(params)
    canonical_request = "\n".join(
        [
            "GET",
            canonical_uri,
            canonical_query,
            f"host:{host}\n",
            "host",
            UNSIGNED_PAYLOAD,
        ]
    )
    string_to_sign = "\n".join(
        [
            ALGORITHM,
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ]
    )
    signing_key = _hmac(f"AWS4{secret_key}".encode(), datestamp)
    signing_key = _hmac(signing_key, region)
    signing_key = _hmac(signing_key, SERVICE)
    signing_key = _hmac(signing_key, "aws4_request")
    signature = hmac.new(
        signing_key, string_to_sign.encode(), hashlib.sha256
    ).hexdigest()
    origin = f"{parsed.scheme}://{host}"
    return f"{origin}{canonical_uri}?{canonical_query}&X-Amz-Signature={signature}"


def presign_artifact_uri(
    uri: str | None,
    *,
    tenant_id: str,
    endpoint: str,
    bucket: str,
    access_key: str,
    secret_key: str,
    region: str,
    ttl_s: int,
    now: datetime,
) -> str | None:
    """Presign an ``s3://bucket/key`` artifact URI when configuration allows.

    Returns ``None`` so callers can fall back to the raw URI -- degraded, but
    explicit -- when storage credentials are absent or the URI is foreign.
    """

    if not uri or not access_key or not secret_key:
        return None
    parsed = urlsplit(uri)
    if parsed.scheme != "s3" or parsed.netloc != bucket:
        return None
    key = parsed.path.lstrip("/")
    # Accept the contract layout as well as the adapter's `artifacts/` and
    # runner's `tenants/` prefixes; never sign a foreign tenant's key.
    tenant_prefixes = (
        tenant_id,
        f"artifacts/{tenant_id}",
        f"tenants/{tenant_id}",
    )
    if not key or not any(
        key == prefix or key.startswith(f"{prefix}/")
        for prefix in tenant_prefixes
    ):
        return None
    try:
        return presign_get_url(
            endpoint=endpoint,
            bucket=bucket,
            key=key,
            access_key=access_key,
            secret_key=secret_key,
            region=region,
            ttl_s=ttl_s,
            now=now,
        )
    except ValidationError:
        return None


__all__ = ["presign_artifact_uri", "presign_get_url"]