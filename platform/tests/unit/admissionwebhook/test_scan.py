"""Harbor scan lookups: URL mapping, auth, cache, fail-closed behaviour."""

from __future__ import annotations

import httpx
import pytest

from services.admissionwebhook.models import parse_image_reference
from services.admissionwebhook.scan import (
    SCAN_KEY,
    HarborScanSource,
    normalize_scan_report,
)

IMAGE = parse_image_reference(
    "registry.internal/tidal/team/app:1.0@sha256:" + "c" * 64
)
ARTIFACT = {
    "scan_overview": {
        SCAN_KEY: {
            "scan_status": "Success",
            "severity": "Low",
            "summary": {
                "total": 3,
                "critical": 0,
                "high": 0,
                "medium": 3,
                "low": 0,
                "fixable": 1,
            },
        }
    }
}


def _source(handler, **kwargs) -> HarborScanSource:
    return HarborScanSource(
        base_url="https://harbor.corp.internal",
        auth_header="Basic cm9ib3Q6dG9rZW4=",
        default_project="proxy",
        transport=httpx.MockTransport(handler),
        **kwargs,
    )


async def test_fetches_scan_and_caches_it() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=ARTIFACT)

    source = _source(handler, cache_ttl_s=60)
    first = await source.fetch(IMAGE)
    second = await source.fetch(IMAGE)
    assert first["status"] == "Success"
    assert first["summary"]["medium"] == 3
    assert second == first
    assert len(calls) == 1
    request = calls[0]
    assert request.headers["authorization"].startswith("Basic ")
    assert request.url.path == (
        "/api/v2/projects/proxy/repositories/tidal/team/app/artifacts/"
        + "sha256:" + "c" * 64
    )
    assert request.url.params["with_scan_overview"] == "true"
    await source.aclose()


async def test_404_and_5xx_fail_closed_without_caching() -> None:
    statuses = iter([404, 503, 200])

    def handler(_request: httpx.Request) -> httpx.Response:
        status = next(statuses)
        if status == 200:
            return httpx.Response(200, json=ARTIFACT)
        return httpx.Response(status, json={"errors": []})

    source = _source(handler)
    assert (await source.fetch(IMAGE))["status"] == "not_scanned"
    assert (await source.fetch(IMAGE))["status"] == "not_scanned"
    # Failures are not cached: the third call reaches Harbor and succeeds.
    assert (await source.fetch(IMAGE))["status"] == "Success"
    await source.aclose()


async def test_network_error_is_not_scanned() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    source = _source(handler)
    payload = await source.fetch(IMAGE)
    assert payload == {"status": "not_scanned", "summary": None}
    await source.aclose()


async def test_ready_reports_harbor_health() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v2/health"
        return httpx.Response(200)

    source = _source(handler)
    assert await source.ready() is True
    await source.aclose()


def test_project_defaults_to_first_path_component() -> None:
    source = HarborScanSource(base_url="http://harbor.internal")
    # Harbor requires the repository and reference to be URL-encoded path
    # segments (the MCP connector uses the same encoding).
    assert source.artifact_path(IMAGE) == (
        "/api/v2/projects/tidal/repositories/team%2Fapp/artifacts/"
        + "sha256%3A" + "c" * 64
    )


def test_normalize_scan_report_handles_missing_and_bad_values() -> None:
    assert normalize_scan_report(None) == {"status": "not_scanned", "summary": None}
    assert normalize_scan_report({}) == {"status": "not_scanned", "summary": None}
    report = normalize_scan_report(
        {
            "scan_overview": {
                SCAN_KEY: {
                    "scan_status": "Running",
                    "summary": {"critical": "many", "high": 2},
                }
            }
        }
    )
    assert report["status"] == "Running"
    assert report["summary"] == {
        "total": 0,
        "critical": 0,
        "high": 2,
        "medium": 0,
        "low": 0,
        "fixable": 0,
    }


def test_invalid_configuration() -> None:
    with pytest.raises(ValueError):
        HarborScanSource(base_url="harbor.internal")
    with pytest.raises(ValueError):
        HarborScanSource(base_url="http://harbor.internal", timeout_s=0)
    with pytest.raises(ValueError):
        HarborScanSource(base_url="http://harbor.internal", cache_ttl_s=0)