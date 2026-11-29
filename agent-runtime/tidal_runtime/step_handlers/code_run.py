"""code_run: allowlisted command execution in the gVisor sandbox.

Exit codes follow 01a section 11: 0 ok, 1 fatal, 2 retryable, 75 preempted,
76 timeout.  Exit 75 never consumes the engine retry budget.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import signal
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tidal.workflow import StepDef, StepResult

from tidal_runtime.errors import FatalError
from tidal_runtime.step_handlers.base import (
    audit_event,
    failure,
    resolved_inputs,
)

DEFAULT_ALLOWED_COMMANDS = frozenset(
    {
        "python",
        "python3",
        "pytest",
        "ruff",
        "mypy",
        "git",
        "make",
        "cmake",
        "gcc",
        "g++",
        "clang",
        "node",
        "npm",
        "npx",
        "java",
        "javac",
        "cargo",
        "go",
        "dotnet",
    }
)
MAX_OUTPUT_BYTES = 1024 * 1024


class CodeRunHandler:
    name = "code_run"

    def __init__(
        self,
        allowed_commands: set[str] | frozenset[str] | None = None,
        *,
        timeout_s: float = 600.0,
        workspace: str | None = None,
    ) -> None:
        self._allowed = frozenset(allowed_commands or DEFAULT_ALLOWED_COMMANDS)
        self._timeout_s = timeout_s
        self._workspace = workspace

    async def execute(self, step: StepDef, ctx: Any) -> StepResult:
        try:
            inputs = resolved_inputs(step, ctx)
            command = self._command(inputs)
            executable = Path(command[0]).name
            if executable not in self._allowed:
                await audit_event(
                    ctx,
                    "sandbox.code_run.rejected",
                    command=executable,
                    reason="command not allowlisted",
                )
                raise FatalError(f"command not allowlisted: {executable}")
            cwd = self._cwd(inputs, ctx)
            timeout_s = float(inputs.get("timeout_s") or self._timeout_s)
            env = self._env()
            await audit_event(
                ctx,
                "sandbox.code_run.started",
                command=executable,
                argv_count=len(command),
                cwd=cwd or "",
                timeout_s=timeout_s,
            )
            started = time.monotonic()
            try:
                process = await asyncio.create_subprocess_exec(
                    *command,
                    cwd=cwd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                    start_new_session=True,
                )
            except OSError as exc:
                await audit_event(
                    ctx,
                    "sandbox.code_run.failed",
                    command=executable,
                    reason=f"start: {exc}",
                )
                raise FatalError(f"failed to start command: {exc}") from exc
            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(), timeout=timeout_s
                )
            except TimeoutError:
                self._terminate(process)
                await process.wait()
                await audit_event(
                    ctx,
                    "sandbox.code_run.completed",
                    command=executable,
                    status="timeout",
                    exit=76,
                    duration_ms=int((time.monotonic() - started) * 1000),
                )
                return StepResult.fatal("command timed out", exit=76)

            out = stdout[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace")
            err = stderr[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace")
            exit_code = int(process.returncode or 0)
            await audit_event(
                ctx,
                "sandbox.code_run.completed",
                command=executable,
                status="ok" if exit_code == 0 else "failed",
                exit=exit_code,
                duration_ms=int((time.monotonic() - started) * 1000),
                stdout_bytes=len(stdout),
                stderr_bytes=len(stderr),
            )
            outputs = {
                "stdout": out,
                "stderr": err,
                "exit": exit_code,
                "command": executable,
            }
            if exit_code == 0:
                outputs = await self._project_outputs(step, outputs, ctx)
                return StepResult.ok(outputs)
            if exit_code == 2:
                return StepResult.retryable(
                    "command reported a retryable failure", **outputs
                )
            if exit_code == 75:
                return StepResult.preempted(exit=75)
            if exit_code == 76:
                return StepResult.fatal("command timed out", exit=76)
            return StepResult.fatal(
                f"command failed with exit code {exit_code}", **outputs
            )
        except FatalError as exc:
            return failure(exc)
        except Exception as exc:  # noqa: BLE001 - unexpected execution failure
            return failure(exc)

    @staticmethod
    def _command(inputs: Mapping[str, Any]) -> list[str]:
        raw = inputs.get("command") or inputs.get("cmd")
        if isinstance(raw, str):
            command = shlex.split(raw)
        elif isinstance(raw, (list, tuple)):
            command = [str(item) for item in raw]
        else:
            command = []
        if not command or not command[0]:
            raise FatalError("code_run requires command")
        if any("\x00" in item for item in command):
            raise FatalError("command contains a NUL byte")
        return command

    def _cwd(self, inputs: Mapping[str, Any], ctx: Any) -> str | None:
        raw = inputs.get("cwd")
        root = self._workspace or getattr(ctx, "workspace", None)
        if raw is None:
            return None if root is None else str(root)
        candidate = Path(str(raw))
        if ".." in candidate.parts:
            raise FatalError("cwd must not traverse upwards")
        if root is None:
            if candidate.is_absolute():
                raise FatalError("absolute cwd requires a workspace root")
            return str(candidate)
        root_path = Path(str(root)).resolve()
        resolved = (
            candidate.resolve()
            if candidate.is_absolute()
            else (root_path / candidate).resolve()
        )
        if resolved != root_path and root_path not in resolved.parents:
            raise FatalError("cwd escapes the workspace")
        return str(resolved)

    @staticmethod
    async def _project_outputs(
        step: StepDef, outputs: dict[str, Any], ctx: Any
    ) -> dict[str, Any]:
        """Satisfy declared file-style outputs with immutable artifacts."""

        sink = getattr(ctx, "artifacts", None)
        for name in step.outputs:
            key = str(name)
            if key in outputs:
                continue
            if key in {"smoke_ok", "ok", "success"}:
                outputs[key] = outputs.get("exit") == 0
                continue
            payload = outputs.get("stdout", "")
            if sink is not None and hasattr(sink, "put"):
                uri = await sink.put(key, str(payload).encode("utf-8"))
                outputs[key] = uri
            else:
                outputs[key] = payload
        return outputs

    @staticmethod
    def _terminate(process: Any) -> None:
        """Kill the whole process group, not just the direct child."""

        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            process.kill()

    @staticmethod
    def _env() -> dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        return env