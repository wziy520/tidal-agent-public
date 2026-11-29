"""大型科技制造企业 (US-401..US-466) executable workflows and domain handlers.

The package is self-contained: it defines the 66 WorkflowDef YAMLs under
``agent-runtime/workflows/rnd`` and the 93 named ``domain.*`` handlers used by
those definitions.  When the shared engine lands, ``WorkflowRegistry`` and the
handlers plug into its StepHandler protocol unchanged.
"""

from __future__ import annotations

from .base import DomainHandler, LocalContext, StepHandler, StepResult, WorkflowContext
from .handlers import HANDLER_ALIASES, build_handlers, resolve_handler
from .registry import EXPECTED_WORKFLOW_IDS, WorkflowRegistry
from .schema import StepDef, StepType, WorkflowDef
from .testing import (
    FakeRun,
    fake_common_output,
    fake_params_for,
    run_workflow_fake,
    sample_inputs_for,
    sample_value,
)

__all__ = [
    "EXPECTED_WORKFLOW_IDS",
    "HANDLER_ALIASES",
    "DomainHandler",
    "FakeRun",
    "LocalContext",
    "StepDef",
    "StepHandler",
    "StepResult",
    "StepType",
    "WorkflowContext",
    "WorkflowDef",
    "WorkflowRegistry",
    "build_handlers",
    "fake_common_output",
    "fake_params_for",
    "resolve_handler",
    "run_workflow_fake",
    "sample_inputs_for",
    "sample_value",
]
