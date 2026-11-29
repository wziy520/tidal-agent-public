"""Harbor image-registry connector A06 (read-only project/artifact/scan).

P2 gap from the iteration-6 review: Harbor was only wired for
``imagePullSecrets``.  This adapter adds a real, robot-credential-scoped Harbor
API v2 surface for inventory and vulnerability scan summaries.  It never
exposes delete/promote operations or raw image layers.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from services.mcpgateway.connectors._util import (
    bounded_int,
    optional_str,
    pick,
    required_str,
)
from services.mcpgateway.connectors.base import (
    AuditSink,
    Connector,
    ConnectorContext,
    ConnectorError,
    CredentialProvider,
    ToolSpec,
)
from services.mcpgateway.connectors.http import UpstreamHttp

_SCAN_KEY = "application/vnd.security.vulnerability.report; version=1.1"

_LIST_PROJECTS = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "maxLength": 128},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
    },
    "additionalProperties": False,
}
_LIST_ARTIFACTS = {
    "type": "object",
    "properties": {
        "project": {"type": "string", "minLength": 1, "maxLength": 128},
        "repository": {"type": "string", "minLength": 1, "maxLength": 512},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
    },
    "required": ["project", "repository"],
    "additionalProperties": False,
}
_SCAN_REPORT = {
    "type": "object",
    "properties": {
        "project": {"type": "string", "minLength": 1, "maxLength": 128},
        "repository": {"type": "string", "minLength": 1, "maxLength": 512},
        "reference": {"type": "string", "minLength": 1, "maxLength": 256},
    },
    "required": ["project", "repository", "reference"],
    "additionalProperties": False,
}


COUNT_KEYS = ("total", "critical", "high", "medium", "low", "fixable")
_POLICY_FIELDS = (
    "require_scanned",
    "max_critical",
    "max_high",
    "max_medium",
    "allowed_statuses",
)


@dataclass(frozen=True)
class ScanAdmissionPolicy:
    """Scan thresholds an image must satisfy before it is admitted.

    Defaults are fail-closed: the artifact must have a successful scan, no
    critical and no high findings.  Medium findings are advisory unless a
    ``max_medium`` bound is set.  ``require_scanned=False`` is the explicit
    escape hatch for registries that do not run a scanner yet.
    """

    require_scanned: bool = True
    max_critical: int = 0
    max_high: int = 0
    max_medium: int | None = None
    allowed_statuses: tuple[str, ...] = ("Success",)

    def __post_init__(self) -> None:
        for name in ("max_critical", "max_high"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if self.max_medium is not None and (
            not isinstance(self.max_medium, int)
            or isinstance(self.max_medium, bool)
            or self.max_medium < 0
        ):
            raise ValueError("max_medium must be None or a non-negative integer")
        if not isinstance(self.require_scanned, bool):
            raise ValueError("require_scanned must be a boolean")
        statuses = tuple(self.allowed_statuses)
        if not statuses or not all(isinstance(item, str) and item for item in statuses):
            raise ValueError("allowed_statuses must be a non-empty tuple of strings")
        object.__setattr__(self, "allowed_statuses", statuses)

    @classmethod
    def from_mapping(
        cls, value: ScanAdmissionPolicy | Mapping[str, Any] | None
    ) -> ScanAdmissionPolicy:
        if value is None:
            return cls()
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise ValueError("scan_policy must be a mapping or ScanAdmissionPolicy")
        unknown = set(value) - set(_POLICY_FIELDS)
        if unknown:
            raise ValueError(f"unknown scan_policy fields: {sorted(unknown)}")
        data = dict(value)
        statuses = data.get("allowed_statuses")
        if statuses is not None and not isinstance(statuses, (list, tuple)):
            raise ValueError("allowed_statuses must be a list of strings")
        if statuses is not None:
            data["allowed_statuses"] = tuple(statuses)
        return cls(**data)

    def as_dict(self) -> dict[str, Any]:
        return {
            "require_scanned": self.require_scanned,
            "max_critical": self.max_critical,
            "max_high": self.max_high,
            "max_medium": self.max_medium,
            "allowed_statuses": list(self.allowed_statuses),
        }


def evaluate_scan_admission(
    scan: Mapping[str, Any] | None,
    policy: ScanAdmissionPolicy | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply ``policy`` to one Harbor scan summary (pure, fail-closed)."""

    effective = ScanAdmissionPolicy.from_mapping(policy)
    payload = scan or {}
    raw_status = payload.get("status")
    status = raw_status if isinstance(raw_status, str) and raw_status else "not_scanned"
    raw_counts = payload.get("summary")
    counts = raw_counts if isinstance(raw_counts, Mapping) else None
    reasons: list[str] = []

    if effective.require_scanned:
        if status.lower() == "not_scanned":
            reasons.append("scan_missing")
        elif status not in effective.allowed_statuses:
            reasons.append("scan_incomplete")
        elif counts is None:
            reasons.append("scan_summary_missing")

    numbers: dict[str, int] = {}
    invalid_counts = False
    for key in COUNT_KEYS:
        raw = counts.get(key) if counts is not None else 0
        try:
            numbers[key] = max(0, int(raw or 0))
        except (TypeError, ValueError):
            invalid_counts = True
            numbers[key] = 0
    if invalid_counts and effective.require_scanned:
        reasons.append("scan_summary_invalid")
    if numbers["critical"] > effective.max_critical:
        reasons.append("critical_vulnerabilities")
    if numbers["high"] > effective.max_high:
        reasons.append("high_vulnerabilities")
    if effective.max_medium is not None and numbers["medium"] > effective.max_medium:
        reasons.append("medium_vulnerabilities")

    return {
        "allowed": not reasons,
        "decision": "allow" if not reasons else "deny",
        "reasons": reasons,
        "status": status,
        "severity": payload.get("severity"),
        "counts": numbers if counts is not None else None,
        "policy": effective.as_dict(),
    }


