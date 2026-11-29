"""大型科技制造企业 story plugin set: 55 executable domain handlers covering US-301..US-369."""

from __future__ import annotations

from domain_handlers.mfg.contracts import (
    ArtifactRef,
    ContextRef,
    DistributionTarget,
    StepDef,
    StepHandler,
    StepResult,
    StepType,
    WorkflowDef,
    WorkflowRegistry,
    topological_order,
)
from domain_handlers.mfg.handlers.battery_semi import (
    BomConsistencyCheck,
    DrcDftTriage,
    ExperimentDataClean,
    FaReportGen,
    MultilingualDraft,
)
from domain_handlers.mfg.handlers.cae_ip import (
    BenchmarkMatrix,
    CaePostprocess,
    FtoAnalysis,
    ModelQualityCheck,
    OaResponseDraft,
    PatentDisclosureDraft,
)
from domain_handlers.mfg.handlers.finance_hr import (
    CompBandAnalysis,
    CostAnalysis,
    FpnaAnalysis,
    ResumeScreen,
)
from domain_handlers.mfg.handlers.hardware import (
    ComponentAlternateCheck,
    DesignChecklistReview,
    DmuInterferenceSummary,
    EcnImpactAnalysis,
)
from domain_handlers.mfg.handlers.manufacturing_it import (
    CustomsPrecheck,
    DataQualityRules,
    IncomingQualityTrend,
    InventoryReconcile,
    LayoutOptimization,
    LineBalanceAnalysis,
    SupplierAuditReport,
    TraceabilityChainCheck,
)
from domain_handlers.mfg.handlers.planning import (
    ContractDeviationReview,
    ProductionPlanning,
    QuoteNormalizeCompare,
)
from domain_handlers.mfg.handlers.process import (
    PfmeaDraft,
    ProcessDocConsistency,
    ProcessStatisticsReview,
)
from domain_handlers.mfg.handlers.quality import (
    CarbonAccounting,
    EightDDraft,
    EquipmentOeeAnalysis,
    HazardClassification,
    PpapCheck,
    SpareForecast,
)
from domain_handlers.mfg.handlers.security_audit import (
    AuditSampling,
    ExpenseAnomaly,
    ExportControlReview,
    PermissionAudit,
    PmoReporting,
    StandardTerminologyCheck,
)
from domain_handlers.mfg.handlers.software import (
    BranchDiffMatrix,
    EventLogCluster,
    MisraCheckPatch,
    TestcaseDraft,
    TraceabilityMatrix,
)
from domain_handlers.mfg.handlers.testing import (
    ConditionSliceReport,
    HaraDraft,
    MapDiffReport,
    NvhReportGen,
    ReportExtract,
)

HANDLER_CLASSES = (
    MisraCheckPatch,
    TraceabilityMatrix,
    BranchDiffMatrix,
    EventLogCluster,
    ComponentAlternateCheck,
    DesignChecklistReview,
    EcnImpactAnalysis,
    DmuInterferenceSummary,
    ProcessDocConsistency,
    PfmeaDraft,
    ProcessStatisticsReview,
    ReportExtract,
    TestcaseDraft,
    MapDiffReport,
    ConditionSliceReport,
    HaraDraft,
    NvhReportGen,
    BenchmarkMatrix,
    CaePostprocess,
    ModelQualityCheck,
    PatentDisclosureDraft,
    OaResponseDraft,
    FtoAnalysis,
    MultilingualDraft,
    BomConsistencyCheck,
    ExperimentDataClean,
    FaReportGen,
    DrcDftTriage,
    ProductionPlanning,
    QuoteNormalizeCompare,
    ContractDeviationReview,
    PpapCheck,
    EightDDraft,
    EquipmentOeeAnalysis,
    SpareForecast,
    HazardClassification,
    CarbonAccounting,
    TraceabilityChainCheck,
    DataQualityRules,
    InventoryReconcile,
    CustomsPrecheck,
    LineBalanceAnalysis,
    LayoutOptimization,
    SupplierAuditReport,
    IncomingQualityTrend,
    CostAnalysis,
    FpnaAnalysis,
    ResumeScreen,
    CompBandAnalysis,
    ExportControlReview,
    PermissionAudit,
    PmoReporting,
    AuditSampling,
    ExpenseAnomaly,
    StandardTerminologyCheck,
)

DOMAIN_HANDLERS = {cls.name: cls() for cls in HANDLER_CLASSES}
HANDLERS = DOMAIN_HANDLERS
HANDLER_NAMES = frozenset(DOMAIN_HANDLERS)
HANDLER_US = {cls.name: tuple(cls.us) for cls in HANDLER_CLASSES}
US_COVERAGE = frozenset(us for values in HANDLER_US.values() for us in values)

EXPECTED_HANDLER_COUNT = 55
EXPECTED_US = frozenset(f"US-{number}" for number in range(301, 370))

if len(DOMAIN_HANDLERS) != EXPECTED_HANDLER_COUNT:  # pragma: no cover - import guard
    raise RuntimeError(
        f"expected {EXPECTED_HANDLER_COUNT} 大型科技制造企业 handlers, got {len(DOMAIN_HANDLERS)}"
    )
if US_COVERAGE != EXPECTED_US:  # pragma: no cover - import guard
    missing = sorted(EXPECTED_US - US_COVERAGE)
    extra = sorted(US_COVERAGE - EXPECTED_US)
    raise RuntimeError(f"大型科技制造企业 handler US coverage mismatch: missing={missing} extra={extra}")


def build_handlers() -> dict[str, StepHandler]:
    """Fresh handler mapping for the workflow registry."""

    return dict(DOMAIN_HANDLERS)


__all__ = [
    "ArtifactRef",
    "ContextRef",
    "DOMAIN_HANDLERS",
    "DistributionTarget",
    "EXPECTED_US",
    "HANDLER_CLASSES",
    "HANDLER_NAMES",
    "HANDLER_US",
    "HANDLERS",
    "US_COVERAGE",
    "StepDef",
    "StepHandler",
    "StepResult",
    "StepType",
    "WorkflowDef",
    "WorkflowRegistry",
    "build_handlers",
    "topological_order",
]