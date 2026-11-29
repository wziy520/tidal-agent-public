"""Git connectors A01 (unified GitLab) and A02 (department Git).

Both expose the same read/MR tool semantics against a GitLab-compatible API.
Credentials are bound per ``(server, tenant)`` and injected server-side; the
adapter never accepts a sandbox ``Authorization`` header.  Code writes stay off
this path (the Distributor owns clone/push/MR); the single write tool here is a
tightly scoped merge-request creation guarded by an approval token and an
explicit target-branch allowlist.
"""

from __future__ import annotations

from typing import Any

from services.mcpgateway.connectors._util import (
    bounded_int,
    digest_text,
    optional_str,
    pick,
    project_path,
    quote_path,
    required_str,
    safe_relative_path,
    text_payload,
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

_LIST_REPOS = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "maxLength": 200},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
        "cursor": {"type": "string", "maxLength": 64},
    },
    "additionalProperties": False,
}
_GET_FILE = {
    "type": "object",
    "properties": {
        "repo": {"type": "string", "minLength": 1, "maxLength": 512},
        "path": {"type": "string", "minLength": 1, "maxLength": 512},
        "ref": {"type": "string", "maxLength": 256},
    },
    "required": ["repo", "path"],
    "additionalProperties": False,
}
_SEARCH_CODE = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "minLength": 1, "maxLength": 200},
        "repo": {"type": "string", "maxLength": 512},
        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
    },
    "required": ["query"],
    "additionalProperties": False,
}
_GET_PIPELINE = {
    "type": "object",
    "properties": {
        "repo": {"type": "string", "minLength": 1, "maxLength": 512},
        "pipeline_id": {"type": "integer", "minimum": 1},
    },
    "required": ["repo", "pipeline_id"],
    "additionalProperties": False,
}
_CREATE_MR = {
    "type": "object",
    "properties": {
        "repo": {"type": "string", "minLength": 1, "maxLength": 512},
        "source_branch": {"type": "string", "minLength": 1, "maxLength": 256},
        "target_branch": {"type": "string", "minLength": 1, "maxLength": 256},
        "title": {"type": "string", "minLength": 1, "maxLength": 200},
        "description": {"type": "string", "maxLength": 4000},
        "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128},
    },
    "required": [
        "repo",
        "source_branch",
        "target_branch",
        "title",
        "idempotency_key",
    ],
    "additionalProperties": False,
}
_CLONE = {
    "type": "object",
    "properties": {
        "repo": {"type": "string", "minLength": 1, "maxLength": 512},
        "ref": {"type": "string", "maxLength": 256},
        "max_bytes": {"type": "integer", "minimum": 1024, "maximum": 1048576},
    },
    "required": ["repo"],
    "additionalProperties": False,
}

DEFAULT_MAX_FILE_BYTES = 262_144
DEFAULT_MAX_ARCHIVE_BYTES = 1_048_576


