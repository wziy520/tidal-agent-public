"""AdmissionReview orchestration with fail-closed error handling."""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from services.admissionwebhook.metrics import AdmissionMetrics
from services.admissionwebhook.models import ImageReference
from services.admissionwebhook.policy import (
    AdmissionDecision,
    AdmissionInputError,
    AdmissionPolicy,
    evaluate_admission_review,
)
from services.admissionwebhook.scan import HarborScanSource
from services.admissionwebhook.signature import CosignCliVerifier, SignatureResult

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AdmissionService:
    policy: AdmissionPolicy
    scan_source: HarborScanSource | None = None
    signature_verifier: CosignCliVerifier | None = None
    metrics: AdmissionMetrics | None = None

    async def _scan_lookup(self, image: ImageReference) -> Mapping[str, Any] | None:
        source = self.scan_source
        if source is None:
            return None
        payload = await source.fetch(image)
        return payload

    async def _signature_check(self, image: ImageReference) -> SignatureResult | None:
        verifier = self.signature_verifier
        if verifier is None:
            return None
        return await verifier.verify(image)

    async def evaluate(self, review: Any) -> dict[str, Any]:
        """Return an AdmissionReview response; never raises."""

        started = time.perf_counter()
        metrics = self.metrics
        if not isinstance(review, Mapping):
            return _invalid_review("invalid_review", "AdmissionReview body must be an object")
        api_version = review.get("apiVersion")
        request = review.get("request")
        uid = request.get("uid") if isinstance(request, Mapping) else None
        try:
            decision = await evaluate_admission_review(
                review,
                self.policy,
                scan_lookup=self._scan_lookup if self.scan_source else None,
                signature_check=(
                    self._signature_check if self.signature_verifier is not None else None
                ),
            )
        except AdmissionInputError as exc:
            logger.info("admission review rejected", extra={"reason": exc.reason})
            if exc.reason in {"scan_source_error", "scan_source_unavailable"} and metrics:
                metrics.scan_error()
            if metrics:
                metrics.review(allowed=False, checked=False, seconds=time.perf_counter() - started)
            return _deny_response(
                api_version if isinstance(api_version, str) else "admission.k8s.io/v1",
                uid if isinstance(uid, str) else "",
                exc.reason,
                str(exc),
            )
        except Exception:  # noqa: BLE001 - the webhook must fail closed, never 500
            logger.exception("admission evaluation failed")
            if metrics:
                metrics.review(allowed=False, checked=False, seconds=time.perf_counter() - started)
            return _deny_response(
                api_version if isinstance(api_version, str) else "admission.k8s.io/v1",
                uid if isinstance(uid, str) else "",
                "webhook_internal_error",
                "internal policy error; failing closed",
            )

        if metrics:
            metrics.review(
                allowed=decision.allowed,
                checked=not decision.not_checked,
                seconds=time.perf_counter() - started,
            )
            for verdict in decision.images:
                metrics.image(
                    allowed=verdict.allowed,
                    reason=verdict.reasons[0] if verdict.reasons else "",
                )
            for verdict in decision.images:
                if verdict.reasons and any(
                    reason.startswith("scan_") for reason in verdict.reasons
                ):
                    metrics.scan_error()
                if any(
                    reason.startswith("signature_") for reason in verdict.reasons
                ):
                    metrics.signature_failure()
        return decision.as_review()

    def ready(self) -> dict[str, Any]:
        checks = {
            "scan_source_configured": not self.policy.scan_policy.require_scanned
            or self.scan_source is not None,
            "signature_verifier_configured": not self.policy.require_signature
            or self.signature_verifier is not None,
            "digest_requirement": self.policy.require_digest,
        }
        return {"ready": all(checks.values()), "checks": checks}


def _deny_response(api_version: str, uid: str, reason: str, message: str) -> dict[str, Any]:
    decision = AdmissionDecision(
        api_version=api_version,
        uid=uid,
        allowed=False,
        reasons=(reason,),
        images=(),
        message=message,
    )
    return decision.as_review()


def _invalid_review(reason: str, message: str) -> dict[str, Any]:
    return _deny_response("admission.k8s.io/v1", "", reason, message)