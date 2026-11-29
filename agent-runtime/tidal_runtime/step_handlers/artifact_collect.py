"""artifact_collect: register/hash artifacts, apply DLP and classification.

Manifests carry name/uri/size/sha256 and persist the classification and
downloadable flags.  L3/L4 manifests are not downloadable by default; a DLP
hit blocks the whole step.  Declared input names may reference existing
artifacts or carry inline payloads, which are materialised through the
artifact sink (so 大型科技制造企业 domain handler outputs become immutable artifacts).
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any

from tidal.workflow import StepDef, StepResult

from tidal_runtime.errors import FatalError
from tidal_runtime.step_handlers.base import (
    as_bytes,
    canonical_bytes,
    context_value,
    failure,
    resolved_inputs,
    task_id,
)

NO_DOWNLOAD_CLASSIFICATIONS = frozenset({"L3", "L4"})
CONTROL_INPUTS = frozenset(
    {"artifacts", "items", "classification", "downloadable", "refs", "source"}
)
URI_SCHEMES = ("s3://", "files://", "memory://", "artifact://", "https://")


class ArtifactCollectHandler:
    name = "artifact_collect"

    def __init__(self, dlp_scan: Any = None) -> None:
        self._dlp_scan = dlp_scan

    async def execute(self, step: StepDef, ctx: Any) -> StepResult:
        try:
            inputs = resolved_inputs(step, ctx)
            declared = inputs.get("artifacts") or inputs.get("items")
            files = await self._collect(declared, inputs, ctx)
            classification = self._classification(inputs, ctx)
            manifest = {
                "task_id": task_id(ctx),
                "classification": classification,
                "downloadable": classification not in NO_DOWNLOAD_CLASSIFICATIONS,
                "files": files,
            }
            uri = await self._write_manifest(ctx, manifest)
            outputs: dict[str, Any] = {
                "artifact_manifest": manifest,
                "manifest": manifest,
                "manifest_uri": uri,
            }
            for name in step.outputs:
                outputs.setdefault(str(name), manifest)
            return StepResult.ok(
                outputs,
                artifacts={item["name"]: item["uri"] for item in files},
                detail={"classification": classification, "files": len(files)},
            )
        except FatalError as exc:
            return failure(exc)
        except Exception as exc:  # noqa: BLE001 - storage outages retry
            return StepResult.retryable(str(exc) or "artifact_collect failed")

    @staticmethod
    def _classification(inputs: Mapping[str, Any], ctx: Any) -> str:
        value = (
            inputs.get("classification")
            or context_value(ctx, "clearance", None)
            or context_value(ctx, "data_level", None)
            or "L2"
        )
        # ``data_level`` may arrive as the domain enum (control-plane callers)
        # or as a plain string (sandbox TaskSpec): normalise both.
        classification = str(getattr(value, "value", value)).upper()
        if classification not in {"L1", "L2", "L3", "L4"}:
            raise FatalError(f"invalid artifact classification: {value!r}")
        return classification

    async def _collect(
        self, declared: Any, inputs: Mapping[str, Any], ctx: Any
    ) -> list[dict[str, Any]]:
        artifacts = getattr(ctx, "artifacts", None)
        if isinstance(declared, str) and declared.startswith("${"):
            declared = None
        if declared is None:
            payloads = {
                str(name): value
                for name, value in inputs.items()
                if str(name) not in CONTROL_INPUTS and value not in (None, "", [], {})
            }
            if payloads:
                candidates = await self._payload_candidates(payloads, ctx)
            else:
                candidates = list(getattr(artifacts, "files", None) or [])
        else:
            candidates = await self._declared_candidates(declared, ctx)
        collected: list[dict[str, Any]] = []
        for candidate in candidates:
            entry = self._entry(candidate)
            if self._dlp_scan is not None:
                await self._dlp(entry, ctx)
            collected.append(entry)
        return collected

    async def _declared_candidates(self, declared: Any, ctx: Any) -> list[Any]:
        artifacts = getattr(ctx, "artifacts", None)
        if not isinstance(declared, (list, tuple)):
            raise FatalError("artifact_collect artifacts must be a list")
        candidates: list[Any] = []
        for item in declared:
            if isinstance(item, Mapping):
                candidates.append(item)
            elif isinstance(item, str):
                ref = (
                    artifacts.ref(item)
                    if artifacts is not None and hasattr(artifacts, "ref")
                    else None
                )
                if ref is None:
                    raise FatalError(f"unknown artifact: {item}")
                candidates.append(ref)
            else:
                raise FatalError("invalid artifact reference")
        return candidates

    async def _payload_candidates(
        self, payloads: Mapping[str, Any], ctx: Any
    ) -> list[Any]:
        artifacts = getattr(ctx, "artifacts", None)
        candidates: list[Any] = []
        for name, value in payloads.items():
            if isinstance(value, Mapping) and value.get("uri") and value.get("name"):
                candidates.append(value)
                continue
            if isinstance(value, str) and value.startswith(URI_SCHEMES):
                ref = (
                    artifacts.ref(name)
                    if artifacts is not None and hasattr(artifacts, "ref")
                    else None
                )
                candidates.append(ref or {"name": name, "uri": value})
                continue
            blob = as_bytes(value)
            if artifacts is None or not hasattr(artifacts, "put"):
                raise FatalError("artifact sink is not available")
            uri = await artifacts.put(name, blob)
            candidates.append(
                {
                    "name": name,
                    "uri": uri,
                    "size": len(blob),
                    "sha256": hashlib.sha256(blob).hexdigest(),
                }
            )
        return candidates

    @staticmethod
    def _entry(candidate: Any) -> dict[str, Any]:
        if isinstance(candidate, Mapping):
            name = str(candidate.get("name", ""))
            uri = str(candidate.get("uri", ""))
            raw_size = candidate.get("size", 0)
            sha256 = str(candidate.get("sha256", ""))
        else:
            name = str(getattr(candidate, "name", ""))
            uri = str(getattr(candidate, "uri", ""))
            raw_size = getattr(candidate, "size", 0)
            sha256 = str(getattr(candidate, "sha256", ""))
        if not name or not uri:
            raise FatalError("artifact is missing name or uri")
        try:
            size = int(raw_size or 0)
        except (TypeError, ValueError) as exc:
            raise FatalError(f"artifact {name} has an invalid size") from exc
        if size < 0:
            raise FatalError(f"artifact {name} has a negative size")
        return {"name": name, "uri": uri, "size": size, "sha256": sha256}

    async def _dlp(self, entry: dict[str, Any], ctx: Any) -> None:
        objects = getattr(ctx, "objects", None)
        if objects is None:
            return
        try:
            data = await objects.get_uri(entry["uri"])
        except Exception as exc:  # noqa: BLE001 - cannot scan => fail closed
            raise FatalError(f"dlp scan unavailable for {entry['name']}: {exc}") from exc
        if self._dlp_scan(entry["name"], data):
            raise FatalError(f"dlp blocked artifact: {entry['name']}")

    @staticmethod
    async def _write_manifest(ctx: Any, manifest: Mapping[str, Any]) -> str:
        artifacts = getattr(ctx, "artifacts", None)
        if artifacts is not None and hasattr(artifacts, "write_manifest"):
            try:
                return await artifacts.write_manifest(
                    "artifact_collect", dict(manifest)
                )
            except TypeError:
                return await artifacts.write_manifest("artifact_collect")
        objects = getattr(ctx, "objects", None)
        if objects is not None:
            return await objects.put(
                "artifacts/manifest.json", canonical_bytes(dict(manifest))
            )
        raise FatalError("no artifact store available for the manifest")