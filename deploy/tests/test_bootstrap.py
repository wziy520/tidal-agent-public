"""T-DEP-08: scripts/bootstrap.sh dry-run, idempotence and failure paths."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from conftest import REPO_ROOT

BOOTSTRAP = REPO_ROOT / "scripts" / "bootstrap.sh"


def _run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged = dict(os.environ)
    merged.update(env or {})
    return subprocess.run(
        ["/bin/bash", str(BOOTSTRAP), *args],
        capture_output=True,
        text=True,
        timeout=120,
        env=merged,
        check=False,
    )


def test_script_exists_and_executable() -> None:
    assert BOOTSTRAP.is_file()
    assert os.access(BOOTSTRAP, os.X_OK), "bootstrap.sh must be executable"


def test_help() -> None:
    result = _run("--help")
    assert result.returncode == 0
    assert "--dry-run" in result.stdout
    assert "--reset" in result.stdout
    assert "--memory" in result.stdout


def test_dry_run_prints_ten_steps_without_side_effects(tmp_path: Path) -> None:
    # Isolated HOME ensures the dry run never creates ~/.tidal state.
    result = _run(
        "--dry-run",
        "--no-console",
        env={"HOME": str(tmp_path), "TIDAL_HOME": str(tmp_path / ".tidal")},
    )
    assert result.returncode == 0, result.stderr
    output = result.stdout + result.stderr
    assert "[dry-run]" in output
    for step in range(1, 11):
        assert re.search(rf"\[{step}/10\]", output), f"missing step {step}"
    assert not (tmp_path / ".tidal").exists()


def test_dry_run_is_idempotent() -> None:
    first = _run("--dry-run")
    second = _run("--dry-run")
    assert first.returncode == second.returncode == 0
    assert first.stdout == second.stdout


def test_reset_only_affects_dry_run_note() -> None:
    result = _run("--dry-run", "--reset")
    assert result.returncode == 0
    assert "reset" in result.stdout.lower()


def test_missing_dependency_fails_nonzero(tmp_path: Path) -> None:
    result = _run(
        "--check-only",
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path),
        },
    )
    assert result.returncode != 0
    output = (result.stdout + result.stderr).lower()
    assert "docker" in output or "python" in output


def test_memory_mode_is_explicit() -> None:
    result = _run("--dry-run", "--memory")
    assert result.returncode == 0
    output = (result.stdout + result.stderr).lower()
    assert "memory" in output
    assert "compose" in output or "docker" in output