"""Image reference parsing is strict and fail-closed."""

from __future__ import annotations

import pytest

from services.admissionwebhook.models import ImageReferenceError, parse_image_reference

DIGEST = "sha256:" + "a" * 64


def test_parses_registry_repository_tag_and_digest() -> None:
    image = parse_image_reference(f"registry.internal/tidal/team/app:1.2.3@{DIGEST}")
    assert image.registry == "registry.internal"
    assert image.repository == "tidal/team/app"
    assert image.tag == "1.2.3"
    assert image.digest == DIGEST
    assert image.pinned is True
    assert image.reference == DIGEST
    assert image.harbor_location() == ("tidal", "team/app")
    assert image.harbor_location("proxy") == ("proxy", "tidal/team/app")


def test_docker_hub_default_and_single_component_tag() -> None:
    image = parse_image_reference("nginx:1.27")
    assert image.registry == "docker.io"
    assert image.repository == "nginx"
    assert image.tag == "1.27"
    assert image.pinned is False
    assert image.reference == "1.27"


def test_registry_with_port_and_localhost() -> None:
    image = parse_image_reference("localhost:5000/team/app")
    assert image.registry == "localhost:5000"
    assert image.repository == "team/app"
    assert image.reference == "latest"
    assert image.harbor_location() == ("team", "app")


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "https://registry.internal/tidal/app:1",
        "registry.internal/tidal/app:",
        "registry.internal/Tidal/App:1",
        "registry.internal/tidal/app@sha256:ABC",
        "registry.internal/tidal/app@sha256:" + "a" * 63,
        "registry.internal//app:1",
        "registry.internal/../app:1",
        "registry.internal/tidal/app:1@sha256:"
        + "a" * 64
        + "@sha256:"
        + "b" * 64,
        "registry.internal/tidal/app:bad tag",
    ],
)
def test_rejects_malformed_references(raw: str) -> None:
    with pytest.raises(ImageReferenceError):
        parse_image_reference(raw)


def test_rejects_non_string() -> None:
    with pytest.raises(ImageReferenceError):
        parse_image_reference(123)  # type: ignore[arg-type]