def build_git_connector(
    *,
    server_name: str = "gitlab",
    base_url: str,
    credentials: CredentialProvider,
    transport: Any | None = None,
    audit: AuditSink | None = None,
    gateway_token: str = "",
    allowed_target_branches: tuple[str, ...] = ("main", "develop"),
    pinned_uids: dict[str, str] | None = None,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_archive_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES,
) -> Connector:
    upstream = UpstreamHttp(base_url, transport=transport)

    def headers(ctx: ConnectorContext, *, json: bool = False) -> dict[str, str]:
        return {
            **ctx.upstream_headers(),
            **({"content-type": "application/json"} if json else {}),
        }

    async def list_repos(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
        limit = bounded_int(args, "limit", default=50, minimum=1, maximum=200)
        cursor = args.get("cursor")
        page = int(cursor) if isinstance(cursor, str) and cursor.isdigit() else 1
        page = min(max(1, page), 10_000)
        params: dict[str, Any] = {"per_page": limit, "page": page, "simple": "true"}
        query = optional_str(args, "query")
        if query:
            params["search"] = query
        response = await upstream.request(
            "GET", "/api/v4/projects", headers=headers(ctx), params=params
        )
        data = response.json()
        if not isinstance(data, list):
            raise ConnectorError("UPSTREAM_INVALID_JSON", "project list is not an array")
        items = [
            pick(
                item,
                (
                    "id",
                    "path_with_namespace",
                    "name",
                    "default_branch",
                    "visibility",
                ),
            )
            for item in data
            if isinstance(item, dict)
        ]
        return {
            "items": items,
            "next_cursor": str(page + 1) if len(items) == limit else None,
        }

    async def get_file(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
        repo = project_path(required_str(args, "repo"))
        path = safe_relative_path(required_str(args, "path"))
        ref = optional_str(args, "ref", default="main")
        response = await upstream.request(
            "GET",
            f"/api/v4/projects/{quote_path(repo)}/repository/files/{quote_path(path)}/raw",
            headers=headers(ctx),
            params={"ref": ref},
            max_bytes=max_file_bytes + 1,
        )
        payload = text_payload(
            response.content, limit=max_file_bytes, total_size=response.total_bytes
        )
        return {"repo": repo, "path": path, "ref": ref, **payload}

    async def search_code(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
        query = required_str(args, "query")
        limit = bounded_int(args, "limit", default=20, minimum=1, maximum=100)
        repo = optional_str(args, "repo")
        if repo:
            path = f"/api/v4/projects/{quote_path(project_path(repo))}/search"
        else:
            path = "/api/v4/search"
        response = await upstream.request(
            "GET",
            path,
            headers=headers(ctx),
            params={"scope": "blobs", "search": query, "per_page": limit},
        )
        data = response.json()
        if not isinstance(data, list):
            raise ConnectorError("UPSTREAM_INVALID_JSON", "search result is not an array")
        items = []
        for item in data:
            if not isinstance(item, dict):
                continue
            items.append(
                {
                    "repo": item.get("project_id") or repo,
                    "path": item.get("path") or item.get("filename"),
                    "startline": item.get("startline"),
                    "snippet": str(item.get("data") or "")[:2000],
                }
            )
        return {"items": items, "query": query, "truncated": len(items) >= limit}

    async def get_pipeline(ctx: ConnectorContext, args: dict[str, Any]) -> dict[str, Any]:
        repo = project_path(required_str(args, "repo"))
        pipeline_id = args.get("pipeline_id")
        response = await upstream.request(
            "GET",
            f"/api/v4/projects/{quote_path(repo)}/pipelines/{int(pipeline_id)}",
            headers=headers(ctx),
        )
        data = response.json()
        if not isinstance(data, dict):
            raise ConnectorError("UPSTREAM_INVALID_JSON", "pipeline is not an object")
        return pick(
            data,
            ("id", "iid", "status", "ref", "sha", "web_url", "created_at", "updated_at"),
        )

    async def create_merge_request(
        ctx: ConnectorContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        repo = project_path(required_str(args, "repo"))
        source = required_str(args, "source_branch", max_length=256)
        target = required_str(args, "target_branch", max_length=256)
        if target not in allowed_target_branches:
            raise ConnectorError(
                "TARGET_BRANCH_DENIED",
                f"target branch {target!r} is not allowed for this connector",
            )
        if source == target:
            raise ConnectorError("INVALID_ARGUMENT", "source and target branch must differ")
        body = {
            "source_branch": source,
            "target_branch": target,
            "title": required_str(args, "title", max_length=200),
            "description": optional_str(args, "description", max_length=4000),
            "remove_source_branch": False,
        }
        response = await upstream.request(
            "POST",
            f"/api/v4/projects/{quote_path(repo)}/merge_requests",
            headers=headers(ctx, json=True),
            json_body=body,
        )
        data = response.json()
        if not isinstance(data, dict):
            raise ConnectorError("UPSTREAM_INVALID_JSON", "MR response is not an object")
        return pick(
            data,
            ("id", "iid", "state", "title", "source_branch", "target_branch", "web_url"),
        )

    async def clone_repository(
        ctx: ConnectorContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        repo = project_path(required_str(args, "repo"))
        ref = optional_str(args, "ref", default="main")
        limit = bounded_int(
            args, "max_bytes", default=max_archive_bytes, minimum=1024, maximum=max_archive_bytes
        )
        response = await upstream.request(
            "GET",
            f"/api/v4/projects/{quote_path(repo)}/repository/archive",
            headers=headers(ctx),
            params={"sha": ref},
            max_bytes=limit + 1,
        )
        import base64

        truncated = len(response.content) > limit
        content = response.content[:limit]
        return {
            "repo": repo,
            "ref": ref,
            "format": "tar.gz",
            "content_base64": base64.b64encode(content).decode("ascii"),
            "size": len(response.content),
            "sha256": digest_text(response.content),
            "truncated": truncated,
        }

    tools = (
        ToolSpec(
            "git.list_repos",
            "List GitLab/Git repositories visible to the injected credential (read-only).",
            _LIST_REPOS,
            list_repos,
        ),
        ToolSpec(
            "git.get_file",
            "Read one repository file at a ref; result is bounded and truncated.",
            _GET_FILE,
            get_file,
        ),
        ToolSpec(
            "git.search_code",
            "Search code blobs; returns bounded snippets, never whole files.",
            _SEARCH_CODE,
            search_code,
        ),
        ToolSpec(
            "git.get_pipeline",
            "Read pipeline status metadata (read-only).",
            _GET_PIPELINE,
            get_pipeline,
        ),
        ToolSpec(
            "git.create_merge_request",
            "Create a merge request from an allowed source branch to an allowed "
            "target branch (L2; requires an approval token).",
            _CREATE_MR,
            create_merge_request,
            level="L2",
            annotations={"readOnlyHint": False, "destructiveHint": False},
        ),
        ToolSpec(
            "git.clone_repository",
            "Fetch a bounded repository archive (clone semantics) for the given ref.",
            _CLONE,
            clone_repository,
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


__all__ = ["build_git_connector"]