def _scan_summary(artifact: dict[str, Any]) -> dict[str, Any]:
    overview = artifact.get("scan_overview")
    report = overview.get(_SCAN_KEY) if isinstance(overview, dict) else None
    if not isinstance(report, dict):
        return {"status": "not_scanned", "summary": None}
    summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
    return {
        "status": report.get("scan_status") or "unknown",
        "severity": report.get("severity"),
        "start_time": report.get("start_time"),
        "duration_s": report.get("duration"),
        "summary": {
            key: int(summary.get(key) or 0)
            for key in ("total", "critical", "high", "medium", "low", "fixable")
        }
        if summary
        else None,
        "scanner": (report.get("scanner") or {}).get("name")
        if isinstance(report.get("scanner"), dict)
        else None,
    }


def build_harbor_connector(
    *,
    server_name: str = "harbor",
    base_url: str,
    credentials: CredentialProvider,
    transport: Any | None = None,
    audit: AuditSink | None = None,
    gateway_token: str = "",
    pinned_uids: dict[str, str] | None = None,
    scan_policy: ScanAdmissionPolicy | Mapping[str, Any] | None = None,
) -> Connector:
    upstream = UpstreamHttp(base_url, transport=transport)
    policy = ScanAdmissionPolicy.from_mapping(scan_policy)

    def headers(ctx: ConnectorContext) -> dict[str, str]:
        return ctx.upstream_headers()

    async def list_projects(
        ctx: ConnectorContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        limit = bounded_int(args, "limit", default=50, minimum=1, maximum=200)
        params: dict[str, Any] = {"page": 1, "page_size": limit}
        name = optional_str(args, "name", max_length=128)
        if name:
            params["name"] = name
        response = await upstream.request(
            "GET", "/api/v2/projects", headers=headers(ctx), params=params
        )
        data = response.json()
        if not isinstance(data, list):
            raise ConnectorError("UPSTREAM_INVALID_JSON", "project list is not an array")
        return {
            "items": [
                pick(item, ("project_id", "name", "public", "repo_count"))
                for item in data[:limit]
                if isinstance(item, dict)
            ],
            "truncated": len(data) > limit,
        }

    def artifact_path(project: str, repository: str) -> str:
        return (
            f"/api/v2/projects/{quote(project, safe='')}"
            f"/repositories/{quote(repository, safe='')}/artifacts"
        )

    async def list_artifacts(
        ctx: ConnectorContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        project = required_str(args, "project", max_length=128)
        repository = required_str(args, "repository", max_length=512)
        limit = bounded_int(args, "limit", default=50, minimum=1, maximum=200)
        response = await upstream.request(
            "GET",
            artifact_path(project, repository),
            headers=headers(ctx),
            params={"page": 1, "page_size": limit, "with_scan_overview": "true", "with_tag": "true"},
        )
        data = response.json()
        if not isinstance(data, list):
            raise ConnectorError("UPSTREAM_INVALID_JSON", "artifact list is not an array")
        items = []
        for artifact in data[:limit]:
            if not isinstance(artifact, dict):
                continue
            tags = [
                tag.get("name")
                for tag in (artifact.get("tags") or [])
                if isinstance(tag, dict) and tag.get("name")
            ]
            scan = _scan_summary(artifact)
            items.append(
                {
                    **pick(artifact, ("digest", "type", "media_type", "size", "push_time")),
                    "tags": tags,
                    "scan": scan,
                    "admission": evaluate_scan_admission(scan, policy),
                }
            )
        return {"items": items, "truncated": len(data) > limit}

    async def _report(
        ctx: ConnectorContext,
        project: str,
        repository: str,
        reference: str,
    ) -> dict[str, Any]:
        response = await upstream.request(
            "GET",
            f"{artifact_path(project, repository)}/{quote(reference, safe='')}",
            headers=headers(ctx),
            params={"with_scan_overview": "true", "with_tag": "true"},
        )
        data = response.json()
        if not isinstance(data, dict):
            raise ConnectorError("UPSTREAM_INVALID_JSON", "artifact is not an object")
        scan = _scan_summary(data)
        return {
            "project": project,
            "repository": repository,
            "reference": reference,
            "digest": data.get("digest"),
            "scan": scan,
            "admission": evaluate_scan_admission(scan, policy),
        }

    async def get_scan_report(
        ctx: ConnectorContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        return await _report(
            ctx,
            required_str(args, "project", max_length=128),
            required_str(args, "repository", max_length=512),
            required_str(args, "reference", max_length=256),
        )

    async def check_admission(
        ctx: ConnectorContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        report = await _report(
            ctx,
            required_str(args, "project", max_length=128),
            required_str(args, "repository", max_length=512),
            required_str(args, "reference", max_length=256),
        )
        return {
            "project": report["project"],
            "repository": report["repository"],
            "reference": report["reference"],
            "digest": report["digest"],
            "scan": report["scan"],
            "admission": report["admission"],
        }

    tools = (
        ToolSpec(
            "harbor.list_projects",
            "List Harbor projects visible to the injected robot credential (read-only).",
            _LIST_PROJECTS,
            list_projects,
        ),
        ToolSpec(
            "harbor.list_artifacts",
            "List image artifacts with tag and scan status (read-only).",
            _LIST_ARTIFACTS,
            list_artifacts,
        ),
        ToolSpec(
            "harbor.get_scan_report",
            "Read the vulnerability scan summary for one image reference (read-only).",
            _SCAN_REPORT,
            get_scan_report,
        ),
        ToolSpec(
            "harbor.check_admission",
            (
                "Decide whether an image may be admitted: evaluates the Harbor "
                "scan summary against the configured scan policy (fail-closed)."
            ),
            _SCAN_REPORT,
            check_admission,
        ),
    )
    return Connector(
        server_name=server_name,
        tools=tools,
        credentials=credentials,
        audit=audit,
        gateway_token=gateway_token,
        pinned_uids=pinned_uids,
        resources=(upstream,),
    )


__all__ = [
    "ScanAdmissionPolicy",
    "build_harbor_connector",
    "evaluate_scan_admission",
]