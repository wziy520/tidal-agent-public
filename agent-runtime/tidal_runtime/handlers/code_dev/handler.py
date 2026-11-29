"""code_dev handler: deterministic codemods + LLM skeleton with fallback."""

from __future__ import annotations

import asyncio
import io
import re
import shlex
import tarfile
from pathlib import Path, PurePosixPath
from typing import Any

from tidal.models import TaskType

from tidal_runtime.canonical import sha256_hex, sha256_json
from tidal_runtime.errors import FatalError
from tidal_runtime.handlers.base import HandlerResult, HandlerStatus
from tidal_runtime.handlers.code_dev.params import CodeDevParams
from tidal_runtime.handlers.common import (
    is_valid_unified_diff,
    make_patch,
    slug,
    truncate,
)

MAX_SNAPSHOT_BYTES = 20 * 1024**3
MAX_EXTRACTED_BYTES = 20 * 1024**3


class CodeDevHandler:
    task_type = TaskType.CODE_DEV
    params_model = CodeDevParams

    def validate_params(self, params: dict[str, Any]) -> CodeDevParams:
        return CodeDevParams.model_validate(params)

    async def run(self, ctx: Any, params: CodeDevParams) -> HandlerResult:
        checkpoint = await ctx.resume()
        state = dict(checkpoint.data) if checkpoint else {}
        completed = set(state.get("completed_ids", []))
        parts = list(state.get("patch_parts", []))
        fallback = bool(state.get("llm_fallback", False))
        if "materialize" not in completed:
            ctx.checkpoint_boundary(1)
            digest = await self._materialize(ctx, params)
            completed.add("materialize")
            await ctx.checkpoint(
                1,
                {
                    "completed_ids": sorted(completed),
                    "patch_parts": parts,
                    "llm_fallback": fallback,
                    "input_digest": digest,
                },
            )
        for index, target in enumerate(params.targets):
            step = 2 + index
            ctx.checkpoint_boundary(step)
            if target in completed:
                continue
            part, used_llm = await self._process(ctx, params, target)
            if part:
                parts.append(part)
            completed.add(target)
            fallback = fallback or not used_llm
            await ctx.checkpoint(
                step,
                {
                    "completed_ids": sorted(completed),
                    "patch_parts": parts,
                    "llm_fallback": fallback,
                },
            )
        ctx.checkpoint_boundary(2 + len(params.targets))
        return await self._finalize(ctx, params, parts, fallback)

    async def _materialize(self, ctx: Any, params: CodeDevParams) -> str:
        if params.snapshot_uri is None:
            return sha256_json({"targets": params.targets, "rules": params.rules})
        data = await ctx.objects.get_uri(params.snapshot_uri)
        if len(data) > MAX_SNAPSHOT_BYTES:
            raise FatalError("snapshot_too_large")
        digest = sha256_hex(data)
        if data[:2] == b"\x1f\x8b":
            self._safe_extract(ctx.workspace, data)
        return digest

    @staticmethod
    def _safe_extract(workspace: Path, data: bytes) -> None:
        extracted = 0
        try:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
                for member in archive.getmembers():
                    pure = PurePosixPath(member.name)
                    if pure.is_absolute() or ".." in pure.parts:
                        raise FatalError("snapshot_path_escape")
                    if member.issym() or member.islnk():
                        raise FatalError("snapshot_symlink_rejected")
                    extracted += member.size
                    if extracted > MAX_EXTRACTED_BYTES:
                        raise FatalError("snapshot_too_large")
                workspace.mkdir(parents=True, exist_ok=True)
                archive.extractall(workspace, filter="data")
        except tarfile.TarError as exc:
            raise FatalError("snapshot_invalid_tar") from exc

    async def _process(
        self, ctx: Any, params: CodeDevParams, target: str
    ) -> tuple[str, bool]:
        before = self._read_target(ctx, target)
        if params.mode == "codemod":
            after = self._apply_rules(before, params.rules)
            return make_patch(target, before, after), True
        llm_part = await self._try_llm(ctx, params, target, before)
        if llm_part is not None:
            return llm_part, True
        return self._template_patch(target, before, params.mode), False

    @staticmethod
    def _read_target(ctx: Any, target: str) -> str:
        path = (ctx.workspace / target).resolve()
        workspace = ctx.workspace.resolve()
        if workspace != path and workspace not in path.parents:
            raise FatalError("target_path_escape")
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8", errors="replace")

    @staticmethod
    def _apply_rules(content: str, rules: list[str]) -> str:
        result = content
        for rule in rules:
            pattern, separator, replacement = rule.partition("=>")
            if not separator or not pattern:
                raise FatalError("invalid_codemod_rule")
            try:
                result = re.sub(pattern, replacement, result)
            except re.error as exc:
                raise FatalError(f"invalid_codemod_regex: {exc}") from exc
        return result

    async def _try_llm(
        self, ctx: Any, params: CodeDevParams, target: str, before: str
    ) -> str | None:
        model = params.model_alias or ctx.task.model_alias
        intent = (
            f"\ninstruction: {params.instruction.strip()}"
            if params.instruction and params.instruction.strip()
            else ""
        )
        messages = [
            {
                "role": "system",
                "content": (
                    "Return ONLY a unified diff (--- a/..., +++ b/..., @@ hunks) "
                    "adding deterministic tests. No prose."
                ),
            },
            {
                "role": "user",
                "content": f"file: {target}{intent}\n---\n{before[:4000]}",
            },
        ]
        try:
            response = await ctx.llm.chat(messages, model=model)
            ctx.record_usage(tokens=response.usage.total_tokens)
        except Exception:  # noqa: BLE001 - LLM is optional; fall back deterministically
            return None
        return response.content if is_valid_unified_diff(response.content) else None

    @staticmethod
    def _template_patch(target: str, before: str, mode: str) -> str:
        path = PurePosixPath(target)
        test_path = f"tests/test_{slug(path.stem)}.py"
        header = f"# generated by TidalAgent ({mode})\n"
        after = header + (
            "def test_generated_placeholder():\n"
            "    # TODO: assert the behaviour of the target module\n"
            "    assert True\n"
        )
        return make_patch(test_path, "", after)

    async def _finalize(
        self,
        ctx: Any,
        params: CodeDevParams,
        parts: list[str],
        fallback: bool,
    ) -> HandlerResult:
        patch = "\n".join(part for part in parts if part)
        payload = patch.encode("utf-8")
        if len(payload) > params.max_patch_bytes:
            raise FatalError("patch_too_large")
        summary = (
            f"# code_dev {params.mode}\n\n"
            f"- targets: {len(params.targets)}\n"
            f"- patch bytes: {len(payload)}\n"
            f"- llm_fallback: {str(fallback).lower()}\n"
        )
        await ctx.artifacts.put("fix.patch", payload)
        await ctx.artifacts.put("summary.md", summary.encode("utf-8"))
        status = HandlerStatus.SUCCEEDED
        error = None
        if params.validate_command:
            ok, log = await self._validate(ctx, params.validate_command)
            await ctx.artifacts.put("validate.log", truncate(log, 200_000).encode())
            if not ok:
                status, error = HandlerStatus.FATAL, "validation_failed"
        await ctx.artifacts.write_manifest(self.task_type.value)
        return HandlerResult(
            status=status,
            summary={
                "mode": params.mode,
                "targets": len(params.targets),
                "patch_bytes": len(payload),
                "llm_fallback": fallback,
            },
            artifacts=tuple(ctx.artifacts.files),
            tokens_used=ctx.usage.tokens,
            cpu_seconds=ctx.usage.cpu_seconds,
            error=error,
        )

    @staticmethod
    async def _validate(ctx: Any, command: str) -> tuple[bool, str]:
        try:
            process = await asyncio.create_subprocess_exec(
                *shlex.split(command),
                cwd=str(ctx.workspace),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except OSError as exc:
            return False, f"spawn_failed: {exc}"
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout=600)
        except TimeoutError:
            process.kill()
            return False, "validation_timeout"
        return process.returncode == 0, output.decode("utf-8", errors="replace")