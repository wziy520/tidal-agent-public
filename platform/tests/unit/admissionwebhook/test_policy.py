"""Pure policy tests with fake scan/signature lookups (no cluster, no Harbor)."""

from __future__ import annotations

import pytest

from services.admissionwebhook.policy import (
    AdmissionInputError,
    AdmissionPolicy,
    evaluate_admission_review,
    extract_images,
)
from services.admissionwebhook.signature import SignatureResult

DIGEST = "sha256:" + "b" * 64
IMAGE = f"registry.internal/tidal/team/app:1.0@{DIGEST}"
SCAN_OK = {
    "status": "Success",
    "summary": {
        "total": 1,
        "critical": 0,
        "high": 0,
        "medium": 1,
        "low": 0,
        "fixable": 0,
    },
}


def _pod(images: list[str] | None = None, *, init: list[str] | None = None) -> dict:
    containers = [{"name": f"c{index}", "image": image} for index, image in enumerate(images or [])]
    spec: dict = {"containers": containers}
    if init:
        spec["initContainers"] = [{"name": "init", "image": image} for image in init]
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": "p", "namespace": "tenant-1"},
        "spec": spec,
    }


def _review(
    obj: dict | None = None,
    *,
    kind: str = "Pod",
    operation: str = "CREATE",
    namespace: str = "tenant-1",
    uid: str = "uid-1",
    api_version: str = "admission.k8s.io/v1",
) -> dict:
    return {
        "apiVersion": api_version,
        "kind": "AdmissionReview",
        "request": {
            "uid": uid,
            "kind": {"group": "", "version": "v1", "kind": kind},
            "namespace": namespace,
            "operation": operation,
            "object": obj if obj is not None else _pod([IMAGE]),
        },
    }


async def _scan(_image) -> dict:
    return SCAN_OK


async def _signature(_image) -> SignatureResult:
    return SignatureResult(True, digest=DIGEST)


async def test_allows_digest_pinned_scanned_image() -> None:
    decision = await evaluate_admission_review(
        _review(), AdmissionPolicy(), scan_lookup=_scan, signature_check=_signature
    )
    assert decision.allowed is True
    assert decision.reasons == ()
    assert decision.images[0].scan is not None
    response = decision.as_review()
    assert response["response"]["uid"] == "uid-1"
    assert response["response"]["allowed"] is True


@pytest.mark.parametrize(
    ("image", "reason"),
    [
        ("registry.internal/tidal/app:1.0", "digest_required"),
        (f"evil.example.com/tidal/app:1.0@{DIGEST}", "registry_not_allowed"),
    ],
)
async def test_denies_unpinned_or_untrusted_registry(image: str, reason: str) -> None:
    policy = AdmissionPolicy(allowed_registries=("registry.internal",))
    decision = await evaluate_admission_review(
        _review(_pod([image])), policy, scan_lookup=_scan
    )
    assert decision.allowed is False
    assert reason in decision.reasons


async def test_denies_critical_scan_findings() -> None:
    async def critical(_image) -> dict:
        return {**SCAN_OK, "summary": {**SCAN_OK["summary"], "critical": 1}}

    decision = await evaluate_admission_review(
        _review(), AdmissionPolicy(), scan_lookup=critical
    )
    assert decision.allowed is False
    assert "critical_vulnerabilities" in decision.reasons


async def test_denies_unscanned_and_scan_source_failure() -> None:
    async def unscanned(_image) -> dict:
        return {"status": "not_scanned", "summary": None}

    async def broken(_image) -> dict:
        raise RuntimeError("harbor down")

    missing = await evaluate_admission_review(
        _review(), AdmissionPolicy(), scan_lookup=unscanned
    )
    assert missing.allowed is False
    assert "scan_missing" in missing.reasons
    failed = await evaluate_admission_review(
        _review(), AdmissionPolicy(), scan_lookup=broken
    )
    assert failed.allowed is False
    assert "scan_source_error" in failed.reasons
    no_source = await evaluate_admission_review(_review(), AdmissionPolicy())
    assert no_source.allowed is False
    assert no_source.reasons == ("scan_source_unavailable",)


async def test_scan_can_be_explicitly_disabled() -> None:
    policy = AdmissionPolicy.from_mapping({"scan_policy": {"require_scanned": False}})
    decision = await evaluate_admission_review(_review(), policy)
    # Signature is not required and scan is explicitly waived.
    assert decision.allowed is True


async def test_signature_required() -> None:
    policy = AdmissionPolicy(require_signature=True)
    allowed = await evaluate_admission_review(
        _review(), policy, scan_lookup=_scan, signature_check=_signature
    )
    assert allowed.allowed is True

    async def rejected(_image) -> SignatureResult:
        return SignatureResult(False, "verification_failed")

    denied = await evaluate_admission_review(
        _review(), policy, scan_lookup=_scan, signature_check=rejected
    )
    assert denied.allowed is False
    assert "signature_unverified" in denied.reasons
    unavailable = await evaluate_admission_review(_review(), policy, scan_lookup=_scan)
    assert unavailable.allowed is False
    assert "signature_verifier_unavailable" in unavailable.reasons


