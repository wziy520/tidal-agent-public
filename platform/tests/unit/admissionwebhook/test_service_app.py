"""AdmissionReview HTTP surface (fake Harbor/verifier, ASGI transport)."""

from __future__ import annotations

import httpx

from services.admissionwebhook.app import MAX_BODY_BYTES, create_app
from services.admissionwebhook.metrics import AdmissionMetrics
from services.admissionwebhook.policy import AdmissionPolicy
from services.admissionwebhook.service import AdmissionService
from services.admissionwebhook.signature import SignatureResult

DIGEST = "sha256:" + "f" * 64
IMAGE = f"registry.internal/tidal/app:1@{DIGEST}"
SCAN_OK = {
    "status": "Success",
    "summary": {
        "total": 0,
        "critical": 0,
        "high": 0,
        "medium": 0,
        "low": 0,
        "fixable": 0,
    },
}


class FakeScanSource:
    def __init__(self, payload: dict | None = None, error: Exception | None = None) -> None:
        self.payload = payload or SCAN_OK
        self.error = error
        self.calls = 0

    async def fetch(self, _image) -> dict | None:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.payload

    async def ready(self) -> bool:
        return True


class FakeVerifier:
    def __init__(self, verified: bool = True) -> None:
        self.verified = verified

    async def verify(self, _image) -> SignatureResult:
        return SignatureResult(self.verified, digest=DIGEST)


def _review(image: str = IMAGE, uid: str = "uid-1", namespace: str = "tenant-1") -> dict:
    return {
        "apiVersion": "admission.k8s.io/v1",
        "kind": "AdmissionReview",
        "request": {
            "uid": uid,
            "kind": {"group": "", "version": "v1", "kind": "Pod"},
            "namespace": namespace,
            "operation": "CREATE",
            "object": {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {"name": "p", "namespace": namespace},
                "spec": {"containers": [{"name": "c", "image": image}]},
            },
        },
    }


def _service(
    *,
    policy: AdmissionPolicy | None = None,
    scan: FakeScanSource | None = None,
    verifier: FakeVerifier | None = None,
) -> tuple[AdmissionService, AdmissionMetrics]:
    metrics = AdmissionMetrics()
    service = AdmissionService(
        policy=policy or AdmissionPolicy(),
        scan_source=scan if scan is not None else FakeScanSource(),
        signature_verifier=verifier,
        metrics=metrics,
    )
    return service, metrics


async def _client(service: AdmissionService) -> httpx.AsyncClient:
    app = create_app(service, service.metrics)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://webhook")


async def test_validate_allows_clean_image_and_echoes_uid() -> None:
    service, _ = _service()
    async with await _client(service) as client:
        response = await client.post("/validate", json=_review())
    assert response.status_code == 200
    body = response.json()
    assert body["response"]["uid"] == "uid-1"
    assert body["response"]["allowed"] is True


async def test_validate_denies_unscanned_and_missing_digest() -> None:
    service, _ = _service(scan=FakeScanSource({"status": "not_scanned", "summary": None}))
    async with await _client(service) as client:
        unscanned = await client.post("/validate", json=_review())
        unpinned = await client.post(
            "/validate", json=_review("registry.internal/tidal/app:1")
        )
    assert unscanned.json()["response"]["allowed"] is False
    assert "scan_missing" in unscanned.json()["response"]["status"]["message"]
    assert unpinned.json()["response"]["allowed"] is False
    assert "digest_required" in unpinned.json()["response"]["status"]["message"]


async def test_scan_failure_returns_200_deny_not_500() -> None:
    service, metrics = _service(scan=FakeScanSource(error=RuntimeError("harbor down")))
    async with await _client(service) as client:
        response = await client.post("/validate", json=_review())
    assert response.status_code == 200
    body = response.json()
    assert body["response"]["allowed"] is False
    assert "scan_source_error" in body["response"]["status"]["message"]
    assert metrics.scan_errors._value.get() == 1  # type: ignore[attr-defined]


async def test_signature_policy_and_ready_state() -> None:
    policy = AdmissionPolicy(require_signature=True)
    service, _ = _service(policy=policy, verifier=FakeVerifier(False))
    async with await _client(service) as client:
        denied = await client.post("/validate", json=_review())
        ready = await client.get("/readyz")
    assert denied.json()["response"]["allowed"] is False
    assert ready.status_code == 200
    no_verifier = AdmissionService(policy=policy, scan_source=FakeScanSource())
    async with await _client(no_verifier) as client:
        degraded = await client.get("/readyz")
    assert degraded.status_code == 503
    assert degraded.json()["checks"]["signature_verifier_configured"] is False


async def test_ready_requires_scan_source_when_scans_are_required() -> None:
    service = AdmissionService(policy=AdmissionPolicy(), scan_source=None)
    async with await _client(service) as client:
        ready = await client.get("/readyz")
        health = await client.get("/healthz")
        metrics = await client.get("/metrics")
    assert ready.status_code == 503
    assert health.json()["status"] == "ok"
    assert "tidal_admission_reviews_total" in metrics.text


async def test_malformed_body_and_oversized_body() -> None:
    service, _ = _service()
    async with await _client(service) as client:
        bad_json = await client.post(
            "/validate", content=b"{not-json", headers={"content-type": "application/json"}
        )
        too_large = await client.post(
            "/validate",
            content=b"{}",
            headers={"content-length": str(MAX_BODY_BYTES + 1)},
        )
        not_object = await client.post("/validate", json=["nope"])
    assert bad_json.status_code == 400
    assert too_large.status_code == 413
    assert not_object.status_code == 200
    assert not_object.json()["response"]["allowed"] is False


async def test_invalid_review_is_denied_without_exception() -> None:
    service, _ = _service()
    response = await service.evaluate({"apiVersion": "admission.k8s.io/v1"})
    assert response["response"]["allowed"] is False
    assert response["response"]["status"]["code"] == 403


def test_metrics_render_includes_counters() -> None:
    metrics = AdmissionMetrics()
    metrics.review(allowed=True, checked=True, seconds=0.01)
    metrics.image(allowed=False, reason="scan_missing")
    text = metrics.render().decode("utf-8")
    assert 'tidal_admission_reviews_total{checked="true",decision="allow"} 1.0' in text
    assert 'tidal_admission_images_total{decision="deny",reason="scan_missing"} 1.0' in text