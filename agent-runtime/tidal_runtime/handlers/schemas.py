"""Index of every handler params model (shared with submission validation)."""

from __future__ import annotations

from tidal_runtime.handlers.code_dev.params import CodeDevParams
from tidal_runtime.handlers.code_eval.params import CodeEvalParams
from tidal_runtime.handlers.data.params import DataParams
from tidal_runtime.handlers.doc.params import DocParams
from tidal_runtime.handlers.review.params import ReviewParams

PARAMS_BY_TASK_TYPE = {
    "code_dev": CodeDevParams,
    "code_eval": CodeEvalParams,
    "review": ReviewParams,
    "doc": DocParams,
    "data": DataParams,
}

__all__ = [
    "CodeDevParams",
    "CodeEvalParams",
    "DataParams",
    "DocParams",
    "PARAMS_BY_TASK_TYPE",
    "ReviewParams",
]