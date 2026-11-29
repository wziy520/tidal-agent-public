"""Shared step library: 12 handlers reused by all workflows (spec 13 §4)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from tidal_runtime.step_handlers.approval_client import HttpApprovalStore
from tidal_runtime.step_handlers.approval_gate import (
    ApprovalGateHandler,
    ApprovalRecord,
    ApprovalStore,
    InMemoryApprovalStore,
)
from tidal_runtime.step_handlers.approval_store import (
    ApprovalService,
    FileApprovalStore,
)
from tidal_runtime.step_handlers.artifact_collect import ArtifactCollectHandler
from tidal_runtime.step_handlers.code_run import CodeRunHandler
from tidal_runtime.step_handlers.data_query import DataQueryAdapter, DataQueryHandler
from tidal_runtime.step_handlers.doc_transform import DocTransformHandler
from tidal_runtime.step_handlers.fetch_context import FetchContextHandler
from tidal_runtime.step_handlers.file_sync import FileSyncAdapter, FileSyncHandler
from tidal_runtime.step_handlers.git_clone import (
    GitCloneAdapter,
    GitCloneHandler,
    SubprocessGitCloneAdapter,
)
from tidal_runtime.step_handlers.git_push import GitPushAdapter, GitPushHandler
from tidal_runtime.step_handlers.http_adapters import (
    HttpDataQueryAdapter,
    HttpFileSyncAdapter,
    adapters_from_env,
)
from tidal_runtime.step_handlers.llm_infer import LlmInferHandler
from tidal_runtime.step_handlers.mcp_call import MCPCallHandler
from tidal_runtime.step_handlers.notify import NotifyAdapter, NotifyHandler

SHARED_HANDLER_NAMES = frozenset(
    {
        "fetch_context",
        "git_clone",
        "git_push",
        "mcp_call",
        "llm_infer",
        "code_run",
        "doc_transform",
        "data_query",
        "file_sync",
        "notify",
        "approval_gate",
        "artifact_collect",
    }
)

__all__ = [
    "ApprovalGateHandler",
    "ApprovalRecord",
    "ApprovalService",
    "ApprovalStore",
    "ArtifactCollectHandler",
    "FileApprovalStore",
    "CodeRunHandler",
    "DataQueryAdapter",
    "DataQueryHandler",
    "DocTransformHandler",
    "FetchContextHandler",
    "FileSyncAdapter",
    "FileSyncHandler",
    "GitCloneAdapter",
    "GitCloneHandler",
    "GitPushAdapter",
    "GitPushHandler",
    "HttpApprovalStore",
    "HttpDataQueryAdapter",
    "HttpFileSyncAdapter",
    "InMemoryApprovalStore",
    "LlmInferHandler",
    "MCPCallHandler",
    "NotifyAdapter",
    "NotifyHandler",
    "SHARED_HANDLER_NAMES",
    "SubprocessGitCloneAdapter",
    "adapters_from_env",
    "build_handlers",
    "build_production_handlers",
]


def build_handlers(
    overrides: Mapping[str, Any] | None = None,
    *,
    approval_store: ApprovalStore | None = None,
    approval_secret: str | None = None,
    notifier: Any = None,
    notify_default_uid: str | None = None,
    dlp_scan: Any = None,
    git_clone_adapter: GitCloneAdapter | None = None,
    git_push_adapter: GitPushAdapter | None = None,
    file_sync_adapter: FileSyncAdapter | None = None,
    data_query_adapter: DataQueryAdapter | None = None,
    token_provider: Any | None = None,
) -> dict[str, Any]:
    """Instantiate the shared step library (adapters injectable for tests)."""

    secret = approval_secret or os.environ.get("TIDAL_APPROVAL_SECRET", "")
    store_path = os.environ.get("TIDAL_APPROVAL_STORE_PATH", "")
    endpoint = os.environ.get("TIDAL_APPROVAL_ENDPOINT", "").strip()
    if approval_store is None and endpoint and token_provider is not None:
        # Production sandboxes have no DB access: the runner is the approval
        # store, authenticated with the task token injected by the Job.
        approval_store = HttpApprovalStore(endpoint, token_provider)
    if approval_store is None and store_path:
        approval_store = FileApprovalStore(store_path)
    handlers: dict[str, Any] = {
        "fetch_context": FetchContextHandler(),
        "git_clone": GitCloneHandler(adapter=git_clone_adapter),
        "git_push": GitPushHandler(adapter=git_push_adapter),
        "mcp_call": MCPCallHandler(),
        "llm_infer": LlmInferHandler(),
        "code_run": CodeRunHandler(),
        "doc_transform": DocTransformHandler(),
        "data_query": DataQueryHandler(adapter=data_query_adapter),
        "file_sync": FileSyncHandler(adapter=file_sync_adapter),
        "notify": NotifyHandler(adapter=notifier, default_uid=notify_default_uid),
        "approval_gate": ApprovalGateHandler(
            approval_store or InMemoryApprovalStore(),
            notifier=notifier,
            secret=secret or None,
        ),
        "artifact_collect": ArtifactCollectHandler(dlp_scan=dlp_scan),
    }
    handlers.update(dict(overrides or {}))
    return handlers


def build_production_handlers(
    token_provider: Any,
    *,
    overrides: Mapping[str, Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Composition root: wire every adapter configured by the environment."""

    adapters = adapters_from_env(token_provider)
    adapters.update(
        {
            key: value
            for key, value in kwargs.items()
            if value is not None
        }
    )
    return build_handlers(
        overrides, token_provider=token_provider, **adapters
    )