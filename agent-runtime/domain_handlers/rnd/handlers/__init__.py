"""Explicit 大型科技制造企业 domain handler registry (no entry points)."""

from __future__ import annotations

from typing import Any

from .algorithm import ALGORITHM_HANDLERS
from .hardware import HARDWARE_HANDLERS
from .software import SOFTWARE_HANDLERS
from .support import SUPPORT_HANDLERS
from .verification import VERIFICATION_HANDLERS

HANDLER_CLASSES = (
    *ALGORITHM_HANDLERS,
    *SOFTWARE_HANDLERS,
    *HARDWARE_HANDLERS,
    *VERIFICATION_HANDLERS,
    *SUPPORT_HANDLERS,
)

# Framework section 5 examples that map onto canonical 13b handlers.
HANDLER_ALIASES = {
    "firmware_ci": "firmware_build_matrix",
    "fpga_lint": "fpga_impl_review",
    "optical_sim_review": "optical_mtf_analysis",
    "patent_disclosure": "citation_check",
}


def build_handlers() -> dict[str, Any]:
    handlers: dict[str, Any] = {}
    for handler_class in HANDLER_CLASSES:
        handler = handler_class()
        if not handler.name:
            raise RuntimeError(f"handler {handler_class.__name__} has no name")
        if handler.name in handlers:
            raise RuntimeError(f"duplicate domain handler: {handler.name}")
        handlers[handler.name] = handler
    return handlers


def resolve_handler(name: str, handlers: dict[str, Any]) -> Any | None:
    canonical = HANDLER_ALIASES.get(name, name)
    return handlers.get(canonical)


__all__ = [
    "HANDLER_ALIASES",
    "HANDLER_CLASSES",
    "build_handlers",
    "resolve_handler",
]
