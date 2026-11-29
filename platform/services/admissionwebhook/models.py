"""Image reference parsing and admission decision models."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

DEFAULT_REGISTRY = "docker.io"
MAX_IMAGE_LENGTH = 512
_DIGEST_RE = re.compile(r"^sha256:[a-f0-9]{64}$")
_TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_REGISTRY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
_REPOSITORY_RE = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*$")


class ImageReferenceError(ValueError):
    """Raised when a container image reference is malformed (fail-closed)."""


@dataclass(frozen=True)
class ImageReference:
    """A parsed, validated container image reference.

    ``digest`` is present only when the reference is content-addressed.  A
    reference may carry both a tag and a digest (``repo:tag@sha256:...``).
    """

    raw: str
    registry: str
    repository: str
    tag: str | None = None
    digest: str | None = None

    @property
    def pinned(self) -> bool:
        return self.digest is not None

    @property
    def reference(self) -> str:
        """The Harbor artifact reference used for scan lookups."""

        return self.digest or self.tag or "latest"

    @property
    def repository_parts(self) -> tuple[str, ...]:
        return tuple(self.repository.split("/"))

    def harbor_location(self, default_project: str | None = None) -> tuple[str, str]:
        """Split the image into a Harbor ``(project, repository)`` pair.

        When ``default_project`` is set (the usual Harbor proxy-cache layout),
        the whole upstream repository path is kept below that project.
        Otherwise the first path component is treated as the Harbor project.
        """

        parts = self.repository_parts
        if default_project:
            return default_project, self.repository
        if len(parts) == 1:
            return parts[0], parts[0]
        return parts[0], "/".join(parts[1:])

    def as_dict(self) -> dict[str, Any]:
        return {
            "raw": self.raw,
            "registry": self.registry,
            "repository": self.repository,
            "tag": self.tag,
            "digest": self.digest,
            "pinned": self.pinned,
        }


def parse_image_reference(
    raw: str, *, default_registry: str = DEFAULT_REGISTRY
) -> ImageReference:
    """Parse ``[registry/]repository[:tag][@sha256:digest]`` strictly.

    Rejects schemes, whitespace, control characters, empty path segments,
    uppercase repositories, invalid digests and tags.  This is deliberate:
    an image the webhook cannot unambiguously parse must never be admitted.
    """

    if not isinstance(raw, str):
        raise ImageReferenceError("image reference must be a string")
    value = raw.strip()
    if not value or len(value) > MAX_IMAGE_LENGTH:
        raise ImageReferenceError("image reference is empty or too long")
    if any(char.isspace() or ord(char) < 32 for char in value):
        raise ImageReferenceError("image reference contains whitespace/control characters")
    if "://" in value:
        raise ImageReferenceError("image reference must not contain a URL scheme")
    if value.count("@") > 1:
        raise ImageReferenceError("image reference contains multiple digests")

    name, digest = value, None
    if "@" in value:
        name, digest = value.split("@", 1)
        if not _DIGEST_RE.match(digest):
            raise ImageReferenceError("digest must be sha256:<64 lowercase hex>")

    if not name:
        raise ImageReferenceError("image repository is missing")
    components = name.split("/")
    if any(component in {"", ".", ".."} for component in components):
        raise ImageReferenceError("image reference contains an empty/dot path segment")

    first = components[0]
    # A single component is always a repository (``nginx:1.27``); a leading
    # component is a registry only when a path follows it.
    if len(components) > 1 and ("." in first or ":" in first or first == "localhost"):
        registry = first
        repository_parts = components[1:]
    else:
        registry = default_registry
        repository_parts = components
    if not _REGISTRY_RE.match(registry):
        raise ImageReferenceError("invalid registry host")
    if not repository_parts:
        raise ImageReferenceError("image repository is missing")

    tag = None
    last = repository_parts[-1]
    if ":" in last:
        last, tag = last.split(":", 1)
        if not _TAG_RE.match(tag):
            raise ImageReferenceError("invalid image tag")
        repository_parts[-1] = last
    repository = "/".join(repository_parts)
    if not repository or not _REPOSITORY_RE.match(repository):
        raise ImageReferenceError("repository must be lowercase docker path grammar")

    canonical = f"{registry}/{repository}"
    if tag:
        canonical = f"{canonical}:{tag}"
    if digest:
        canonical = f"{canonical}@{digest}"
    return ImageReference(
        raw=canonical,
        registry=registry,
        repository=repository,
        tag=tag,
        digest=digest,
    )