async def test_init_and_ephemeral_containers_are_checked() -> None:
    obj = _pod([IMAGE], init=[f"registry.internal/tidal/init:1@{DIGEST}"])
    obj["spec"]["ephemeralContainers"] = [
        {"name": "debug", "image": f"registry.internal/tidal/debug:1@{DIGEST}"}
    ]
    images = extract_images(obj, "Pod")
    assert [image.repository for image in images] == [
        "tidal/team/app",
        "tidal/init",
        "tidal/debug",
    ]
    decision = await evaluate_admission_review(_review(obj), scan_lookup=_scan)
    assert decision.allowed is True
    assert len(decision.images) == 3


@pytest.mark.parametrize(
    ("kind", "obj"),
    [
        (
            "Deployment",
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": "d", "namespace": "tenant-1"},
                "spec": {
                    "template": {
                        "spec": {"containers": [{"name": "c", "image": IMAGE}]}
                    }
                },
            },
        ),
        (
            "CronJob",
            {
                "apiVersion": "batch/v1",
                "kind": "CronJob",
                "metadata": {"name": "c", "namespace": "tenant-1"},
                "spec": {
                    "jobTemplate": {
                        "spec": {
                            "template": {
                                "spec": {
                                    "containers": [{"name": "c", "image": IMAGE}]
                                }
                            }
                        }
                    }
                },
            },
        ),
    ],
)
async def test_workload_kinds_are_checked(kind: str, obj: dict) -> None:
    decision = await evaluate_admission_review(
        _review(obj, kind=kind), scan_lookup=_scan
    )
    assert decision.allowed is True
    assert decision.images[0].image.raw == IMAGE


async def test_exempt_namespace_and_non_create_operations_are_not_checked() -> None:
    exempt = await evaluate_admission_review(
        _review(_pod(["not-even-an-image"]), namespace="kube-system")
    )
    assert exempt.allowed is True
    assert exempt.not_checked is True
    # The webhook's own namespace is exempt to avoid a bootstrap deadlock.
    control_plane = await evaluate_admission_review(
        _review(_pod(["not-even-an-image"]), namespace="tidal-system")
    )
    assert control_plane.allowed is True
    assert control_plane.not_checked is True
    deleted = await evaluate_admission_review(_review(operation="DELETE"))
    assert deleted.allowed is True
    assert deleted.not_checked is True


async def test_malformed_objects_fail_closed() -> None:
    with pytest.raises(AdmissionInputError) as invalid_image:
        await evaluate_admission_review(_review(_pod(["Not An Image"])))
    assert invalid_image.value.reason == "invalid_image"
    with pytest.raises(AdmissionInputError):
        await evaluate_admission_review(_review(_pod([])))
    with pytest.raises(AdmissionInputError):
        await evaluate_admission_review(_review({"spec": {}}))
    with pytest.raises(AdmissionInputError):
        await evaluate_admission_review(_review(_pod([IMAGE]), kind="ConfigMap"))
    bad_container = _pod([IMAGE])
    bad_container["spec"]["containers"] = [{"name": "c"}]
    with pytest.raises(AdmissionInputError):
        await evaluate_admission_review(_review(bad_container))
    too_many = _pod([IMAGE] * 4)
    with pytest.raises(AdmissionInputError):
        await evaluate_admission_review(
            _review(too_many), AdmissionPolicy(max_images=2), scan_lookup=_scan
        )


async def test_review_validation() -> None:
    with pytest.raises(AdmissionInputError):
        await evaluate_admission_review({"apiVersion": "admission.k8s.io/v1"})
    with pytest.raises(AdmissionInputError):
        await evaluate_admission_review(
            {"apiVersion": "admission.k8s.io/v1", "kind": "AdmissionReview", "request": {}}
        )
    with pytest.raises(AdmissionInputError):
        await evaluate_admission_review(
            _review(api_version="admission.k8s.io/v2")
        )


def test_policy_validation_and_wildcard_registry() -> None:
    policy = AdmissionPolicy(allowed_registries=("*.corp.internal", "registry.internal"))
    assert policy.registry_allowed("harbor.corp.internal") is True
    assert policy.registry_allowed("corp.internal") is False
    assert policy.registry_allowed("registry.internal") is True
    assert policy.registry_allowed("evil.example.com") is False
    with pytest.raises(ValueError):
        AdmissionPolicy.from_mapping({"unknown": True})
    with pytest.raises(ValueError):
        AdmissionPolicy(max_images=0)
    with pytest.raises(ValueError):
        AdmissionPolicy(allowed_registries=(" ",))