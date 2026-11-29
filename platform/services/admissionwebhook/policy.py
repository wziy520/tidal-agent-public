"""Pure admission policy: image references -> allow/deny decision.

The scan thresholds are deliberately *shared* with the Harbor MCP connector:
``ScanAdmissionPolicy`` and ``evaluate_scan_admission`` are the single source
of truth, so the interactive gate and the cluster admission gate cannot drift.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from services.admissionwebhook.models import (
    ImageReference,
    ImageReferenceError,
    parse_image_reference,
)
from services.mcpgateway.connectors.harbor import (
    ScanAdmissionPolicy,
    evaluate_scan_admission,
)

ADMISSION_REVIEW_VERSIONS = frozenset({"admission.k8s.io/v1", "admission.k8s.io/v1beta1"})
CHECKED_OPERATIONS = frozenset({"CREATE", "UPDATE"})
# Kinds matched by the ValidatingWebhookConfiguration and the PodSpec path that
# contains their containers.  A kind outside this table is a deployment error,
# so the gate fails closed instead of silently admitting it.
SPEC_PATHS: dict[str, tuple[str, ...]] = {
    "Pod": ("spec",),
    "Deployment": ("spec", "template", "spec"),
    "ReplicaSet": ("spec", "template", "spec"),
    "ReplicationController": ("spec", "template", "spec"),
    "StatefulSet": ("spec", "template", "spec"),
    "DaemonSet": ("spec", "template", "spec"),
    "Job": ("spec", "template", "spec"),
    "CronJob": ("spec", "jobTemplate", "spec", "template", "spec"),
}
CONTAINER_FIELDS = ("containers", "initContainers", "ephemeralContainers")
DEFAULT_EXEMPT_NAMESPACES = (
    "kube-system",
    "kube-public",
    "kube-node-lease",
    "cnpg-system",
    "cert-manager",
    # The webhook itself lives here; exempting the control-plane namespace
    # avoids a fail-closed bootstrap deadlock when the webhook is unavailable.
    "tidal-system",
)
_POLICY_FIELDS = (
    "require_digest",
    "require_signature",
    "allowed_registries",
    "max_images",
    "exempt_namespaces",
    "scan_policy",
)


class AdmissionInputError(ValueError):
    """A structurally invalid AdmissionReview or workload object."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class SignatureVerifier(Protocol):
    async def verify(self, image: ImageReference) -> Any: ...


ScanLookup = Callable[[ImageReference], Awaitable[Mapping[str, Any] | None]]
SignatureCheck = Callable[[ImageReference], Awaitable[Any]]


@dataclass(frozen=True)
class AdmissionPolicy:
    """Fail-closed image admission policy.

    ``allowed_registries=()`` means "any registry" (still requiring scan and
    digest); production values should always pin the Harbor host.  Registry
    entries support a leading ``*.`` wildcard for internal subdomains.
    """

    require_digest: bool = True
    require_signature: bool = False
    allowed_registries: tuple[str, ...] = ()
    max_images: int = 16
    exempt_namespaces: tuple[str, ...] = DEFAULT_EXEMPT_NAMESPACES
    scan_policy: ScanAdmissionPolicy = ScanAdmissionPolicy()

    def __post_init__(self) -> None:
        if not isinstance(self.require_digest, bool) or not isinstance(
            self.require_signature, bool
        ):
            raise ValueError("require_digest/require_signature must be booleans")
        registries = tuple(item.strip() if isinstance(item, str) else item for item in self.allowed_registries)
        if not all(isinstance(item, str) and item for item in registries):
            raise ValueError("allowed_registries must contain non-empty strings")
        namespaces = tuple(self.exempt_namespaces)
        if not all(isinstance(item, str) and item for item in namespaces):
            raise ValueError("exempt_namespaces must contain non-empty strings")
        if not isinstance(self.max_images, int) or isinstance(self.max_images, bool):
            raise ValueError("max_images must be an integer")
        if not 1 <= self.max_images <= 256:
            raise ValueError("max_images must be between 1 and 256")
        scan = ScanAdmissionPolicy.from_mapping(self.scan_policy)
        object.__setattr__(self, "allowed_registries", registries)
        object.__setattr__(self, "exempt_namespaces", namespaces)
        object.__setattr__(self, "scan_policy", scan)

    @classmethod
    def from_mapping(cls, value: AdmissionPolicy | Mapping[str, Any] | None) -> AdmissionPolicy:
        if value is None:
            return cls()
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise ValueError("admission policy must be a mapping or AdmissionPolicy")
        unknown = set(value) - set(_POLICY_FIELDS)
        if unknown:
            raise ValueError(f"unknown admission policy fields: {sorted(unknown)}")
        data = dict(value)
        for key in ("allowed_registries", "exempt_namespaces"):
            if key in data:
                items = data[key]
                if isinstance(items, str) or not isinstance(items, Sequence):
                    raise ValueError(f"{key} must be a list of strings")
                data[key] = tuple(items)
        return cls(**data)

    def registry_allowed(self, registry: str) -> bool:
        if not self.allowed_registries:
            return True
        target = registry.lower()
        for entry in self.allowed_registries:
            candidate = entry.lower()
            if candidate.startswith("*."):
                suffix = candidate[1:]
                if target.endswith(suffix) and target != suffix[1:]:
                    return True
            elif target == candidate:
                return True
        return False


