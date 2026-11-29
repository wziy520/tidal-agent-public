"""code_dev params (US-101/US-106/US-245/US-211)."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Literal

from pydantic import Field, model_validator

from tidal_runtime.handlers.base import HandlerParams

ALLOWED_COMMAND_PREFIXES = (
    "python -m compileall",
    "python3 -m compileall",
    "compileall",
    "tsc --noEmit",
    "ruff check",
    "pytest",
)


class RepoRef(HandlerParams):
    url: str | None = None
    ref: str | None = None


class CodeDevParams(HandlerParams):
    mode: Literal["unit_test_backfill", "codemod", "migration"] = "unit_test_backfill"
    snapshot_uri: str | None = None
    repo: RepoRef | None = None
    targets: list[str] = Field(min_length=1, max_length=500)
    rules: list[str] = Field(default_factory=list)
    # The platform submission carries the user's intent (US-101/US-106); the
    # handler must forward it to the model instead of silently dropping it.
    instruction: str | None = Field(default=None, max_length=20_000)
    patch_format: Literal["unified", "git"] = "unified"
    validate_command: str | None = None
    max_patch_bytes: int = Field(default=5_000_000, ge=1, le=50_000_000)
    model_alias: str | None = None

    @model_validator(mode="after")
    def _check_inputs(self) -> CodeDevParams:
        if (self.snapshot_uri is None) == (self.repo is None):
            raise ValueError("snapshot_uri 与 repo 必须二选一")
        for target in self.targets:
            _validate_target(target)
        if self.validate_command is not None:
            _validate_command(self.validate_command)
        if self.model_alias is not None and self.model_alias.startswith(
            ("http://", "https://")
        ):
            raise ValueError("model_alias must be a gateway alias")
        return self


def _validate_target(target: str) -> None:
    path = PurePosixPath(target)
    if not target or "\x00" in target or "\\" in target:
        raise ValueError(f"非法目标路径: {target}")
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"非法目标路径: {target}")
    if not path.parts:
        raise ValueError(f"非法目标路径: {target}")


def _validate_command(command: str) -> None:
    normalized = " ".join(command.split())
    if not any(normalized.startswith(prefix) for prefix in ALLOWED_COMMAND_PREFIXES):
        raise ValueError("validate_command is not in the allowlist")