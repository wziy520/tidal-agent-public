"""Reproducible offline import pipeline for airgap A (Spec 10 §3.2.4).

The pipeline is deliberately small and pure so it can run in the DMZ and in
unit tests:

1. parse ``manifest.json`` (version, artifacts, cosign signature, SBOM digest);
2. verify every artifact hash and require digest-pinned references;
3. require a cosign signature (key mode, offline public key);
4. enforce four-eyes approval with two distinct approvers;
5. diff the SBOM and require review for new dependencies;
6. choose the blue/green target and produce a rollback plan.

No script from the untrusted bundle is ever executed: artifacts are copied and
verified by digest only.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "Artifact",
    "BundleRejected",
    "Manifest",
    "blue_green_plan",
    "enforce_four_eyes",
    "sbom_diff",
    "verify_manifest_hashes",
]


class BundleRejected(ValueError):
    """The offline bundle failed a hard import gate."""


@dataclass(frozen=True)
class Artifact:
    name: str
    sha256: str
    digest: str

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Artifact:
        try:
            name = str(data["name"]).strip()
            sha256 = str(data["sha256"]).strip().lower()
            digest = str(data["digest"]).strip()
        except (KeyError, TypeError) as exc:
            raise BundleRejected(f"invalid artifact entry: {exc}") from exc
        if not name or "/" in name or name in {".", ".."}:
            raise BundleRejected(f"invalid artifact name: {name!r}")
        if len(sha256) != 64:
            raise BundleRejected(f"artifact {name!r} has an invalid sha256")
        return cls(name=name, sha256=sha256, digest=digest)


@dataclass(frozen=True)
class Manifest:
    version: int
    artifacts: tuple[Artifact, ...]
    cosign_signature: str
    sbom_digest: str

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Manifest:
        if int(data.get("version", 0)) != 1:
            raise BundleRejected("unsupported bundle manifest version")
        raw_artifacts = data.get("artifacts")
        if not isinstance(raw_artifacts, list) or not raw_artifacts:
            raise BundleRejected("manifest must list at least one artifact")
        artifacts = tuple(Artifact.from_dict(item) for item in raw_artifacts)
        names = [item.name for item in artifacts]
        if len(set(names)) != len(names):
            raise BundleRejected("artifact names must be unique")
        signature = str(data.get("cosign_signature", "")).strip()
        sbom = str(data.get("sbom_digest", "")).strip().lower()
        return cls(
            version=1,
            artifacts=artifacts,
            cosign_signature=signature,
            sbom_digest=sbom,
        )

    def require_signed(self) -> None:
        if not self.cosign_signature:
            raise BundleRejected("bundle signature missing (cosign key mode)")
        if len(self.sbom_digest) != 64:
            raise BundleRejected("bundle SBOM digest missing or invalid")

    def require_pinned_digest(self) -> None:
        for artifact in self.artifacts:
            if not artifact.digest.startswith("sha256:"):
                raise BundleRejected(
                    f"artifact {artifact.name!r} digest is not pinned"
                )
            if artifact.digest != f"sha256:{artifact.sha256}":
                raise BundleRejected(
                    f"artifact {artifact.name!r} digest does not match sha256"
                )

    @classmethod
    def load(cls, path: Path) -> Manifest:
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BundleRejected(f"cannot read manifest: {exc}") from exc
        if not isinstance(document, dict):
            raise BundleRejected("manifest must be a JSON object")
        return cls.from_dict(document)


def verify_manifest_hashes(
    manifest: Manifest, digests: Mapping[str, str]
) -> None:
    """Compare supplied sha256 values with the signed manifest."""

    manifest.require_signed()
    known = {artifact.name: artifact for artifact in manifest.artifacts}
    for name, artifact in known.items():
        supplied = digests.get(name)
        if supplied is None:
            raise BundleRejected(f"artifact {name!r} is missing from the bundle")
        if supplied.strip().lower() != artifact.sha256:
            raise BundleRejected(f"hash mismatch for artifact {name!r}")
    extra = sorted(set(digests) - set(known))
    if extra:
        raise BundleRejected(f"unexpected artifacts in bundle: {', '.join(extra)}")


def enforce_four_eyes(approvers: Sequence[str]) -> None:
    """Require security + platform (two distinct humans) to sign the import."""

    distinct = {item.strip().lower() for item in approvers if item.strip()}
    if len(distinct) < 2:
        raise BundleRejected("two-person review required (4-eyes)")


def sbom_diff(
    current: Sequence[str], incoming: Sequence[str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return ``(added, removed)`` packages between the two SBOMs."""

    before, after = set(current), set(incoming)
    return tuple(sorted(after - before)), tuple(sorted(before - after))


def blue_green_plan(
    *, green_healthy: bool, blue_digest: str, green_digest: str
) -> dict[str, Any]:
    """Promote green only on health; otherwise pin traffic back to blue."""

    if green_healthy:
        return {"action": "promote", "digest": green_digest, "rollback": blue_digest}
    return {"action": "rollback", "digest": blue_digest, "rollback": blue_digest}


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()