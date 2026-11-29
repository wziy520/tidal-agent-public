"""Harbor scan-report lookups for the admission webhook.

Harbor is the only image source in production, so its vulnerability report is
the evidence the webhook gates on.  Lookups are bounded, cached briefly, and
never raise into the admission path: a missing/erroring report is reported as
``not_scanned`` and the policy fails closed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

from services.admissionwebhook.models import ImageReference

logger = logging.getLogger(__name__)

SCAN_KEY = "application/vnd.security.vulnerability.report; version=1.1"
SUMMARY_KEYS = ("total", "critical", "high", "medium", "low", "fixable")


def normalize_scan_report(artifact: Mapping[str, Any] | None) -> dict[str, Any]:
    """Convert a Harbor artifact payload into ``{status, summary}``.

    Mirrors the MCP connector's normalisation so both gates interpret the same
    Harbor report identically.  Unknown/invalid data degrades to
    ``not_scanned`` rather than raising.
    """

    overview = (artifact or {}).get("scan_overview")
    report = overview.get(SCAN_KEY) if isinstance(overview, Mapping) else None
    if not isinstance(report, Mapping):
        return {"status": "not_scanned", "summary": None}
    raw_summary = report.get("summary")
    summary = raw_summary if isinstance(raw_summary, Mapping) else None
    normalised: dict[str, int] | None = None
    if summary is not None:
        normalised = {}
        for key in SUMMARY_KEYS:
            try:
                normalised[key] = max(0, int(summary.get(key) or 0))
            except (TypeError, ValueError):
                normalised[key] = 0
    return {
        "status": report.get("scan_status") or "unknown",
        "severity": report.get("severity"),
        "start_time": report.get("start_time"),
        "summary": normalised,
    }


class ScanCache:
    """Small in-process TTL cache (bounded, immutable payloads)."""

    def __init__(self, ttl_s: float = 300.0, max_entries: int = 1024) -> None:
        if ttl_s <= 0 or max_entries <= 0:
            raise ValueError("ttl_s and max_entries must be positive")
        self._ttl_s = float(ttl_s)
        self._max_entries = int(max_entries)
        self._entries: dict[str, tuple[float, dict[str, Any]]] = {}
        self._lock = asyncio.Lock()
        self.hits = 0
        self.misses = 0

    async def get(self, key: str, now: float | None = None) -> dict[str, Any] | None:
        async with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self.misses += 1
                return None
            expires_at, payload = entry
            if (time.monotonic() if now is None else now) >= expires_at:
                self._entries.pop(key, None)
                self.misses += 1
                return None
            self.hits += 1
            return payload

    async def put(
        self, key: str, payload: Mapping[str, Any], now: float | None = None
    ) -> None:
        async with self._lock:
            if len(self._entries) >= self._max_entries:
                oldest = min(self._entries, key=lambda item: self._entries[item][0])
                self._entries.pop(oldest, None)
            stamp = time.monotonic() if now is None else now
            self._entries[key] = (stamp + self._ttl_s, dict(payload))

    async def clear(self) -> None:
        async with self._lock:
            self._entries.clear()


@dataclass(frozen=True)
class HarborScanSource:
    """Resolve image digests/tags against the Harbor API v2 scan overview."""

    base_url: str
    auth_header: str = ""
    default_project: str = ""
    timeout_s: float = 5.0
    cache_ttl_s: float = 300.0
    cache_max_entries: int = 1024
    transport: httpx.AsyncBaseTransport | None = None
    _client: httpx.AsyncClient | None = field(default=None, compare=False, repr=False)
    _cache: ScanCache = field(default_factory=ScanCache, compare=False, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.base_url, str) or not self.base_url.startswith(
            ("http://", "https://")
        ):
            raise ValueError("base_url must be an absolute http(s) URL")
        if self.timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        cache = self._cache
        if not isinstance(cache, ScanCache) or cache._ttl_s != float(self.cache_ttl_s):
            object.__setattr__(self, "_cache", ScanCache(self.cache_ttl_s, self.cache_max_entries))

    def _http(self) -> httpx.AsyncClient:
        client = self._client
        if client is None:
            headers = {"accept": "application/json"}
            if self.auth_header:
                headers["authorization"] = self.auth_header
            client = httpx.AsyncClient(
                base_url=self.base_url.rstrip("/"),
                timeout=self.timeout_s,
                headers=headers,
                transport=self.transport,
                follow_redirects=False,
            )
            object.__setattr__(self, "_client", client)
        return client

    def artifact_path(self, image: ImageReference) -> str:
        project, repository = image.harbor_location(self.default_project or None)
        return (
            f"/api/v2/projects/{quote(project, safe='')}"
            f"/repositories/{quote(repository, safe='')}"
            f"/artifacts/{quote(image.reference, safe='')}"
        )

    async def fetch(self, image: ImageReference) -> dict[str, Any]:
        """Return ``{status, summary}``; never raises."""

        cached = await self._cache.get(image.raw)
        if cached is not None:
            return cached
        url = self.artifact_path(image)
        try:
            response = await self._http().get(url, params={"with_scan_overview": "true"})
            if response.status_code == 404:
                payload = {"status": "not_scanned", "summary": None}
            elif response.status_code >= 400:
                logger.warning(
                    "harbor scan lookup failed",
                    extra={"image": image.raw, "status": response.status_code},
                )
                return {"status": "not_scanned", "summary": None}
            else:
                body = response.json()
                payload = normalize_scan_report(body if isinstance(body, Mapping) else None)
        except (TimeoutError, httpx.HTTPError, ValueError) as exc:
            logger.warning(
                "harbor scan lookup error",
                extra={"image": image.raw, "error": type(exc).__name__},
            )
            return {"status": "not_scanned", "summary": None}
        if payload.get("status") != "not_scanned":
            await self._cache.put(image.raw, payload)
        return payload

    async def ready(self) -> bool:
        try:
            response = await self._http().get("/api/v2/health")
            return response.status_code < 500
        except httpx.HTTPError:
            return False

    async def aclose(self) -> None:
        client = self._client
        if client is not None:
            await client.aclose()
            object.__setattr__(self, "_client", None)