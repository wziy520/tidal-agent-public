"""Signed policy bundle lifecycle: digest, expiry, rollback and age.

The bundle is the unit of policy-as-code distribution.  Unsigned, expired,
stale, tampered or rolled-back bundles are rejected; a rejected bundle never
replaces the last-known-good one (Spec 10 §2.2.4, E1-T3).
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tidal.errors import ValidationError

FUTURE_SKEW_S = 60.0


class BundleRejected(ValidationError):
    """The bundle failed signature, freshness or monotonicity checks."""

    code = "policy_bundle_rejected"


class PolicyData(BaseModel):
    """Non-subject policy data (lists live in the signed bundle)."""

    model_config = ConfigDict(frozen=True)

    restricted_nationalities: frozenset[str] = frozenset()
    restricted_destinations: frozenset[str] = frozenset()
    allowed_egress_suffixes: frozenset[str] = frozenset()
    allowed_tools: frozenset[str] = frozenset()
    template_levels: dict[str, str] = Field(default_factory=dict)
    template_projects: dict[str, str] = Field(default_factory=dict)
    min_headroom: float = Field(default=0.0, ge=0.0, le=1.0)


class PolicyBundle(BaseModel):
    model_config = ConfigDict(frozen=True)

    version: str = Field(min_length=1, max_length=64)
    digest: str = Field(default="", max_length=64)
    signed: bool = False
    signature: str | None = Field(default=None, max_length=512)
    issued_at: datetime
    expires_at: datetime | None = None
    rego: str = ""
    data: PolicyData = Field(default_factory=PolicyData)

    @model_validator(mode="after")
    def _validate_times(self) -> PolicyBundle:
        _require_aware(self.issued_at, "issued_at")
        if self.expires_at is not None:
            _require_aware(self.expires_at, "expires_at")
            if self.expires_at <= self.issued_at:
                raise ValueError("expires_at must be after issued_at")
        return self


@runtime_checkable
class SignatureVerifier(Protocol):
    def verify(self, bundle: PolicyBundle) -> bool: ...


def bundle_digest(
    version: str, rego: str, data: PolicyData | dict[str, object]
) -> str:
    payload = data.model_dump(mode="json") if isinstance(data, PolicyData) else data
    canonical = json.dumps(
        {"version": version, "rego": rego, "data": payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def version_key(version: str) -> tuple[int, ...]:
    parts = tuple(int(part) for part in re.findall(r"\d+", version))
    return parts or (0,)


def verify_bundle(
    bundle: PolicyBundle,
    *,
    now: datetime,
    verifier: SignatureVerifier | None = None,
    previous_version: str | None = None,
    max_age_s: int = 86_400,
    require_signature: bool = True,
) -> None:
    """Raise :class:`BundleRejected` unless the bundle is safe to install."""

    _require_aware(now, "now")
    if require_signature:
        if not bundle.signed or not bundle.signature:
            raise BundleRejected("unsigned policy bundle")
        if verifier is None:
            raise BundleRejected("no signature verifier configured")
        if not verifier.verify(bundle):
            raise BundleRejected("policy bundle signature is invalid")
    if bundle.expires_at is not None and bundle.expires_at <= now:
        raise BundleRejected("policy bundle expired")
    age = (now - bundle.issued_at).total_seconds()
    if age < -FUTURE_SKEW_S:
        raise BundleRejected("policy bundle issued in the future")
    if age > max_age_s:
        raise BundleRejected("policy bundle is stale")
    if not bundle.digest:
        raise BundleRejected("policy bundle digest is missing")
    if bundle.digest != bundle_digest(bundle.version, bundle.rego, bundle.data):
        raise BundleRejected("policy bundle digest mismatch")
    if previous_version is not None and version_key(bundle.version) < version_key(
        previous_version
    ):
        raise BundleRejected(
            f"policy bundle rollback {bundle.version} < {previous_version}"
        )


class BundleStore:
    """Last-known-good bundle store; rejected bundles never replace it."""

    def __init__(self, bundle: PolicyBundle | None = None) -> None:
        self._bundle = bundle

    @property
    def current(self) -> PolicyBundle | None:
        return self._bundle

    @property
    def version(self) -> str:
        return self._bundle.version if self._bundle is not None else "builtin"

    @property
    def digest(self) -> str:
        return self._bundle.digest if self._bundle is not None else ""

    @property
    def data(self) -> PolicyData:
        return self._bundle.data if self._bundle is not None else PolicyData()

    def install(
        self,
        bundle: PolicyBundle,
        *,
        now: datetime,
        verifier: SignatureVerifier | None = None,
        max_age_s: int = 86_400,
        require_signature: bool = True,
    ) -> PolicyBundle:
        previous = self._bundle.version if self._bundle is not None else None
        verify_bundle(
            bundle,
            now=now,
            verifier=verifier,
            previous_version=previous,
            max_age_s=max_age_s,
            require_signature=require_signature,
        )
        self._bundle = bundle
        return bundle

    def age_s(self, now: datetime) -> float | None:
        if self._bundle is None:
            return None
        return max(0.0, (now - self._bundle.issued_at).total_seconds())


def _require_aware(value: datetime, field: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware")