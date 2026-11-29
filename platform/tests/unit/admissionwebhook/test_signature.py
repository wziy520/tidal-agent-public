"""cosign key-mode verification: pure parsing + a fake cosign binary."""

from __future__ import annotations

import json
import stat

import pytest

from services.admissionwebhook.models import parse_image_reference
from services.admissionwebhook.signature import (
    CosignCliVerifier,
    parse_cosign_output,
)

DIGEST = "sha256:" + "d" * 64
IMAGE = parse_image_reference(f"registry.internal/tidal/app:1@{DIGEST}")


def test_parse_valid_and_mismatched_digest() -> None:
    payload = [
        {
            "critical": {"image": {"docker-manifest-digest": DIGEST}},
            "optional": {"Subject": "ci@corp.internal"},
        }
    ]
    result = parse_cosign_output(payload, expected_digest=DIGEST)
    assert result.verified is True
    assert result.signer == "ci@corp.internal"
    assert result.digest == DIGEST
    mismatch = parse_cosign_output(payload, expected_digest="sha256:" + "e" * 64)
    assert mismatch.verified is False
    assert mismatch.reason == "digest_mismatch"
    assert parse_cosign_output([], expected_digest=DIGEST).reason == "no_signatures"
    assert parse_cosign_output("nope").verified is False


def _fake_binary(tmp_path, output: str, exit_code: int = 0) -> str:
    path = tmp_path / "cosign"
    path.write_text(f"#!/bin/sh\nprintf '%s' '{output}'\nexit {exit_code}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def test_command_is_key_mode_offline(tmp_path) -> None:
    key = tmp_path / "cosign.pub"
    key.write_text("public-key", encoding="utf-8")
    verifier = CosignCliVerifier(key_path=str(key), binary="/opt/cosign")
    command = verifier.command(IMAGE)
    assert command[:3] == ["/opt/cosign", "verify", "--key"]
    assert "--output" in command and "json" in command
    assert "--insecure-ignore-tlog=true" in command
    assert command[-1] == IMAGE.raw


async def test_verifies_with_fake_binary(tmp_path) -> None:
    key = tmp_path / "cosign.pub"
    key.write_text("public-key", encoding="utf-8")
    payload = json.dumps([{"critical": {"image": {"docker-manifest-digest": DIGEST}}}])
    verifier = CosignCliVerifier(
        key_path=str(key), binary=_fake_binary(tmp_path, payload)
    )
    result = await verifier.verify(IMAGE)
    assert result.verified is True
    assert result.digest == DIGEST


async def test_rejects_nonzero_exit_and_bad_json(tmp_path) -> None:
    key = tmp_path / "cosign.pub"
    key.write_text("public-key", encoding="utf-8")
    rejected = CosignCliVerifier(
        key_path=str(key), binary=_fake_binary(tmp_path, "denied", exit_code=1)
    )
    assert (await rejected.verify(IMAGE)).reason == "verification_failed"
    broken = CosignCliVerifier(
        key_path=str(key), binary=_fake_binary(tmp_path, "not-json")
    )
    assert (await broken.verify(IMAGE)).reason == "invalid_verifier_output"


async def test_missing_binary_fails_closed(tmp_path) -> None:
    key = tmp_path / "cosign.pub"
    key.write_text("public-key", encoding="utf-8")
    verifier = CosignCliVerifier(
        key_path=str(key), binary=str(tmp_path / "does-not-exist")
    )
    assert (await verifier.verify(IMAGE)).reason == "verifier_error"


def test_requires_existing_key(tmp_path) -> None:
    with pytest.raises(ValueError):
        CosignCliVerifier(key_path=str(tmp_path / "missing.pub"))
    key = tmp_path / "cosign.pub"
    key.write_text("k", encoding="utf-8")
    with pytest.raises(ValueError):
        CosignCliVerifier(key_path=str(key), timeout_s=0)