@dataclass(frozen=True)
class ImageVerdict:
    image: ImageReference
    allowed: bool
    reasons: tuple[str, ...]
    scan: dict[str, Any] | None
    signature: dict[str, Any] | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "image": self.image.raw,
            "allowed": self.allowed,
            "reasons": list(self.reasons),
            "scan": self.scan,
            "signature": self.signature,
        }


@dataclass(frozen=True)
class AdmissionDecision:
    api_version: str
    uid: str
    allowed: bool
    reasons: tuple[str, ...]
    images: tuple[ImageVerdict, ...]
    message: str
    not_checked: bool = False

    def as_review(self) -> dict[str, Any]:
        status: dict[str, Any] = {
            "code": 200 if self.allowed else 403,
            "message": self.message,
        }
        if self.reasons:
            status["reason"] = "Forbidden"
        return {
            "apiVersion": self.api_version,
            "kind": "AdmissionReview",
            "response": {
                "uid": self.uid,
                "allowed": self.allowed,
                "status": status,
                **({"warnings": list(self.reasons)} if self.allowed and self.reasons else {}),
            },
        }


def _lookup_path(document: Mapping[str, Any], path: Sequence[str]) -> Any:
    current: Any = document
    for segment in path:
        if not isinstance(current, Mapping) or segment not in current:
            raise AdmissionInputError("invalid_object", f"object is missing {'.'.join(path)}")
        current = current[segment]
    return current


def extract_images(document: Mapping[str, Any], kind: str) -> tuple[ImageReference, ...]:
    """Return every container image in a workload object, in stable order."""

    path = SPEC_PATHS.get(kind)
    if path is None:
        raise AdmissionInputError("unsupported_kind", f"kind {kind} is not covered by image admission")
    pod_spec = _lookup_path(document, path)
    if not isinstance(pod_spec, Mapping):
        raise AdmissionInputError("invalid_object", "pod spec is not an object")
    raw_images: list[str] = []
    for field in CONTAINER_FIELDS:
        containers = pod_spec.get(field)
        if containers is None:
            continue
        if not isinstance(containers, list):
            raise AdmissionInputError("invalid_object", f"{field} is not a list")
        for container in containers:
            if not isinstance(container, Mapping):
                raise AdmissionInputError("invalid_object", f"{field} entry is not an object")
            image = container.get("image")
            if not isinstance(image, str) or not image.strip():
                raise AdmissionInputError("invalid_object", f"{field} entry has no image")
            raw_images.append(image)
    if not raw_images:
        raise AdmissionInputError("no_images", "workload declares no container images")
    try:
        return tuple(parse_image_reference(image) for image in raw_images)
    except ImageReferenceError as exc:
        raise AdmissionInputError("invalid_image", f"invalid container image: {exc}") from exc


def _request_namespace(request: Mapping[str, Any], document: Mapping[str, Any]) -> str:
    namespace = request.get("namespace")
    if isinstance(namespace, str) and namespace:
        return namespace
    metadata = document.get("metadata")
    if isinstance(metadata, Mapping):
        candidate = metadata.get("namespace")
        if isinstance(candidate, str) and candidate:
            return candidate
    return "default"


def _not_checked(api_version: str, uid: str, reason: str) -> AdmissionDecision:
    return AdmissionDecision(
        api_version=api_version,
        uid=uid,
        allowed=True,
        reasons=(reason,),
        images=(),
        message=f"not evaluated: {reason}",
        not_checked=True,
    )


