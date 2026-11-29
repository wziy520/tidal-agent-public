"""Platform MCP Server tool schemas and adapters (US-022).

The MCP layer is a thin adapter over the same service layer as REST; no
business logic is duplicated here.  Schemas mirror Spec 03 section 3.2.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from pydantic import ValidationError as PydanticValidationError

from services.apiserver.auth.jwt import Principal
from services.apiserver.auth.pat import PatService
from services.apiserver.authz_dep import (
    enforce_submission_policy,
    policy_error_code,
)
from services.apiserver.schemas.credentials import CredentialRegisterRequest
from services.apiserver.schemas.tasks import TaskSubmitRequest
from services.apiserver.services.credential_service import CredentialService
from services.apiserver.services.mcp_config_service import McpConfigService
from services.apiserver.services.quota_service import QuotaService
from services.apiserver.services.status_service import StatusService
from services.apiserver.services.task_service import TaskService
from services.apiserver.settings import APISettings
from tidal.distribution import CredentialPurpose
from tidal.errors import ForbiddenError
from tidal.models import TaskType
from tidal.selfservice import (
    SCOPE_CREDENTIALS_WRITE,
    SCOPE_MCP_CONFIGURE,
    SCOPE_PATS_MANAGE,
    SCOPE_TASKS_READ,
    SCOPE_TASKS_WRITE,
)
from tidal.statemachine import TaskState

TASK_ID_PATTERN = r"^[0-9a-f]{32}$"
TASK_TYPE_ENUM = ["code_dev", "code_eval", "review", "doc", "data"]
STATE_ENUM = [state.value for state in TaskState]


class ToolError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        retry_after_ms: int | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.retry_after_ms = retry_after_ms
        self.extra = extra
        super().__init__(message)


@dataclass(frozen=True)
class McpContext:
    principal: Principal
    task_service: TaskService
    status_service: StatusService
    quota: QuotaService
    settings: APISettings
    request_id: str
    clock: Callable[[], datetime]
    config_service: McpConfigService | None = None
    credential_service: CredentialService | None = None
    pat_service: PatService | None = None
    tenant: Any | None = None
    submission_guard: Any | None = None


class McpSubmitArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_type: TaskType
    title: str = Field(min_length=1, max_length=200)
    params: dict[str, Any]
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128)
    priority: int = Field(default=50, ge=0, le=100)
    deadline: datetime | None = None
    est_cpu: float = Field(default=2.0, ge=0.1, le=16)
    est_mem_gb: float = Field(default=4.0, ge=0.5, le=64)
    est_duration_s: int = Field(default=1800, ge=60, le=86400)


class McpListArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: TaskState | None = None
    task_type: TaskType | None = None
    created_after: datetime | None = None
    page: int = Field(default=1, ge=1)
    limit: int = Field(default=20, ge=1, le=50)


class McpGetArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(pattern=TASK_ID_PATTERN)


class McpCancelArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(pattern=TASK_ID_PATTERN)
    reason: str = Field(default="", max_length=500)


class McpQueueArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    include_eta: bool = True


class McpListConnectorsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: str | None = Field(default=None, max_length=32)
    priority: str | None = Field(default=None, pattern="^P[0-2]$")


class McpConfigureConnectorArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connector_id: str = Field(min_length=1, max_length=64)
    credential_id: str | None = Field(default=None, max_length=128)
    allowed_tools: list[str] = Field(min_length=1, max_length=50)
    defaults: dict[str, Any] = Field(default_factory=dict)


class McpListMyConnectorsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class McpManageCredentialArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str = Field(pattern="^(register|revoke)$")
    credential_id: str | None = Field(default=None, max_length=128)
    host: str | None = Field(default=None, max_length=255)
    scope: dict[str, Any] = Field(default_factory=dict)
    secret: str | None = Field(default=None, max_length=65_536, repr=False)
    ttl_s: int | None = Field(default=None, gt=0)
    confirm: bool = False


class McpCreatePatArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    scopes: list[str] = Field(default_factory=list, max_length=20)
    expires_in_days: int | None = Field(default=None, ge=1)
    confirm: bool = False


class McpListPatsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


TOOL_INPUT_SCHEMAS: dict[str, dict[str, Any]] = {
    "tidal_submit_task": {
        "type": "object",
        "additionalProperties": False,
        "required": ["task_type", "title", "params"],
        "properties": {
            "task_type": {"enum": TASK_TYPE_ENUM},
            "title": {"type": "string", "minLength": 1, "maxLength": 200},
            "params": {"type": "object"},
            "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128},
            "priority": {"type": "integer", "minimum": 0, "maximum": 100, "default": 50},
            "deadline": {"type": "string", "format": "date-time"},
            "est_cpu": {"type": "number", "minimum": 0.1, "maximum": 16},
            "est_mem_gb": {"type": "number", "minimum": 0.5, "maximum": 64},
            "est_duration_s": {"type": "integer", "minimum": 60, "maximum": 86400},
        },
    },
    "tidal_list_tasks": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "state": {"enum": STATE_ENUM},
            "task_type": {"enum": TASK_TYPE_ENUM},
            "created_after": {"type": "string", "format": "date-time"},
            "page": {"type": "integer", "minimum": 1, "default": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
        },
    },
    "tidal_get_task": {
        "type": "object",
        "additionalProperties": False,
        "required": ["task_id"],
        "properties": {"task_id": {"type": "string", "pattern": TASK_ID_PATTERN}},
    },
    "tidal_cancel_task": {
        "type": "object",
        "additionalProperties": False,
        "required": ["task_id"],
        "properties": {
            "task_id": {"type": "string", "pattern": TASK_ID_PATTERN},
            "reason": {"type": "string", "maxLength": 500, "default": ""},
        },
    },
    "tidal_queue_status": {
        "type": "object",
        "additionalProperties": False,
        "properties": {"include_eta": {"type": "boolean", "default": True}},
    },
    "tidal_list_connectors": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "category": {"type": "string", "maxLength": 32},
            "priority": {"enum": ["P0", "P1", "P2"]},
        },
    },
    "tidal_configure_connector": {
        "type": "object",
        "additionalProperties": False,
        "required": ["connector_id", "allowed_tools"],
        "properties": {
            "connector_id": {"type": "string", "minLength": 1, "maxLength": 64},
            "credential_id": {"type": "string", "maxLength": 128},
            "allowed_tools": {
                "type": "array",
                "minItems": 1,
                "maxItems": 50,
                "items": {"type": "string"},
            },
            "defaults": {"type": "object"},
        },
    },
    "tidal_list_my_connectors": {
        "type": "object",
        "additionalProperties": False,
    },
    "tidal_manage_credential": {
        "type": "object",
        "additionalProperties": False,
        "required": ["action"],
        "properties": {
            "action": {"enum": ["register", "revoke"]},
            "credential_id": {"type": "string", "maxLength": 128},
            "host": {"type": "string", "maxLength": 255},
            "scope": {"type": "object"},
            "secret": {"type": "string", "maxLength": 65536},
            "ttl_s": {"type": "integer", "minimum": 1},
            "confirm": {"type": "boolean", "default": False},
        },
    },
    "tidal_create_pat": {
        "type": "object",
        "additionalProperties": False,
        "required": ["name"],
        "properties": {
            "name": {"type": "string", "minLength": 1, "maxLength": 100},
            "scopes": {
                "type": "array",
                "maxItems": 20,
                "items": {"type": "string"},
            },
            "expires_in_days": {"type": "integer", "minimum": 1},
            "confirm": {"type": "boolean", "default": False},
        },
    },
    "tidal_list_pats": {
        "type": "object",
        "additionalProperties": False,
    },
}

_TASK_SUMMARY_SCHEMA = {
    "type": "object",
    "required": ["id", "title", "task_type", "state", "priority", "created_at"],
    "properties": {
        "id": {"type": "string", "pattern": TASK_ID_PATTERN},
        "title": {"type": "string"},
        "task_type": {"enum": TASK_TYPE_ENUM},
        "state": {"enum": STATE_ENUM},
        "priority": {"type": "integer"},
        "deadline": {"type": ["string", "null"]},
        "queue_position": {"type": ["integer", "null"]},
        "created_at": {"type": "string"},
        "queued_at": {"type": ["string", "null"]},
        "started_at": {"type": ["string", "null"]},
        "finished_at": {"type": ["string", "null"]},
    },
}

TOOL_OUTPUT_SCHEMAS: dict[str, dict[str, Any]] = {
    "tidal_submit_task": {
        "type": "object",
        "required": ["task_id", "state", "idempotent_replay", "queue_position"],
        "properties": {
            "task_id": {"type": "string", "pattern": TASK_ID_PATTERN},
            "state": {"enum": STATE_ENUM},
            "idempotent_replay": {"type": "boolean"},
            "queue_position": {"type": "integer", "minimum": 1},
            "estimated_start_at": {"type": ["string", "null"]},
            "window_open": {"type": "boolean"},
            "eta_p50": {"type": ["string", "null"]},
            "eta_p90": {"type": ["string", "null"]},
            "next_poll_after_ms": {"type": ["integer", "null"]},
        },
    },
    "tidal_list_tasks": {
        "type": "object",
        "required": ["items", "total", "page", "limit"],
        "properties": {
            "items": {"type": "array", "items": _TASK_SUMMARY_SCHEMA},
            "total": {"type": "integer"},
            "page": {"type": "integer"},
            "limit": {"type": "integer"},
            "next_poll_after_ms": {"type": ["integer", "null"]},
        },
    },
    "tidal_get_task": {
        "type": "object",
        "required": ["id", "title", "state", "task_type"],
        "properties": {
            "id": {"type": "string", "pattern": TASK_ID_PATTERN},
            "title": {"type": "string"},
            "task_type": {"enum": TASK_TYPE_ENUM},
            "state": {"enum": STATE_ENUM},
            "priority": {"type": "integer"},
            "deadline": {"type": ["string", "null"]},
            "attempts": {"type": "integer"},
            "max_attempts": {"type": "integer"},
            "checkpoint_uri": {"type": ["string", "null"]},
            "checkpoint_step": {"type": "integer"},
            "result_uri": {"type": ["string", "null"]},
            "error": {"type": ["string", "null"]},
            "tokens_used": {"type": "integer"},
            "cpu_seconds": {"type": "number"},
            "created_at": {"type": "string"},
            "queued_at": {"type": ["string", "null"]},
            "started_at": {"type": ["string", "null"]},
            "finished_at": {"type": ["string", "null"]},
            "progress": {"type": "object"},
            "next_poll_after_ms": {"type": ["integer", "null"]},
        },
    },
    "tidal_cancel_task": {
        "type": "object",
        "required": ["task_id", "state", "already_cancelled"],
        "properties": {
            "task_id": {"type": "string"},
            "state": {"enum": STATE_ENUM},
            "cancelled_at": {"type": ["string", "null"]},
            "already_cancelled": {"type": "boolean"},
        },
    },
    "tidal_queue_status": {
        "type": "object",
        "required": ["window", "headroom", "summary", "quota"],
        "properties": {
            "window": {"type": "object"},
            "headroom": {"type": "object"},
            "summary": {"type": "object"},
            "quota": {"type": "object"},
            "eta_p50": {"type": ["string", "null"]},
            "eta_p90": {"type": ["string", "null"]},
            "next_poll_after_ms": {"type": ["integer", "null"]},
        },
    },
    "tidal_list_connectors": {
        "type": "object",
        "required": ["connectors", "total", "registered_servers"],
        "properties": {
            "connectors": {"type": "array", "items": {"type": "object"}},
            "total": {"type": "integer"},
            "registered_servers": {"type": "array", "items": {"type": "string"}},
        },
    },
    "tidal_configure_connector": {
        "type": "object",
        "required": ["id", "owner_uid", "connector_id", "allowed_tools"],
        "properties": {
            "id": {"type": "string"},
            "owner_uid": {"type": "string"},
            "connector_id": {"type": "string"},
            "credential_id": {"type": ["string", "null"]},
            "allowed_tools": {"type": "array", "items": {"type": "string"}},
            "defaults": {"type": "object"},
            "created_at": {"type": "string"},
            "updated_at": {"type": ["string", "null"]},
        },
    },
    "tidal_list_my_connectors": {
        "type": "object",
        "required": ["connectors"],
        "properties": {
            "connectors": {"type": "array", "items": {"type": "object"}},
        },
    },
    "tidal_manage_credential": {
        "type": "object",
        "required": ["id"],
        "properties": {
            "id": {"type": "string"},
            "owner_uid": {"type": "string"},
            "purpose": {"type": "string"},
            "host": {"type": "string"},
            "scope": {"type": "object"},
            "status": {"type": "string"},
            "expires_at": {"type": ["string", "null"]},
            "last_used_at": {"type": ["string", "null"]},
            "created_at": {"type": "string"},
        },
    },
    "tidal_create_pat": {
        "type": "object",
        "required": ["token", "pat"],
        "properties": {
            "token": {"type": "string"},
            "pat": {"type": "object"},
        },
    },
    "tidal_list_pats": {
        "type": "object",
        "required": ["tokens", "total"],
        "properties": {
            "tokens": {"type": "array", "items": {"type": "object"}},
            "total": {"type": "integer"},
        },
    },
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "tidal_submit_task",
        "description": "Submit a tidal agent task (one task per call).",
        "inputSchema": TOOL_INPUT_SCHEMAS["tidal_submit_task"],
        "outputSchema": TOOL_OUTPUT_SCHEMAS["tidal_submit_task"],
        "annotations": {"readOnlyHint": False},
    },
    {
        "name": "tidal_list_tasks",
        "description": "List the caller's tasks with pagination.",
        "inputSchema": TOOL_INPUT_SCHEMAS["tidal_list_tasks"],
        "outputSchema": TOOL_OUTPUT_SCHEMAS["tidal_list_tasks"],
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "tidal_get_task",
        "description": "Get one of the caller's tasks by id.",
        "inputSchema": TOOL_INPUT_SCHEMAS["tidal_get_task"],
        "outputSchema": TOOL_OUTPUT_SCHEMAS["tidal_get_task"],
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "tidal_cancel_task",
        "description": "Cancel one of the caller's tasks.",
        "inputSchema": TOOL_INPUT_SCHEMAS["tidal_cancel_task"],
        "outputSchema": TOOL_OUTPUT_SCHEMAS["tidal_cancel_task"],
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
    },
    {
        "name": "tidal_queue_status",
        "description": "Read the tidal window, headroom and queue snapshot.",
        "inputSchema": TOOL_INPUT_SCHEMAS["tidal_queue_status"],
        "outputSchema": TOOL_OUTPUT_SCHEMAS["tidal_queue_status"],
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "tidal_list_connectors",
        "description": "Browse the 41-connector MCP catalog with metadata.",
        "inputSchema": TOOL_INPUT_SCHEMAS["tidal_list_connectors"],
        "outputSchema": TOOL_OUTPUT_SCHEMAS["tidal_list_connectors"],
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "tidal_configure_connector",
        "description": (
            "Create or update the caller's private MCP connector binding "
            "(credential + tool allowlist)."
        ),
        "inputSchema": TOOL_INPUT_SCHEMAS["tidal_configure_connector"],
        "outputSchema": TOOL_OUTPUT_SCHEMAS["tidal_configure_connector"],
        "annotations": {"readOnlyHint": False},
    },
    {
        "name": "tidal_list_my_connectors",
        "description": "List the caller's private MCP connector bindings.",
        "inputSchema": TOOL_INPUT_SCHEMAS["tidal_list_my_connectors"],
        "outputSchema": TOOL_OUTPUT_SCHEMAS["tidal_list_my_connectors"],
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "tidal_manage_credential",
        "description": (
            "Register or revoke an owner-bound MCP credential. Requires an "
            "explicit second confirmation (confirm=true)."
        ),
        "inputSchema": TOOL_INPUT_SCHEMAS["tidal_manage_credential"],
        "outputSchema": TOOL_OUTPUT_SCHEMAS["tidal_manage_credential"],
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
    },
    {
        "name": "tidal_create_pat",
        "description": (
            "Create a personal access token for API/MCP access. Requires "
            "confirm=true; the plaintext token is returned exactly once."
        ),
        "inputSchema": TOOL_INPUT_SCHEMAS["tidal_create_pat"],
        "outputSchema": TOOL_OUTPUT_SCHEMAS["tidal_create_pat"],
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
    },
    {
        "name": "tidal_list_pats",
        "description": "List the caller's personal access token metadata.",
        "inputSchema": TOOL_INPUT_SCHEMAS["tidal_list_pats"],
        "outputSchema": TOOL_OUTPUT_SCHEMAS["tidal_list_pats"],
        "annotations": {"readOnlyHint": True},
    },
]

LEGACY_READ_TOOLS = frozenset(
    {"tidal_list_tasks", "tidal_get_task", "tidal_queue_status"}
)
LEGACY_WRITE_TOOLS = frozenset({"tidal_submit_task", "tidal_cancel_task"})
NEW_READ_TOOLS = frozenset(
    {"tidal_list_connectors", "tidal_list_my_connectors", "tidal_list_pats"}
)
NEW_WRITE_TOOLS = frozenset(
    {"tidal_configure_connector", "tidal_manage_credential", "tidal_create_pat"}
)
READ_TOOLS = LEGACY_READ_TOOLS | NEW_READ_TOOLS
WRITE_TOOLS = LEGACY_WRITE_TOOLS | NEW_WRITE_TOOLS
SENSITIVE_TOOLS = frozenset({"tidal_manage_credential", "tidal_create_pat"})
TOOL_SCOPES: dict[str, str] = {
    "tidal_submit_task": SCOPE_TASKS_WRITE,
    "tidal_list_tasks": SCOPE_TASKS_READ,
    "tidal_get_task": SCOPE_TASKS_READ,
    "tidal_cancel_task": SCOPE_TASKS_WRITE,
    "tidal_queue_status": SCOPE_TASKS_READ,
    "tidal_list_connectors": SCOPE_MCP_CONFIGURE,
    "tidal_configure_connector": SCOPE_MCP_CONFIGURE,
    "tidal_list_my_connectors": SCOPE_MCP_CONFIGURE,
    "tidal_manage_credential": SCOPE_CREDENTIALS_WRITE,
    "tidal_create_pat": SCOPE_PATS_MANAGE,
    "tidal_list_pats": SCOPE_PATS_MANAGE,
}


async def dispatch_tool(
    name: str, arguments: dict[str, Any], ctx: McpContext
) -> dict[str, Any]:
    if name == "tidal_submit_task":
        return await _submit(McpSubmitArgs.model_validate(arguments), ctx)
    if name == "tidal_list_tasks":
        return await _list(McpListArgs.model_validate(arguments), ctx)
    if name == "tidal_get_task":
        return await _get(McpGetArgs.model_validate(arguments), ctx)
    if name == "tidal_cancel_task":
        return await _cancel(McpCancelArgs.model_validate(arguments), ctx)
    if name == "tidal_queue_status":
        return await _queue(McpQueueArgs.model_validate(arguments), ctx)
    if name == "tidal_list_connectors":
        return await _list_connectors(McpListConnectorsArgs.model_validate(arguments), ctx)
    if name == "tidal_configure_connector":
        return await _configure_connector(
            McpConfigureConnectorArgs.model_validate(arguments), ctx
        )
    if name == "tidal_list_my_connectors":
        return await _list_my_connectors(
            McpListMyConnectorsArgs.model_validate(arguments), ctx
        )
    if name == "tidal_manage_credential":
        return await _manage_credential(
            McpManageCredentialArgs.model_validate(arguments), ctx
        )
    if name == "tidal_create_pat":
        return await _create_pat(McpCreatePatArgs.model_validate(arguments), ctx)
    if name == "tidal_list_pats":
        return await _list_pats(McpListPatsArgs.model_validate(arguments), ctx)
    raise ToolError("INVALID_ARGUMENT", f"unknown tool: {name}")


async def _submit(args: McpSubmitArgs, ctx: McpContext) -> dict[str, Any]:
    request = TaskSubmitRequest(
        task_type=args.task_type,
        title=args.title,
        params=args.params,
        priority=args.priority,
        deadline=args.deadline,
        est_cpu=args.est_cpu,
        est_mem_gb=args.est_mem_gb,
        est_duration_s=args.est_duration_s,
    )
    # PEP-1 must run on every submission path; MCP previously skipped the
    # REST-only guard, allowing policy-denied users to queue work from an IDE.
    denial = await enforce_submission_policy(
        ctx.submission_guard,
        principal=ctx.principal,
        payload=request,
        tenant=ctx.tenant,
        now=ctx.clock(),
        request_id=ctx.request_id,
    )
    if denial is not None:
        raise ToolError(
            policy_error_code(denial).upper(),
            denial.reason,
            extra={
                "policy_id": denial.policy_id,
                "policy_version": denial.policy_version,
                "hard_deny": denial.hard_deny,
            },
        )
    await ctx.quota.check_task_resources(
        ctx.principal.tenant_id,
        est_cpu=args.est_cpu,
        est_mem_gb=args.est_mem_gb,
        actor=ctx.principal.uid,
        request_id=ctx.request_id,
    )
    result = await ctx.task_service.submit(
        principal=ctx.principal,
        request=request,
        tenant_id=ctx.principal.tenant_id,
        idempotency_key=args.idempotency_key,
        request_id=ctx.request_id,
    )
    snapshot = await ctx.status_service.snapshot(ctx.principal.tenant_id)
    return {
        "task_id": result.task.id,
        "state": result.task.state.value,
        "idempotent_replay": result.replayed,
        "queue_position": max(1, result.queue_position),
        "estimated_start_at": None,
        "window_open": bool(snapshot.get("window", {}).get("open")),
        "eta_p50": None,
        "eta_p90": None,
        "next_poll_after_ms": ctx.settings.mcp_next_poll_slow_ms,
    }


async def _list(args: McpListArgs, ctx: McpContext) -> dict[str, Any]:
    owner = _owner_view(ctx.principal)
    rows, total = await ctx.task_service.list_tasks(
        principal=owner,
        tenant_id=ctx.principal.tenant_id,
        state=args.state,
        task_type=args.task_type,
        created_after=args.created_after,
        page=args.page,
        limit=args.limit,
    )
    items = [
        {
            "id": row.id,
            "title": row.title,
            "task_type": row.task_type.value,
            "state": row.state.value,
            "priority": row.priority,
            "deadline": row.deadline,
            "queue_position": row.queue_position,
            "created_at": row.created_at,
            "queued_at": row.queued_at,
            "started_at": row.started_at,
            "finished_at": row.finished_at,
        }
        for row in rows
    ]
    has_more = total > args.page * args.limit
    return {
        "items": items,
        "total": total,
        "page": args.page,
        "limit": args.limit,
        "next_poll_after_ms": ctx.settings.mcp_next_poll_slow_ms if has_more else None,
    }


async def _get(args: McpGetArgs, ctx: McpContext) -> dict[str, Any]:
    owner = _owner_view(ctx.principal)
    row = await ctx.task_service.get_task(
        principal=owner, tenant_id=ctx.principal.tenant_id, task_id=args.task_id
    )
    next_poll = _next_poll(row.state, ctx.settings)
    return {
        "id": row.id,
        "title": row.title,
        "task_type": row.task_type.value,
        "state": row.state.value,
        "priority": row.priority,
        "deadline": row.deadline,
        "attempts": row.attempts,
        "max_attempts": row.max_attempts,
        "checkpoint_uri": row.checkpoint_uri,
        "checkpoint_step": row.checkpoint_step,
        "result_uri": row.result_uri,
        "error": row.error,
        "tokens_used": row.tokens_used,
        "cpu_seconds": row.cpu_seconds,
        "created_at": row.created_at,
        "queued_at": row.queued_at,
        "started_at": row.started_at,
        "finished_at": row.finished_at,
        "progress": {"step": row.checkpoint_step},
        "next_poll_after_ms": next_poll,
    }


async def _cancel(args: McpCancelArgs, ctx: McpContext) -> dict[str, Any]:
    owner = _owner_view(ctx.principal)
    result = await ctx.task_service.cancel(
        principal=owner,
        tenant_id=ctx.principal.tenant_id,
        task_id=args.task_id,
        reason=args.reason,
        request_id=ctx.request_id,
        idempotent=True,
    )
    cancelled_at = result.task.finished_at or ctx.clock()
    return {
        "task_id": result.task.id,
        "state": result.task.state.value,
        "cancelled_at": cancelled_at,
        "already_cancelled": result.already_cancelled,
    }


def _require_confirmation(args: Any, action: str) -> None:
    if bool(getattr(args, "confirm", False)):
        return
    raise ToolError(
        "CONFIRMATION_REQUIRED",
        f"{action} requires explicit user confirmation",
        extra={
            "elicitation": {
                "method": "elicitation/create",
                "action": action,
                "message": f"Confirm {action}?",
                "requestedSchema": {
                    "type": "object",
                    "properties": {"confirm": {"type": "boolean"}},
                    "required": ["confirm"],
                },
            }
        },
    )


def _service(ctx: McpContext, name: str, value: Any) -> Any:
    if value is None:
        raise ToolError("SERVICE_UNAVAILABLE", f"{name} is not configured")
    return value


def _config_view(config) -> dict[str, Any]:  # noqa: ANN001 - frozen model
    return {
        "id": config.id,
        "owner_uid": config.owner_uid,
        "connector_id": config.connector_id,
        "credential_id": config.credential_id,
        "allowed_tools": list(config.allowed_tools),
        "defaults": dict(config.defaults),
        "created_at": config.created_at,
        "updated_at": config.updated_at,
    }


def _pat_view(record) -> dict[str, Any]:  # noqa: ANN001 - frozen model
    return {
        "id": record.id,
        "owner_uid": record.owner_uid,
        "name": record.name,
        "scopes": list(record.scopes),
        "expires_at": record.expires_at,
        "last_used_at": record.last_used_at,
        "revoked": record.revoked,
        "revoked_at": record.revoked_at,
        "created_at": record.created_at,
    }


def _credential_view(credential) -> dict[str, Any]:  # noqa: ANN001 - frozen model
    return {
        "id": credential.id,
        "owner_uid": credential.owner_uid,
        "purpose": credential.purpose.value,
        "host": credential.host,
        "scope": dict(credential.scope),
        "status": credential.status,
        "expires_at": credential.expires_at,
        "created_at": credential.created_at,
        "last_used_at": credential.last_used_at,
    }


async def _list_connectors(
    args: McpListConnectorsArgs, ctx: McpContext
) -> dict[str, Any]:
    service = _service(ctx, "MCP self-service", ctx.config_service)
    return await service.catalog(category=args.category, priority=args.priority)


async def _configure_connector(
    args: McpConfigureConnectorArgs, ctx: McpContext
) -> dict[str, Any]:
    service = _service(ctx, "MCP self-service", ctx.config_service)
    configs = await service.list(principal=ctx.principal)
    existing = next(
        (config for config in configs if config.connector_id == args.connector_id),
        None,
    )
    if existing is not None:
        config = await service.update(
            principal=ctx.principal,
            config_id=existing.id,
            credential_id=args.credential_id,
            allowed_tools=args.allowed_tools,
            defaults=args.defaults,
            request_id=ctx.request_id,
        )
    else:
        config = await service.create(
            principal=ctx.principal,
            connector_id=args.connector_id,
            credential_id=args.credential_id,
            allowed_tools=args.allowed_tools,
            defaults=args.defaults,
            request_id=ctx.request_id,
        )
    return _config_view(config)


async def _list_my_connectors(
    args: McpListMyConnectorsArgs, ctx: McpContext
) -> dict[str, Any]:
    del args
    service = _service(ctx, "MCP self-service", ctx.config_service)
    configs = await service.list(principal=ctx.principal)
    return {"connectors": [_config_view(config) for config in configs]}


async def _manage_credential(
    args: McpManageCredentialArgs, ctx: McpContext
) -> dict[str, Any]:
    _require_confirmation(args, f"credential {args.action}")
    service = _service(ctx, "credential vault", ctx.credential_service)
    if args.action == "register":
        if not args.host or not args.secret:
            raise ToolError(
                "INVALID_ARGUMENT", "register requires host and secret"
            )
        try:
            payload = CredentialRegisterRequest(
                purpose=CredentialPurpose.MCP,
                host=args.host,
                scope=args.scope,
                secret=args.secret,
                ttl_s=args.ttl_s,
            )
        except PydanticValidationError as exc:
            raise ToolError("INVALID_ARGUMENT", "invalid credential fields") from exc
        credential = await service.register(principal=ctx.principal, payload=payload)
        return _credential_view(credential)
    if not args.credential_id:
        raise ToolError("INVALID_ARGUMENT", "revoke requires credential_id")
    credentials = await service.list(principal=ctx.principal)
    match = next(
        (item for item in credentials if item.id == args.credential_id), None
    )
    if match is None:
        raise ForbiddenError(
            "credential does not belong to the user", code="credential_forbidden"
        )
    await service.revoke(principal=ctx.principal, cred_id=args.credential_id)
    return {"id": args.credential_id, "status": "revoked"}


async def _create_pat(args: McpCreatePatArgs, ctx: McpContext) -> dict[str, Any]:
    _require_confirmation(args, "personal access token creation")
    service = _service(ctx, "PAT service", ctx.pat_service)
    record, plaintext = await service.create(
        principal=ctx.principal,
        name=args.name,
        scopes=args.scopes or None,
        expires_in_days=args.expires_in_days,
        request_id=ctx.request_id,
    )
    return {"token": plaintext, "pat": _pat_view(record)}


async def _list_pats(args: McpListPatsArgs, ctx: McpContext) -> dict[str, Any]:
    del args
    service = _service(ctx, "PAT service", ctx.pat_service)
    records = await service.list(principal=ctx.principal)
    tokens = [_pat_view(record) for record in records]
    return {"tokens": tokens, "total": len(tokens)}


async def _queue(args: McpQueueArgs, ctx: McpContext) -> dict[str, Any]:
    snapshot = await ctx.status_service.snapshot(ctx.principal.tenant_id)
    snapshot.pop("warning", None)
    return {
        "window": snapshot["window"],
        "headroom": snapshot["headroom"],
        "summary": snapshot["summary"],
        "quota": snapshot["quota"],
        "eta_p50": None,
        "eta_p90": None,
        "next_poll_after_ms": ctx.settings.mcp_next_poll_slow_ms,
    }


def _owner_view(principal: Principal) -> Principal:
    return Principal(
        uid=principal.uid,
        tenant_id=principal.tenant_id,
        role="employee",
        scopes=principal.scopes,
    )


def _next_poll(state: TaskState, settings: APISettings) -> int | None:
    if state is TaskState.RUNNING:
        return settings.mcp_next_poll_fast_ms
    if state is TaskState.QUEUED:
        return settings.mcp_next_poll_slow_ms
    return None
