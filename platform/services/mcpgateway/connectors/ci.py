"""CI connectors A04 (Jenkins) and A05 (GitLab CI / Argo-style pipelines).

Default tools are read-only.  Build triggering is L3 and requires an approval
token plus an idempotency key; logs are tail-truncated (default 500 lines) so a
GB-sized console log never enters the model context.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote, urlencode

from services.mcpgateway.connectors._util import (
    bounded_int,
    optional_str,
    pick,
    project_path,
    quote_path,
    required_str,
    tail_lines,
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

_JOB_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}$")
DEFAULT_LOG_LINES = 500
MAX_LOG_LINES = 2000

_JENKINS_LIST = {
    "type": "object",
    "properties": {
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
        "query": {"type": "string", "maxLength": 200},
    },
    "additionalProperties": False,
}
_JENKINS_BUILD = {
    "type": "object",
    "properties": {
        "job": {"type": "string", "minLength": 1, "maxLength": 128},
        "build": {"type": "integer", "minimum": 1},
    },
    "required": ["job"],
    "additionalProperties": False,
}
_JENKINS_LOG = {
    "type": "object",
    "properties": {
        "job": {"type": "string", "minLength": 1, "maxLength": 128},
        "build": {"type": "integer", "minimum": 1},
        "lines": {"type": "integer", "minimum": 1, "maximum": MAX_LOG_LINES},
    },
    "required": ["job"],
    "additionalProperties": False,
}
_JENKINS_TRIGGER = {
    "type": "object",
    "properties": {
        "job": {"type": "string", "minLength": 1, "maxLength": 128},
        "parameters": {"type": "object", "maxProperties": 50},
        "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128},
    },
    "required": ["job", "idempotency_key"],
    "additionalProperties": False,
}

_GITLAB_LIST = {
    "type": "object",
    "properties": {
        "repo": {"type": "string", "minLength": 1, "maxLength": 512},
        "ref": {"type": "string", "maxLength": 256},
        "status": {
            "type": "string",
            "enum": ["created", "waiting_for_resource", "preparing", "pending", "running", "success", "failed", "canceled", "skipped", "manual"],
        },
        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
    },
    "required": ["repo"],
    "additionalProperties": False,
}
_GITLAB_PIPELINE = {
    "type": "object",
    "properties": {
        "repo": {"type": "string", "minLength": 1, "maxLength": 512},
        "pipeline_id": {"type": "integer", "minimum": 1},
    },
    "required": ["repo", "pipeline_id"],
    "additionalProperties": False,
}
_GITLAB_LOG = {
    "type": "object",
    "properties": {
        "repo": {"type": "string", "minLength": 1, "maxLength": 512},
        "job_id": {"type": "integer", "minimum": 1},
        "lines": {"type": "integer", "minimum": 1, "maximum": MAX_LOG_LINES},
    },
    "required": ["repo", "job_id"],
    "additionalProperties": False,
}
_GITLAB_TRIGGER = {
    "type": "object",
    "properties": {
        "repo": {"type": "string", "minLength": 1, "maxLength": 512},
        "ref": {"type": "string", "minLength": 1, "maxLength": 256},
        "variables": {"type": "object", "maxProperties": 50},
        "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128},
    },
    "required": ["repo", "ref", "idempotency_key"],
    "additionalProperties": False,
}


def _job_name(value: str) -> str:
    if not _JOB_NAME.fullmatch(value):
        raise ConnectorError("INVALID_ARGUMENT", "job name is not allowed")
    return value


def build_jenkins_connector(
    *,
    server_name: str = "jenkins",
    base_url: str,
    credentials: CredentialProvider,
    transport: Any | None = None,
    audit: AuditSink | None = None,
    gateway_token: str = "",
    pinned_uids: dict[str, str] | None = None,
) -> Connector:
    upstream = UpstreamHttp(base_url, transport=transport)

    def headers(ctx: ConnectorContext, *, json: bool = False) -> dict[str, str]:
        return {
            **ctx.upstream_headers(),
            **({"content-type": "application/json"} if json else {}),
        }

    async def list_jobs(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
        limit = bounded_int(args, "limit", default=50, minimum=1, maximum=200)
        response = await upstream.request(
            "GET",
            "/api/json",
            headers=headers(ctx),
            params={"tree": "jobs[name,color,url]"},
        )
        data = response.json()
        jobs = data.get("jobs") if isinstance(data, dict) else None
        if not isinstance(jobs, list):
            raise ConnectorError("UPSTREAM_INVALID_JSON", "job list is missing")
        query = optional_str(args, "query").lower()
        items = [
            pick(job, ("name", "color", "url"))
            for job in jobs
            if isinstance(job, dict)
            and (not query or query in str(job.get("name", "")).lower())
        ][:limit]
        return {"items": items, "truncated": len(items) >= limit}

    def build_path(job: str, build: Any) -> str:
        name = _job_name(job)
        if build is None:
            return f"/job/{quote(name, safe='')}/lastBuild/api/json"
        return f"/job/{quote(name, safe='')}/{int(build)}/api/json"

    async def get_build(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
        response = await upstream.request(
            "GET", build_path(args["job"], args.get("build")), headers=headers(ctx)
        )
        data = response.json()
        if not isinstance(data, dict):
            raise ConnectorError("UPSTREAM_INVALID_JSON", "build is not an object")
        return pick(
            data,
            ("number", "result", "building", "duration", "timestamp", "url", "displayName"),
        )

    async def get_log_tail(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
        lines = bounded_int(
            args, "lines", default=DEFAULT_LOG_LINES, minimum=1, maximum=MAX_LOG_LINES
        )
        name = _job_name(args["job"])
        suffix = (
            "consoleText"
            if args.get("build") is None
            else f"{int(args['build'])}/consoleText"
        )
        response = await upstream.request(
            "GET", f"/job/{quote(name, safe='')}/{suffix}", headers=headers(ctx)
        )
        return {"job": name, **tail_lines(response.content, lines=lines)}

    async def trigger_build(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
        name = _job_name(args["job"])
        params = args.get("parameters") or {}
        if not isinstance(params, dict):
            raise ConnectorError("INVALID_ARGUMENT", "parameters must be an object")
        crumb_headers: dict[str, str] = {}
        try:
            crumb = await upstream.request(
                "GET", "/crumbIssuer/api/json", headers=headers(ctx)
            )
            body = crumb.json()
            field = body.get("crumbRequestField") if isinstance(body, dict) else None
            value = body.get("crumb") if isinstance(body, dict) else None
            if isinstance(field, str) and isinstance(value, str):
                crumb_headers[field] = value
        except Exception:  # noqa: BLE001 - crumbs are optional on some deployments
            crumb_headers = {}
        query = f"/job/{quote(name, safe='')}/build"
        body = None
        request_headers = {**headers(ctx), **crumb_headers}
        if params:
            query += "WithParameters"
            body = urlencode({str(key): str(value) for key, value in params.items()})
            request_headers["content-type"] = "application/x-www-form-urlencoded"
        response = await upstream.request(
            "POST",
            query,
            headers=request_headers,
            content=body,
        )
        return {
            "job": name,
            "queued": response.status in {200, 201, 202},
            "status": response.status,
            "location": response.content.decode("utf-8", errors="replace")[:512] or None,
        }

    tools = (
        ToolSpec(
            "ci.list_jobs",
            "List Jenkins jobs visible to the injected service credential (read-only).",
            _JENKINS_LIST,
            list_jobs,
        ),
        ToolSpec(
            "ci.get_build",
            "Read one Jenkins build's status metadata (read-only).",
            _JENKINS_BUILD,
            get_build,
        ),
        ToolSpec(
            "ci.get_log_tail",
            "Return the tail of a Jenkins console log (default 500 lines, never full log).",
            _JENKINS_LOG,
            get_log_tail,
        ),
        ToolSpec(
            "ci.get_status",
            "Read the last build status of a Jenkins job (read-only).",
            _JENKINS_BUILD,
            get_build,
        ),
        ToolSpec(
            "ci.trigger_build",
            "Trigger a Jenkins build (L3; approval token and idempotency key required).",
            _JENKINS_TRIGGER,
            trigger_build,
            level="L3",
            annotations={"readOnlyHint": False, "destructiveHint": False},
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


def build_gitlab_ci_connector(
    *,
    server_name: str = "argo",
    base_url: str,
    credentials: CredentialProvider,
    transport: Any | None = None,
    audit: AuditSink | None = None,
    gateway_token: str = "",
    pinned_uids: dict[str, str] | None = None,
) -> Connector:
    upstream = UpstreamHttp(base_url, transport=transport)

    def headers(ctx: ConnectorContext, *, json: bool = False) -> dict[str, str]:
        return {
            **ctx.upstream_headers(),
            **({"content-type": "application/json"} if json else {}),
        }

    async def list_pipelines(
        ctx: ConnectorContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        repo = project_path(required_str(args, "repo"))
        limit = bounded_int(args, "limit", default=20, minimum=1, maximum=100)
        params: dict[str, Any] = {"per_page": limit, "order_by": "id", "sort": "desc"}
        for key in ("ref", "status"):
            value = optional_str(args, key)
            if value:
                params[key] = value
        response = await upstream.request(
            "GET",
            f"/api/v4/projects/{quote_path(repo)}/pipelines",
            headers=headers(ctx),
            params=params,
        )
        data = response.json()
        if not isinstance(data, list):
            raise ConnectorError("UPSTREAM_INVALID_JSON", "pipeline list is not an array")
        return {"items": [
            pick(item, ("id", "iid", "status", "ref", "sha", "web_url", "created_at", "updated_at"))
            for item in data
            if isinstance(item, dict)
        ], "truncated": len(data) >= limit}

    async def get_pipeline(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
        repo = project_path(required_str(args, "repo"))
        response = await upstream.request(
            "GET",
            f"/api/v4/projects/{quote_path(repo)}/pipelines/{int(args['pipeline_id'])}",
            headers=headers(ctx),
        )
        data = response.json()
        if not isinstance(data, dict):
            raise ConnectorError("UPSTREAM_INVALID_JSON", "pipeline is not an object")
        return pick(data, ("id", "iid", "status", "ref", "sha", "web_url", "created_at", "updated_at"))

    async def get_status(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
        return await get_pipeline(ctx, args)

    async def get_job_log(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
        repo = project_path(required_str(args, "repo"))
        lines = bounded_int(
            args, "lines", default=DEFAULT_LOG_LINES, minimum=1, maximum=MAX_LOG_LINES
        )
        response = await upstream.request(
            "GET",
            f"/api/v4/projects/{quote_path(repo)}/jobs/{int(args['job_id'])}/trace",
            headers=headers(ctx),
        )
        return {"repo": repo, "job_id": int(args["job_id"]), **tail_lines(response.content, lines=lines)}

    async def trigger_pipeline(
        ctx: ConnectorContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        repo = project_path(required_str(args, "repo"))
        ref = required_str(args, "ref", max_length=256)
        variables = args.get("variables") or {}
        if not isinstance(variables, dict):
            raise ConnectorError("INVALID_ARGUMENT", "variables must be an object")
        response = await upstream.request(
            "POST",
            f"/api/v4/projects/{quote_path(repo)}/pipeline",
            headers=headers(ctx, json=True),
            json_body={
                "ref": ref,
                "variables": [
                    {"key": str(key), "value": str(value)}
                    for key, value in variables.items()
                ],
            },
        )
        data = response.json()
        if not isinstance(data, dict):
            raise ConnectorError("UPSTREAM_INVALID_JSON", "pipeline response is not an object")
        return pick(data, ("id", "iid", "status", "ref", "sha", "web_url"))

    tools = (
        ToolSpec(
            "ci.list_pipelines",
            "List GitLab pipelines for a repository (read-only).",
            _GITLAB_LIST,
            list_pipelines,
        ),
        ToolSpec(
            "ci.get_pipeline",
            "Read one GitLab pipeline's status metadata (read-only).",
            _GITLAB_PIPELINE,
            get_pipeline,
        ),
        ToolSpec(
            "ci.get_status",
            "Read one GitLab pipeline's status metadata (read-only).",
            _GITLAB_PIPELINE,
            get_status,
        ),
        ToolSpec(
            "ci.get_job_log",
            "Return the tail of a GitLab job trace (default 500 lines).",
            _GITLAB_LOG,
            get_job_log,
        ),
        ToolSpec(
            "ci.trigger_pipeline",
            "Trigger a GitLab pipeline (L3; approval token and idempotency key required).",
            _GITLAB_TRIGGER,
            trigger_pipeline,
            level="L3",
            annotations={"readOnlyHint": False, "destructiveHint": False},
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


__all__ = ["build_gitlab_ci_connector", "build_jenkins_connector"]