async def evaluate_admission_review(
    review: Mapping[str, Any],
    policy: AdmissionPolicy | Mapping[str, Any] | None = None,
    *,
    scan_lookup: ScanLookup | None = None,
    signature_check: SignatureCheck | None = None,
) -> AdmissionDecision:
    """Evaluate one AdmissionReview.

    ``scan_lookup`` and ``signature_check`` are injected coroutines so the pure
    decision logic stays unit-testable.  Any lookup exception is treated as a
    missing scan/signature, which the policy then denies.
    """

    effective = AdmissionPolicy.from_mapping(policy)
    api_version = review.get("apiVersion")
    if not isinstance(api_version, str) or api_version not in ADMISSION_REVIEW_VERSIONS:
        raise AdmissionInputError("invalid_review", "unsupported AdmissionReview apiVersion")
    if review.get("kind") != "AdmissionReview":
        raise AdmissionInputError("invalid_review", "kind must be AdmissionReview")
    request = review.get("request")
    if not isinstance(request, Mapping):
        raise AdmissionInputError("invalid_review", "request is missing")
    uid = request.get("uid")
    if not isinstance(uid, str) or not uid:
        raise AdmissionInputError("invalid_review", "request.uid is missing")

    operation = request.get("operation")
    if isinstance(operation, str) and operation not in CHECKED_OPERATIONS:
        return _not_checked(api_version, uid, f"operation_{operation.lower()}")

    kind = request.get("kind")
    if not isinstance(kind, Mapping) or not isinstance(kind.get("kind"), str):
        raise AdmissionInputError("invalid_review", "request.kind is missing")
    kind_name = kind["kind"]
    document = request.get("object")
    if not isinstance(document, Mapping):
        raise AdmissionInputError("invalid_review", "request.object is missing")

    namespace = _request_namespace(request, document)
    if namespace in effective.exempt_namespaces:
        return _not_checked(api_version, uid, f"exempt_namespace_{namespace}")

    if kind_name not in SPEC_PATHS:
        raise AdmissionInputError(
            "unsupported_kind", f"kind {kind_name} is not covered by image admission"
        )
    images = extract_images(document, kind_name)
    if len(images) > effective.max_images:
        raise AdmissionInputError(
            "too_many_images", f"workload declares {len(images)} images (max {effective.max_images})"
        )

    verdicts: list[ImageVerdict] = []
    for image in images:
        reasons: list[str] = []
        if not effective.registry_allowed(image.registry):
            reasons.append("registry_not_allowed")
        if effective.require_digest and not image.pinned:
            reasons.append("digest_required")

        scan_payload: Mapping[str, Any] | None = None
        scan_result: dict[str, Any] | None = None
        if scan_lookup is not None:
            lookup_reasons: list[str] = []
            try:
                scan_payload = await scan_lookup(image)
            except Exception:  # noqa: BLE001 - fail closed on any upstream failure
                scan_payload = None
                lookup_reasons.append("scan_source_error")
            if scan_payload is None and not lookup_reasons:
                lookup_reasons.append("scan_source_unavailable")
            if scan_payload is not None:
                scan_result = evaluate_scan_admission(scan_payload, effective.scan_policy)
                reasons.extend(scan_result["reasons"])
            elif effective.scan_policy.require_scanned:
                reasons.extend(lookup_reasons or ["scan_missing"])
        elif effective.scan_policy.require_scanned:
            reasons.append("scan_source_unavailable")

        signature_result: dict[str, Any] | None = None
        if effective.require_signature:
            if signature_check is None:
                reasons.append("signature_verifier_unavailable")
            else:
                try:
                    raw_signature = await signature_check(image)
                except Exception:  # noqa: BLE001 - fail closed
                    raw_signature = None
                if raw_signature is None:
                    reasons.append("signature_unverified")
                else:
                    signature_result = (
                        raw_signature.as_dict()
                        if hasattr(raw_signature, "as_dict")
                        else dict(raw_signature)
                    )
                    if not signature_result.get("verified"):
                        reasons.append("signature_unverified")
        verdicts.append(
            ImageVerdict(
                image=image,
                allowed=not reasons,
                reasons=tuple(dict.fromkeys(reasons)),
                scan=scan_result,
                signature=signature_result,
            )
        )

    denied = [verdict for verdict in verdicts if not verdict.allowed]
    if not denied:
        message = f"admitted {len(verdicts)} image(s); digest, scan and signature policy satisfied"
        return AdmissionDecision(
            api_version=api_version,
            uid=uid,
            allowed=True,
            reasons=(),
            images=tuple(verdicts),
            message=message,
        )
    details = "; ".join(
        f"{verdict.image.raw}: {', '.join(verdict.reasons)}" for verdict in denied
    )
    return AdmissionDecision(
        api_version=api_version,
        uid=uid,
        allowed=False,
        reasons=tuple(
            dict.fromkeys(reason for verdict in denied for reason in verdict.reasons)
        ),
        images=tuple(verdicts),
        message=f"image admission denied: {details}",
    )