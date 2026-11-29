"""cosign key-mode signature verification for air-gapped registries.

Production uses cosign *key mode* (Spec 10 §3.2): the public key is baked into
the webhook image/secret, and verification never reaches Fulcio/Rekor.  The
binary invocation is isolated here; parsing is a pure function so the decision
path is unit-tested without cosign installed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from services.admissionwebhook.models import ImageReference

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SignatureResult:
    verified: bool
    reason: str = ""
    signer: str = ""
    digest: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "verified": self.verified,
            "reason": self.reason,
            "signer": self.signer,
            "digest": self.digest,
        }


def parse_cosign_output(
    payload: Any, *, expected_digest: str | None = None
) -> SignatureResult:
    """Interpret ``cosign verify --output json``.

    cosign emits a JSON array with one entry per verified signature.  An entry
    proves the signature covers a manifest digest; when the admitted image is
    digest-pinned that digest must match exactly (tag-only images are already
    denied by ``require_digest`` before this point).
    """

    if not isinstance(payload, list) or not payload:
        return SignatureResult(False, "no_signatures")
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        critical = entry.get("critical")
        image = critical.get("image") if isinstance(critical, dict) else None
        digest = image.get("docker-manifest-digest") if isinstance(image, dict) else None
        if not isinstance(digest, str) or not digest.startswith("sha256:"):
            continue
        if expected_digest and digest != expected_digest:
            continue
        optional = entry.get("optional")
        signer = ""
        if isinstance(optional, dict):
            identity = optional.get("Subject") or optional.get("subject") or ""
            signer = identity if isinstance(identity, str) else ""
        return SignatureResult(True, "", signer=signer, digest=digest)
    return SignatureResult(False, "digest_mismatch" if expected_digest else "no_signatures")


@dataclass(frozen=True)
class CosignCliVerifier:
    """Run ``cosign verify --key`` against an air-gapped image.

    ``--insecure-ignore-tlog`` is required in air-gapped deployments because
    Rekor and Fulcio are unreachable; trust is anchored in the pre-provisioned
    public key instead.  Failures are returned, never raised.
    """

    key_path: str
    binary: str = "cosign"
    timeout_s: float = 10.0
    extra_args: tuple[str, ...] = ("--insecure-ignore-tlog=true",)

    def __post_init__(self) -> None:
        if not self.key_path or not Path(self.key_path).is_file():
            raise ValueError(f"cosign public key not found: {self.key_path}")
        if self.timeout_s <= 0:
            raise ValueError("timeout_s must be positive")

    def command(self, image: ImageReference) -> list[str]:
        return [
            self.binary,
            "verify",
            "--key",
            self.key_path,
            "--output",
            "json",
            *self.extra_args,
            image.raw,
        ]

    async def verify(self, image: ImageReference) -> SignatureResult:
        process: asyncio.subprocess.Process | None = None
        try:
            process = await asyncio.create_subprocess_exec(
                *self.command(image),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**os.environ, "COSIGN_EXPERIMENTAL": "1"},
            )
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=self.timeout_s
            )
        except (TimeoutError, OSError) as exc:
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()
            logger.warning(
                "cosign invocation failed",
                extra={"image": image.raw, "error": type(exc).__name__},
            )
            return SignatureResult(False, "verifier_error")
        if process.returncode != 0:
            logger.warning(
                "cosign verification rejected",
                extra={
                    "image": image.raw,
                    "returncode": process.returncode,
                    "stderr": stderr.decode("utf-8", "replace")[:512],
                },
            )
            return SignatureResult(False, "verification_failed")
        try:
            payload = json.loads(stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return SignatureResult(False, "invalid_verifier_output")
        return parse_cosign_output(payload, expected_digest=image.digest)