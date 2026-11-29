"""Handler package with explicit registration (MVP, no entry points)."""

from __future__ import annotations

from tidal_runtime.handlers.base import (
    ArtifactRef,
    Handler,
    HandlerParams,
    HandlerResult,
    HandlerStatus,
)


def register_all() -> None:
    from tidal_runtime.handlers.code_dev.handler import CodeDevHandler
    from tidal_runtime.handlers.code_eval.handler import CodeEvalHandler
    from tidal_runtime.handlers.data.handler import DataHandler
    from tidal_runtime.handlers.doc.handler import DocHandler
    from tidal_runtime.handlers.review.handler import ReviewHandler
    from tidal_runtime.registry import HANDLERS, register

    for handler_class in (
        CodeDevHandler,
        CodeEvalHandler,
        ReviewHandler,
        DocHandler,
        DataHandler,
    ):
        handler = handler_class()
        if handler.task_type not in HANDLERS:
            register(handler)


__all__ = [
    "ArtifactRef",
    "Handler",
    "HandlerParams",
    "HandlerResult",
    "HandlerStatus",
    "register_all",
]