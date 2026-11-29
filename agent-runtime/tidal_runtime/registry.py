"""Explicit handler registry (no entry points in the MVP)."""

from __future__ import annotations

from tidal.models import TaskType

from tidal_runtime.errors import FatalError
from tidal_runtime.handlers.base import Handler

HANDLERS: dict[TaskType, Handler] = {}


def register(handler: Handler) -> None:
    if handler.task_type in HANDLERS:
        raise RuntimeError(f"duplicate handler: {handler.task_type}")
    HANDLERS[handler.task_type] = handler


def get_handler(task_type: TaskType | str) -> Handler:
    try:
        resolved = TaskType(task_type)
        return HANDLERS[resolved]
    except (KeyError, ValueError) as exc:
        raise FatalError(f"unknown_task_type:{task_type}") from exc


def register_all() -> None:
    from tidal_runtime.handlers import register_all as register_handlers

    register_handlers()