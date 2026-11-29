"""Registry validation and per-story fake end-to-end execution for 大型科技制造企业.

Each of the 69 stories is executed through a fake shared-step engine while the
real domain handler runs, so the DAG, output wiring and artifacts are verified.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from services.runner.workflow_engine import WorkflowContext, WorkflowEngine
from tidal.errors import ValidationError as TidalValidationError
from tidal.models import Task

from domain_handlers.mfg import (
    DOMAIN_HANDLERS,
    HANDLER_US,
    US_COVERAGE,
    WorkflowRegistry,
    build_handlers,
    topological_order,
)
from domain_handlers.mfg.contracts import (
    DistributionTarget,
    StepDef,
    StepResult,
    StepType,
    WorkflowDef,
)
from domain_handlers.mfg.support import emit

WORKFLOW_DIR = Path(__file__).resolve().parents[1] / "workflows" / "mfg"
EXPECTED_IDS = [f"US-{number}" for number in range(301, 370)]
EXPECTED_SET = set(EXPECTED_IDS)


# ---------------------------------------------------------------------------
# fakes for shared engine steps
# ---------------------------------------------------------------------------
class FakeArtifacts:
    def __init__(self) -> None:
        self.put_calls: list[tuple[str, bytes]] = []

    async def put(self, name: str, data: bytes) -> str:
        self.put_calls.append((name, data))
        return f"memory://artifacts/{name}"


class FakeLLM:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def complete(self, prompt: str, system: str | None = None, **_: Any) -> dict[str, Any]:
        self.calls.append(prompt)
        return {
            "text": json.dumps(
                {"summary": "domain narrative", "recommendations": ["review required"]}
            ),
            "usage": {"total_tokens": 11},
        }

    async def chat(self, messages: list[dict[str, str]], **_: Any) -> dict[str, Any]:
        self.calls.append(messages[-1]["content"])
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {"summary": "domain narrative", "recommendations": ["review required"]}
                        )
                    }
                }
            ],
            "usage": {"total_tokens": 11},
        }


class FakeMCP:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def call(self, server: str, tool: str, params: dict[str, Any] | None = None) -> Any:
        self.calls.append((server, tool, params or {}))
        return {"rows": [], "server": server, "tool": tool}


@dataclass
class FakeContext:
    params: dict[str, Any]
    artifacts: FakeArtifacts = field(default_factory=FakeArtifacts)
    llm: FakeLLM = field(default_factory=FakeLLM)
    mcp: FakeMCP = field(default_factory=FakeMCP)
    resolved_context: dict[str, dict[str, Any]] = field(default_factory=dict)
    logger: logging.Logger = field(default_factory=lambda: logging.getLogger("test.mfg"))
    drained: bool = False

    def should_drain(self) -> bool:
        return self.drained


# ---------------------------------------------------------------------------
# deterministic sample data shared by all stories
# ---------------------------------------------------------------------------
def sample_bundle() -> dict[str, Any]:
    requirements = [
        {
            "id": "REQ-1",
            "text": "Torque command shall be limited",
            "asil": "C",
            "requirement_id": "REQ-1",
        },
        {
            "id": "REQ-2",
            "text": "Brake response within 100ms",
            "asil": "D",
            "requirement_id": "REQ-2",
        },
    ]
    commits = [
        {"id": "C1", "requirement_id": "REQ-1", "file": "src/torque.c"},
        {"id": "C2", "requirement_id": "REQ-2", "file": "src/brake.c"},
    ]
    tests = [
        {"id": "T1", "requirement_id": "REQ-1", "status": "passed"},
        {"id": "T2", "requirement_id": "REQ-1", "status": "failed"},
    ]
    bom = [
        {"part": "P1", "qty": 2, "cost": 10.0, "supplier": "S1", "model": "M1", "factory": "F1"},
        {"part": "P2", "qty": 4, "cost": 5.0, "parent": "P1", "model": "M1", "factory": "F1"},
    ]
    candidates = [
        {
            "part": "P1",
            "candidate": "ALT-1",
            "certifications": ["AEC-Q100", "AEC-Q101"],
            "electrical_match": True,
            "package_match": True,
            "temp_grade_match": True,
            "lifecycle": "active",
        },
        {
            "part": "P1",
            "candidate": "ALT-2",
            "certifications": ["AEC-Q100"],
            "electrical_match": False,
            "package_match": True,
            "temp_grade_match": True,
            "lifecycle": "active",
        },
        {
            "part": "P2",
            "candidate": "ALT-3",
            "certifications": ["AEC-Q100", "AEC-Q101"],
            "electrical_match": True,
            "package_match": True,
            "temp_grade_match": True,
            "lifecycle": "eol",
        },
    ]
    stats = [
        {
            "param": "P1",
            "values": [10.0, 10.5, 9.8, 10.2, 10.1, 10.3],
            "factory": "F1",
            "module": "M1",
            "lsl": 9.0,
            "usl": 11.0,
            "batch": "B1",
            "supplier": "S1",
            "vin": "VIN0000000000001",
            "links": ["receiving", "line", "vin"],
        },
        {
            "param": "P2",
            "values": [5.0, 5.1, 6.5, 5.2, 7.0, 5.3],
            "factory": "F2",
            "module": "M2",
            "lsl": 4.0,
            "usl": 6.0,
            "batch": "B2",
            "supplier": "S2",
            "vin": "VIN0000000000002",
            "links": ["receiving", "line"],
        },
    ]
    alerts = [
        {
            "id": "A1",
            "line": "L1",
            "param": "P1",
            "shift": "A",
            "code": "SPC-1",
            "message": "value out of control",
            "safety": True,
            "ts": "2026-11-01T01:00:00Z",
        },
        {
            "id": "A2",
            "line": "L1",
            "param": "P1",
            "shift": "A",
            "code": "SPC-1",
            "message": "value out of control",
            "ts": "2026-11-01T02:00:00Z",
        },
    ]
    logs = [
        {
            "ts": "2026-11-01T01:00:00Z",
            "code": "E1",
            "message": "Install failed partition mount VIN1HGCM82633A004352 at Shenzhen",
            "version": "v1",
            "vin": "1HGCM82633A004352",
            "city": "Shenzhen",
        },
        {
            "ts": "2026-11-01T02:00:00Z",
            "code": "E1",
            "message": "Install failed partition mount VIN1HGCM82633A004353 at Shenzhen",
            "version": "v1",
            "vin": "1HGCM82633A004353",
            "city": "Shenzhen",
        },
    ]
    contracts = [
        {
            "id": "CT1",
            "clauses": {
                "payment": "30 days",
                "warranty": "12 months",
                "liability": "unlimited",
                "ip": "supplier",
                "dispute": "arbitration",
            },
            "supplier": "S1",
        }
    ]
    framework = {
        "clauses": {
            "payment": "60 days",
            "warranty": "24 months",
            "liability": "capped",
            "ip": "customer",
            "dispute": "court",
        }
    }
    return {
        "workdir": {
            "path": "/workspace",
            "branches": ["main", "dev"],
            "files": ["src/a.c", "src/b.c"],
            "findings": [
                {
                    "rule": "MISRA-C-2012-10.1",
                    "severity": "blocker",
                    "file": "src/a.c",
                    "line": 10,
                    "message": "operand type mismatch",
                    "fix": "int32_t value;",
                },
                {
                    "rule": "MISRA-C-2012-17.7",
                    "severity": "major",
                    "file": "src/b.c",
                    "line": 20,
                    "message": "return value ignored",
                    "fix": "",
                },
            ],
            "variants": [
                {"branch": "main", "key": "torque_cmd", "dimension": "interface_sig", "value": "100"},
                {"branch": "dev", "key": "torque_cmd", "dimension": "interface_sig", "value": "120"},
                {"branch": "main", "key": "config_flag", "dimension": "config_item", "value": "on"},
                {
                    "branch": "dev",
                    "key": "config_flag",
                    "dimension": "config_item",
                    "value": "on",
                    "comment": "comment-only",
                },
            ],
        },
        "baseline": {"files": {"src/a.c": "int x;"}, "clauses": {"payment": "30 days"}},
        "requirements": requirements,
        "reqs": requirements,
        "commits": commits,
        "design": commits,
        "tests": tests,
        "evidence": tests,
        "diff": commits,
        "bom": bom,
        "candidates": candidates,
        "netlist": [
            {"ref": "R1", "stress": 8.0, "rated": 10.0, "category": "safety"},
            {"ref": "C1", "stress": 4.0, "rated": 10.0, "category": "signal"},
        ],
        "derating": {"R1": 0.6, "default": 0.8},
        "emc": {"checks": [{"id": "EMC-1", "status": "pass", "clause": "CISPR 25"}]},
        "checklist": [
            {"id": "CHK-1", "status": "pass", "safety": False},
            {"id": "CHK-2", "status": "major", "safety": True, "evidence": "photo-1"},
        ],
        "ecns": [
            {"id": "ECN-1", "part": "P1", "type": "physical", "description": "change bracket"},
            {"id": "ECN-2", "part": "P2", "type": "document", "description": "drawing note"},
        ],
        "manual": [
            {"section": "S1", "title": "Brake service", "text": "warning brake system"},
            {"section": "S2", "title": "Spare parts", "text": "part P1"},
        ],
        "drawings": [{"id": "D1", "part": "P1"}],
        "dmu": [
            {"assembly": "A1", "component": "C1", "interference": 3.0, "severity": "high"},
            {"assembly": "A1", "component": "C2", "interference": 1.0, "severity": "low"},
            {"assembly": "A2", "component": "C3", "interference": 2.0, "severity": "medium"},
        ],
        "cases": [
            {"id": "CASE-1", "title": "lightweight bracket", "scope": "project", "benefit": 2.5, "risk": "low"},
            {"id": "CASE-2", "title": "other BU case", "scope": "bu", "benefit": 5.0, "risk": "medium"},
        ],
        "pfmea": [
            {
                "process": "OP10",
                "failure_mode": "crack",
                "control": "visual",
                "characteristic": "CC1",
                "version": "1.0",
                "severity": 8,
                "occurrence": 4,
                "detection": 3,
            }
        ],
        "cp": [
            {
                "process": "OP10",
                "control": "gauge",
                "characteristic": "CC1",
                "version": "2.0",
            }
        ],
        "wi": [{"process": "OP10", "control": "visual", "version": "1.0"}],
        "processes": [{"id": "OP10"}, {"id": "OP20"}],
        "reports": [
            {
                "id": "R1",
                "type": "DV",
                "sequence": 1,
                "conditions": {"temp": 25},
                "results": [{"name": "voltage", "value": 12}],
                "verdict": "pass",
                "conclusion": "ok",
                "device_family": "FAM1",
                "test_type": "HTOL",
                "duration_h": 1000,
            },
            {
                "id": "R2",
                "type": "DV",
                "sequence": 2,
                "conditions": {"temp": 85},
                "results": [{"name": "voltage", "value": 11}],
                "verdict": "fail",
                "conclusion": "retest",
                "retest": True,
                "device_family": "FAM1",
                "test_type": "THB",
                "duration_h": 500,
            },
        ],
        "logs": logs,
        "versions": [{"version": "v1", "date": "2026-11-01"}],
        "hil": [{"code": "E1", "ecu": "ECU1", "message": "HIL mismatch"}],
        "alerts": alerts,
        "shifts": [{"line": "L1", "shift": "A"}],
        "params": {"features": ["code"], "feature": "code"},
        "stats": stats,
        "session": {
            "id": "S1",
            "version": "v1",
            "samples": [
                {"event": "accel", "ts": "2026-11-01T01:00:00Z", "speed": 30, "torque": 100},
                {"event": "climb", "ts": "2026-11-01T02:00:00Z", "speed": 20, "torque": 120},
            ],
        },
        "files": [
            {
                "path": "res1",
                "status": "ok",
                "metrics": {"intrusion": 120.0, "accel_peak": 45.0, "energy_curve": 10.0},
            }
        ],
        "models": [
            {"id": "M1", "mesh_quality": 0.1, "materials": ["steel", "missing_alloy"]},
            {"id": "M2", "mesh_quality": 0.8, "materials": ["steel"]},
        ],
        "matlib": [{"name": "steel", "density": 7.8}],
        "scheme": {
            "title": "battery cooling plate",
            "problem": "thermal hot spot",
            "solution": "microchannel cooling plate",
            "features": ["microchannel", "cooling plate"],
            "embodiments": ["aluminum plate"],
        },
        "patents": [
            {
                "id": "PAT-1",
                "title": "microchannel cooling plate",
                "claims": ["cooling plate with microchannel"],
                "status": "active",
                "family": "F1",
                "markets": ["CN"],
            },
            {
                "id": "PAT-2",
                "title": "battery tray",
                "claims": ["tray structure"],
                "status": "expired",
                "family": "F2",
                "markets": ["US"],
            },
        ],
        "oa": {"points": [{"id": "O1", "text": "权利要求不清楚"}]},
        "app": {"claims": [{"id": "C1", "text": "一种冷却板", "narrowing_feature": "微通道"}]},
        "comparison": [{"id": "D1", "title": "对比文件1"}],
        "features": [
            {"id": "F1", "text": "microchannel cooling plate", "patent": "PAT-1"},
            {"id": "F2", "text": "battery tray", "patent": "PAT-2"},
        ],
        "source": {
            "sections": [
                {"id": "S1", "text": "Torque warning applies to brake system"},
                {"id": "S2", "text": "Install battery pack"},
            ]
        },
        "glossary": {
            "terms": [
                {
                    "term": "torque",
                    "definition": "rotational force",
                    "translation": {"en": "torque", "de": "Drehmoment"},
                    "version": "1",
                },
                {
                    "term": "torque",
                    "definition": "tightening force",
                    "translation": {"en": "torque"},
                    "version": "2",
                },
                {
                    "term": "battery",
                    "definition": "energy storage device",
                    "translation": {"en": "battery"},
                    "version": "1",
                },
            ]
        },
        "catalog": [
            {"part": "P1", "status": "active", "drawing": "D1", "safety": True},
            {"part": "P3", "status": "obsolete", "replacement": "P4"},
        ],
        "raw": [
            {"batch": "B1", "formula": "F1", "capacity": 100, "resistance": 0.5, "cycle": 1000, "rate": 2.0, "process_temp": 80},
            {"batch": "B2", "formula": "F1", "capacity": 102, "resistance": 0.51, "cycle": 980, "rate": 2.1, "process_temp": 80},
            {"batch": "B3", "formula": "F2", "capacity": 90, "resistance": 0.6, "cycle": 900, "rate": 1.8},
        ],
        "records": [
            {
                "id": "S1",
                "failure": "short",
                "safety": True,
                "process": "OP10",
                "material": "M1",
                "timeline": [{"ts": "2026-11-01T01:00:00Z", "event": "incoming"}],
            },
            {"id": "S2", "failure": "swelling", "process": "OP20", "design": "rev-B"},
        ],
        "drc": [
            {"rule": "R1", "region": "A", "severity": "high", "count": 3},
            {"rule": "R2", "region": "B", "severity": "major", "count": 1},
        ],
        "vectors": [{"id": "V1", "coverage": 0.8, "faults": 2}, {"id": "V2", "coverage": 0.95, "faults": 0}],
        "waivers": [{"rule": "R2", "region": "B", "id": "W1"}],
        "orders": [
            {"id": "O1", "qty": 100, "due": 5, "factory": "F1", "cost": 10, "material": "M1"},
            {"id": "O2", "qty": 50, "due": 2, "factory": "F2", "cost": 30, "material": "M2"},
        ],
        "capacity": [
            {"factory": "F1", "hours": 100, "maintenance": 10},
            {"factory": "F2", "hours": 50, "maintenance": 5},
        ],
        "materials": [
            {"id": "M1", "available": 50},
            {"id": "M2", "available": 100},
        ],
        "factories": ["F1", "F2"],
        "schedule": [{"id": "O0", "qty": 10, "hours": 5}],
        "inventory": [
            {"part": "P1", "qty": 100, "safety": 30, "warehouse": "W1", "packaging": "box"},
            {"part": "M1", "qty": 10, "safety": 20},
        ],
        "eta": [{"part": "M1", "eta_days": 7}],
        "quotes": [
            {"supplier": "S1", "part": "P1", "price": 10, "currency": "USD", "moq": 100, "payment_days": 30},
            {"supplier": "S2", "part": "P1", "price": 60, "currency": "CNY", "moq": 100, "payment_days": 60},
            {"supplier": "S3", "part": "P2", "price": 5, "currency": "CNY", "authorized": False},
        ],
        "items": [
            {"part": "P1", "category": "electronic", "authorized": True},
            {"part": "P2", "category": "restricted", "authorized": False},
        ],
        "contracts": contracts,
        "contract": contracts[0],
        "framework": framework,
        "template": framework,
        "supplier": [{"id": "S1", "delivery_delay_days": 12, "risks": ["financial"]}],
        "risk": [{"supplier": "S1", "risk": "financial", "level": "high"}],
        "pack": [
            {"doc": "PFMEA", "version": "1.0", "signed": True},
            {"doc": "Control Plan", "version": "2.0", "signed": False},
            {"doc": "PSW", "version": "1.0", "signed": True},
        ],
        "complaint": {"id": "CM1", "description": "brake noise", "owner": "qe-1"},
        "trace": [{"batch": "B1", "supplier": "S1"}],
        "history": [
            {
                "id": "8D-1",
                "process": "OP10",
                "root_cause": "fixture wear",
                "actions": "replace fixture",
                "effectiveness": 0.9,
                "project": "P1",
            }
        ],
        "workorders": [
            {"asset": "M1", "fault": "bearing", "downtime_min": 60, "setup_min": 10},
            {"asset": "M1", "fault": "bearing", "downtime_min": 30},
        ],
        "downtime": [{"asset": "M1", "minutes": 90, "cause": "bearing"}],
        "iot": [{"asset": "M1", "operating_hours": 700}],
        "consumption": [
            {"part": "P1", "monthly": [10, 12, 14], "factory": "F1"},
            {"part": "P2", "monthly": [1, 2, 1], "factory": "F1"},
        ],
        "tooling": [{"id": "T1", "uses": 900, "life": 1000, "monthly_use": 50, "factory": "F1"}],
        "hazards": [
            {"id": "H1", "category": "electrical", "severity": 4, "likelihood": 4, "factory": "F1"},
            {"id": "H2", "category": "fire", "severity": 3, "likelihood": 2, "factory": "F1"},
        ],
        "regulations": [
            {"id": "REG1", "category": "electrical", "effective": "2024-01-01", "clause": "5.1", "version": "2024"},
            {"id": "REG2", "category": "fire", "effective": "2015-01-01", "clause": "3.2", "version": "2015"},
        ],
        "regs": [
            {"id": "REG1", "category": "electrical", "effective": "2024-01-01", "clause": "5.1", "version": "2024"},
            {"id": "REG2", "category": "fire", "effective": "2015-01-01", "clause": "3.2", "version": "2015"},
        ],
        "energy": [
            {"factory": "F1", "scope": "scope1", "kwh": 1000, "factor": 0.5},
            {"factory": "F1", "scope": "scope2", "kwh": 2000, "factor": 0.4},
        ],
        "logistics": [{"factory": "F1", "km": 100, "factor": 0.1}],
        "procurement": [{"factory": "F1", "spend": 1000, "factor": 0.2}],
        "specs": [
            {
                "table": "T1",
                "columns": [
                    {"name": "id", "nullable": False, "unique": True, "timestamp": False},
                    {"name": "status", "nullable": False, "enum": ["ok", "bad"]},
                ],
            }
        ],
        "metadata": [{"table": "T1", "rows": [{"id": "1", "status": "ok"}, {"id": "1", "status": "bad"}]}],
        "samples": [{"table": "T1", "rows": [{"id": "1", "status": "ok"}, {"id": "1", "status": "bad"}]}],
        "dataset_ref": {"dataset": "trace", "factory": "F1"},
        "link_stats": stats,
        "inv": [
            {"warehouse": "W1", "part": "P1", "qty": 20, "safety": 30, "packaging": "box"},
            {"warehouse": "W1", "part": "P2", "qty": 50, "safety": 20},
        ],
        "cons": [{"warehouse": "W1", "part": "P1", "qty": 10}],
        "arrivals": [{"warehouse": "W1", "part": "P1", "qty": 25}],
        "declarations": [
            {
                "id": "DEC1",
                "order": "O1",
                "amount": 100,
                "value": 100,
                "currency": "USD",
                "origin": "CN",
                "hs_code": "8501",
                "country": "US",
                "origin_certificate": False,
            }
        ],
        "shipments": [{"id": "SH1", "order": "O1", "country": "US"}],
        "times": [
            {"line": "L1", "process": "OP10", "seconds": [10, 12, 11]},
            {"line": "L1", "process": "OP20", "seconds": [20, 21, 22]},
        ],
        "time_studies": [
            {"line": "L1", "process": "OP10", "seconds": [10, 12, 11]},
            {"line": "L1", "process": "OP20", "seconds": [20, 21, 22]},
        ],
        "layout": {
            "stations": [{"id": "ST1", "area_m2": 100}, {"id": "ST2", "area_m2": 80}],
            "aisles": [{"id": "A1", "width_m": 1.0}, {"id": "A2", "width_m": 2.0}],
        },
        "wip": [{"line": "L1", "wip": 20}],
        "logistics_volume": [{"from": "ST1", "to": "ST2", "distance_m": 50}],
        "photos": [{"id": "photo-1", "path": "s3://photo-1"}],
        "incoming": [
            {"supplier": "S1", "lot": "L1", "qty": 100, "defects": 2, "month": "2026-01"},
            {"supplier": "S1", "lot": "L2", "qty": 100, "defects": 8, "month": "2026-02"},
            {"supplier": "S2", "lot": "L3", "qty": 100, "defects": 1, "month": "2026-02"},
        ],
        "defects": [
            {"supplier": "S1", "lot": "L2", "defect": "scratch", "count": 8, "line_stop_min": 30}
        ],
        "batches": [{"supplier": "S1", "lot": "L1"}, {"supplier": "S1", "lot": "L2"}],
        "bom_cost": [
            {"part": "P1", "material": 10, "labor": 2, "manufacturing": 1, "logistics": 0.5, "factory": "F1"},
            {"part": "P1", "material": 10, "labor": 4, "manufacturing": 1, "logistics": 0.5, "factory": "F2"},
        ],
        "labor": [{"factory": "F1", "rate": 30}, {"factory": "F2", "rate": 40}],
        "should_cost": {"P1": 8.0},
        "history_models": [{"part": "P1", "cost": 12.0, "should_cost": 8.0, "owner": "procurement"}],
        "history_bom": [{"part": "P1", "cost": 12.0, "should_cost": 8.0}],
        "actuals": [
            {"month": "2026-01", "revenue": 100, "cost": 80, "expense": 10, "volume": 100},
            {"month": "2026-02", "revenue": 110, "cost": 85, "expense": 11, "volume": 110},
        ],
        "budget": [
            {"month": "2026-01", "revenue": 95, "cost": 78, "expense": 9, "volume": 95},
        ],
        "volume": [{"month": "2026-01", "volume": 95}],
        "assumptions": {"revenue_growth": 0.05, "cost_growth": 0.03},
        "resumes": [
            {"id": "R1", "skills": ["python", "c"], "years": 5},
            {"id": "R2", "skills": ["python"], "years": 2},
            {"id": "R3"},
        ],
        "jobs": [{"id": "J1", "skills": ["python"], "min_years": 3}],
        "comp": [
            {"grade": "G1", "region": "CN", "salary": 100000},
            {"grade": "G1", "region": "CN", "salary": 105000},
            {"grade": "G1", "region": "CN", "salary": 110000},
            {"grade": "G1", "region": "CN", "salary": 115000},
            {"grade": "G1", "region": "CN", "salary": 120000},
            {"grade": "G2", "region": "CN", "salary": 90000},
        ],
        "benchmark": [{"grade": "G1", "region": "CN", "p50": 108000}],
        "policies": [
            {"system": "SAP", "principal": "u1", "role": "admin", "last_used_days": 120, "active": True},
            {"system": "SAP", "principal": "u2", "role": "viewer", "last_used_days": 2, "active": True},
        ],
        "assets": [{"system": "SAP", "id": "A1", "confidential": True}],
        "labels": [{"asset": "A2", "label": "secret"}],
        "projects": [
            {"id": "P1", "gate": "G3", "planned": "2026-11-01", "actual": "2026-11-15", "deps": ["P2"]},
            {"id": "P2", "gate": "G2", "planned": "2026-11-10", "actual": "2026-11-10"},
        ],
        "deps": [{"from": "P1", "to": "P2", "lag_days": 3}],
        "dependencies": [{"from": "P1", "to": "P2", "lag_days": 3}],
        "weekly": [{"project": "P1", "progress": 0.5, "quality": 0.8, "cost": 0.9}],
        "qms": [{"project": "P1", "issues": 2}],
        "plm": [{"project": "P1", "deliverables": 5}],
        "packages": [
            {"id": "PK1", "supplier": "S1", "amount": 100, "bidders": ["S1", "S2"]},
            {"id": "PK2", "supplier": "S3", "amount": 200, "bidders": ["S3"]},
        ],
        "tenders": [
            {"package": "PK1", "supplier": "S1", "price": 100},
            {"package": "PK1", "supplier": "S2", "price": 100.5},
        ],
        "registry": [
            {"company": "S1", "shareholders": ["S2"], "people": ["p1"]},
            {"company": "S2", "shareholders": [], "people": ["p1"]},
        ],
        "expenses": [
            {"id": "E1", "amount": 6000, "date": "2026-01-01", "employee": "u1", "invoice": "INV1"},
            {"id": "E2", "amount": 3000, "date": "2026-01-01", "employee": "u1", "invoice": "INV1"},
            {"id": "E3", "amount": 100, "date": "2026-01-02", "employee": "u2", "invoice": "INV2"},
        ],
        "invoices": [{"id": "INV1", "amount": 9000}, {"id": "INV2", "amount": 100}],
        "approvals": [
            {"id": "E1", "status": "approved"},
            {"id": "E3", "status": "approved"},
        ],
        "standards": [
            {"id": "STD1", "title": "torque specification", "terms": ["torque"], "version": "1"},
            {"id": "STD1", "title": "torque specification", "terms": ["torque"], "version": "2"},
        ],
        "arch": [{"function": "torque_control"}],
        "hara": [{"id": "HARA-1", "function": "torque_control", "severity": 3, "exposure": 3, "controllability": 2}],
        "incidents": [{"id": "INC-1", "function": "torque_control"}],
        "map_diff": [
            {"module": "M1", "parameter": "torque_limit", "a": 100, "b": 120},
            {"module": "M2", "parameter": "gain", "a": 1.0, "b": 1.05},
        ],
        "observations": [],
    }


def sample_value(schema: dict[str, Any]) -> Any:
    if "default" in schema:
        return schema["default"]
    if "enum" in schema:
        return schema["enum"][0]
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next((item for item in kind if item != "null"), "string")
    if kind == "array":
        minimum = schema.get("minItems", 2)
        count = max(2, minimum)
        return [sample_value(schema.get("items", {"type": "string"})) for _ in range(count)]
    if kind == "integer":
        return schema.get("minimum", 1)
    if kind == "number":
        return schema.get("minimum", 1.0)
    if kind == "boolean":
        return True
    if kind == "object":
        properties = schema.get("properties", {})
        if "start" in properties:
            return {"start": "2026-11-01", "end": "2026-11-20"}
        return {}
    fmt = schema.get("format")
    if fmt == "uri":
        return "s3://sample/input.json"
    if fmt == "date-time":
        return "2026-11-20T21:00:00+08:00"
    return "sample"


ROUTING_PARAMS = {
    "distribution",
    "context_refs",
    "data_level",
    "zone",
    "clearance",
    "owner_uid",
    "tenant_id",
    "task_type",
}


def sample_params(wf: WorkflowDef) -> dict[str, Any]:
    schema = wf.params_schema
    params = {
        name: sample_value(prop)
        for name, prop in schema.get("properties", {}).items()
        if name not in ROUTING_PARAMS
    }
    params["project_space"] = "proj-demo"
    params["domain_cell"] = wf.domain_cell
    params["data_labels"] = ["internal"]
    return params


# ---------------------------------------------------------------------------
# fake engine
# ---------------------------------------------------------------------------
BUNDLE_OVERRIDES: dict[str, dict[str, Any]] = {
    # US-306 reuses the generic "specs"/"checklist" fetch output names for
    # derating rules and EMC checks rather than data-quality table specs.
    "US-306": {
        "specs": {"R1": 0.6, "default": 0.8},
        "checklist": {"checks": [{"id": "EMC-1", "status": "pass", "clause": "CISPR 25"}]},
    },
}


class FakeEngine:
    def __init__(self, handlers: dict[str, Any]) -> None:
        self.handlers = handlers
        self.executed: list[str] = []
        self.overrides: dict[str, Any] = {}

    async def run(self, wf: WorkflowDef, params: dict[str, Any]):
        self.overrides = BUNDLE_OVERRIDES.get(wf.id, {})
        ctx = FakeContext(params=params)
        results: dict[str, StepResult] = {}
        states: dict[str, str] = {}
        steps = {step.id: step for step in wf.steps}
        for step_id in topological_order(wf.steps):
            step = steps[step_id]
            assert all(states.get(dep) == "done" for dep in step.depends_on)
            if step.type is StepType.DOMAIN:
                result = await self.handlers[step.uses].execute(step, ctx)
                self.executed.append(step.uses)
            else:
                result = await self._shared(step, ctx)
            assert result.status == "succeeded", (wf.id, step_id, result.error)
            for declared in step.outputs:
                assert declared in result.outputs, (wf.id, step_id, declared)
            states[step_id] = "done"
            results[step_id] = result
            ctx.resolved_context[step_id] = dict(result.outputs)
        return states, results, ctx

    async def _shared(self, step: StepDef, ctx: FakeContext) -> StepResult:
        bundle = sample_bundle()
        bundle.update(self.overrides)
        outputs: dict[str, Any] = {}
        artifacts = []
        if step.type is StepType.FETCH_CONTEXT:
            outputs = {name: bundle.get(name, bundle) for name in step.outputs}
        elif step.type is StepType.LLM_INFER:
            for name in step.outputs:
                ref = await emit(ctx, name, f"# {name}\n\nnarrative\n")
                artifacts.append(ref)
                outputs[name] = ref.uri
        elif step.type is StepType.DOC_TRANSFORM:
            mapping = {
                "pfmea.json": bundle["pfmea"],
                "cp.json": bundle["cp"],
                "wi.json": bundle["wi"],
                "normalized.json": bundle["reports"],
            }
            for name in step.outputs:
                ref = await emit(ctx, name, mapping.get(name, bundle["reports"]))
                artifacts.append(ref)
                outputs[name] = ref.uri
        elif step.type is StepType.DATA_QUERY:
            mapping = {
                "aggregates.json": bundle["stats"],
                "dq_samples.json": bundle["samples"],
                "link_stats.json": bundle["stats"],
            }
            for name in step.outputs:
                ref = await emit(ctx, name, mapping.get(name, bundle["stats"]))
                artifacts.append(ref)
                outputs[name] = ref.uri
        elif step.type is StepType.CODE_RUN:
            for name in step.outputs:
                ref = await emit(ctx, name, bundle["map_diff"])
                artifacts.append(ref)
                outputs[name] = ref.uri
        elif step.type is StepType.ARTIFACT_COLLECT:
            manifest = {
                "collected": [name for name, _ in ctx.artifacts.put_calls],
                "count": len(ctx.artifacts.put_calls),
            }
            for name in step.outputs:
                ref = await emit(ctx, name, manifest)
                artifacts.append(ref)
                outputs[name] = ref.uri
        elif step.type is StepType.APPROVAL_GATE:
            for name in step.outputs:
                outputs[name] = {"state": "approved", "policy": step.inputs.get("policy", "")}
        elif step.type is StepType.NOTIFY:
            outputs = {}
        elif step.type is StepType.FILE_SYNC:
            for name in step.outputs:
                outputs[name] = f"memory://files/{name}"
        else:
            for name in step.outputs:
                outputs[name] = f"memory://{step.type.value}/{name}"
        return StepResult.ok(
            outputs=outputs,
            artifacts={ref.name: ref.uri for ref in artifacts},
        )


# ---------------------------------------------------------------------------
# real shared-engine integration with stub shared steps
# ---------------------------------------------------------------------------
class MemoryStore:
    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}

    async def put(self, task_id: str, step: int, blob: bytes) -> str:
        uri = f"memory://checkpoints/{task_id}/{step}"
        self.blobs[uri] = blob
        return uri

    async def get(self, uri: str) -> bytes:
        return self.blobs[uri]


class ArtifactSink:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bytes]] = []

    async def put(self, name: str, data: bytes) -> str:
        self.calls.append((name, data))
        return f"memory://artifacts/{name}"


class SharedStepStub:
    """Deterministic stand-in for the 12 shared step handlers."""

    def __init__(self, name: str) -> None:
        self.name = name

    async def execute(self, step: StepDef, ctx: WorkflowContext) -> StepResult:
        bundle = sample_bundle()
        task_id = str(getattr(ctx.task, "id", ""))
        bundle.update(BUNDLE_OVERRIDES.get(task_id.removeprefix("task-"), {}))
        outputs: dict[str, Any] = {}
        artifacts: dict[str, str] = {}
        if step.type is StepType.FETCH_CONTEXT:
            outputs = {name: bundle.get(name, bundle) for name in step.outputs}
        elif step.type is StepType.NOTIFY:
            outputs = {}
        elif step.type is StepType.APPROVAL_GATE:
            outputs = {name: {"state": "approved"} for name in step.outputs}
        else:
            mapping = {
                "pfmea.json": bundle["pfmea"],
                "cp.json": bundle["cp"],
                "wi.json": bundle["wi"],
                "normalized.json": bundle["reports"],
                "aggregates.json": bundle["stats"],
                "dq_samples.json": bundle["samples"],
                "link_stats.json": bundle["stats"],
                "raw_diff.bin": bundle["map_diff"],
            }
            for name in step.outputs:
                ref = await emit(ctx, name, mapping.get(name, {"step": self.name}))
                outputs[name] = ref.uri
                artifacts[name] = ref.uri
        return StepResult.ok(outputs=outputs, artifacts=artifacts)


SHARED_STEP_NAMES = (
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
)


def make_task(wf: WorkflowDef, params: dict[str, Any]) -> Task:
    now = datetime(2026, 11, 22, 21, 0, tzinfo=UTC)
    return Task(
        id=f"task-{wf.id}",
        tenant_id="tenant-mfg",
        owner_uid="u-mfg",
        task_type=wf.task_type,
        title=wf.title,
        params=params,
        created_at=now,
        updated_at=now,
    )


@pytest.fixture(scope="module")
def handlers():
    return build_handlers()


@pytest.fixture(scope="module")
def registry(handlers):
    return WorkflowRegistry.load_dir(WORKFLOW_DIR, handlers)


# ---------------------------------------------------------------------------
# registry + numbering self checks
# ---------------------------------------------------------------------------
def test_all_69_workflows_load(registry: WorkflowRegistry) -> None:
    assert list(registry.ids()) == EXPECTED_IDS
    assert len(registry.workflows) == 69


def test_every_workflow_has_story_specific_metadata(registry: WorkflowRegistry) -> None:
    for wf in registry.workflows:
        assert wf.domain_cell in {"rnd", "mfg", "corp", "semi", "oversea"}
        assert wf.priority in {"P0", "P1", "P2"}
        assert wf.clearance in {"L1", "L2", "L3", "L4"}
        assert wf.window
        assert wf.checkpoint.startswith("step-level")
        assert wf.notification["events"]
        assert wf.distribution


def test_task_type_distribution_matches_spec(registry: WorkflowRegistry) -> None:
    counts = Counter(wf.task_type.value for wf in registry.workflows)
    assert counts == Counter({"data": 27, "review": 26, "doc": 14, "code_eval": 1, "code_dev": 1})


def test_clearance_and_cell_distribution_matches_spec(registry: WorkflowRegistry) -> None:
    clearance = Counter(wf.clearance for wf in registry.workflows)
    assert clearance == Counter({"L3": 42, "L2": 15, "L4": 11, "L1": 1})
    cells = Counter(wf.domain_cell for wf in registry.workflows)
    assert cells == Counter({"rnd": 29, "mfg": 21, "corp": 17, "semi": 2})


def test_dag_is_acyclic_and_dependencies_known(registry: WorkflowRegistry) -> None:
    for wf in registry.workflows:
        order = topological_order(wf.steps)
        assert len(order) == len(wf.steps)
        ids = {step.id for step in wf.steps}
        for step in wf.steps:
            assert set(step.depends_on) <= ids


def test_every_domain_step_resolves_to_a_handler(registry: WorkflowRegistry) -> None:
    for wf in registry.workflows:
        domain_steps = [step for step in wf.steps if step.type is StepType.DOMAIN]
        assert domain_steps, f"{wf.id} has no domain step"
        for step in domain_steps:
            assert step.uses in DOMAIN_HANDLERS


def test_shared_steps_use_framework_step_types(registry: WorkflowRegistry) -> None:
    for wf in registry.workflows:
        for step in wf.steps:
            assert isinstance(step.type, StepType)
            if step.type is not StepType.DOMAIN:
                assert step.uses in (None, step.type.value)


def test_l4_workflows_are_console_only(registry: WorkflowRegistry) -> None:
    for wf in registry.workflows:
        if wf.clearance == "L4":
            assert {target.kind for target in wf.distribution} == {"console"}
        for target in wf.distribution:
            if target.kind == "file_sync":
                assert target.path_prefix and target.path_prefix.startswith("u/")


def test_handler_us_coverage_union_is_69() -> None:
    assert US_COVERAGE == EXPECTED_SET
    assert set(HANDLER_US) == set(DOMAIN_HANDLERS)


def test_each_story_domain_step_is_mapped_to_that_story(registry: WorkflowRegistry) -> None:
    for wf in registry.workflows:
        mapped = {
            us
            for step in wf.steps
            if step.type is StepType.DOMAIN
            for us in HANDLER_US[step.uses]
        }
        assert wf.id in mapped, f"{wf.id} has no handler mapping"


def test_params_schema_is_valid_and_pins_domain_cell(registry: WorkflowRegistry) -> None:
    for wf in registry.workflows:
        Draft202012Validator.check_schema(wf.params_schema)
        props = wf.params_schema["properties"]
        assert wf.domain_cell in props["domain_cell"]["enum"]
        for required in wf.params_schema["required"]:
            assert required in props


def test_registry_validates_sample_params_for_every_story(registry: WorkflowRegistry) -> None:
    for wf in registry.workflows:
        registry.validate_params(wf.id, sample_params(wf))


def test_shared_runtime_registry_loads_all_mfg_definitions(tmp_path, registry: WorkflowRegistry) -> None:
    """The runtime registry used by the runner accepts our 69 YAML files."""

    import shutil

    from tidal_runtime.workflow_registry import WorkflowRegistry as RuntimeRegistry

    mfg_dir = tmp_path / "mfg"
    mfg_dir.mkdir()
    for path in WORKFLOW_DIR.glob("*.yaml"):
        shutil.copy(path, mfg_dir / path.name)
    runtime = RuntimeRegistry.load(tmp_path, domain_handlers=DOMAIN_HANDLERS)
    assert len(runtime) == 69
    assert runtime.ids == tuple(EXPECTED_IDS)
    wf = runtime.get("US-301")
    assert wf.step_map["s2"].handler_name == "misra_check_patch"
    runtime.validate_submission("US-301", sample_params(registry.get("US-301")))


def test_registry_rejects_missing_required_param(registry: WorkflowRegistry) -> None:
    params = sample_params(registry.get("US-301"))
    params.pop("project_space")
    with pytest.raises(TidalValidationError):
        registry.validate_params("US-301", params)


def test_registry_rejects_wrong_domain_cell(registry: WorkflowRegistry) -> None:
    params = sample_params(registry.get("US-301"))
    params["domain_cell"] = "corp"
    with pytest.raises(TidalValidationError):
        registry.validate_params("US-301", params)


def test_registry_rejects_bad_branch_cardinality(registry: WorkflowRegistry) -> None:
    params = sample_params(registry.get("US-301"))
    params["branches"] = ["only-one"]
    with pytest.raises(TidalValidationError):
        registry.validate_params("US-301", params)


def test_registry_rejects_cyclic_definition(handlers) -> None:
    wf = WorkflowRegistry.load_dir(WORKFLOW_DIR, handlers).get("US-301")
    steps = list(wf.steps)
    steps[0] = steps[0].model_copy(update={"depends_on": ["s5"]})
    broken = wf.model_copy(update={"steps": steps})
    with pytest.raises(ValueError, match="cycle"):
        WorkflowRegistry([broken], handlers)


def test_registry_rejects_unknown_handler(handlers) -> None:
    wf = WorkflowRegistry.load_dir(WORKFLOW_DIR, handlers).get("US-301")
    steps = list(wf.steps)
    target = next(index for index, step in enumerate(steps) if step.type is StepType.DOMAIN)
    steps[target] = steps[target].model_copy(update={"uses": "no_such_handler"})
    broken = wf.model_copy(update={"steps": steps})
    with pytest.raises(ValueError, match="unknown handler"):
        WorkflowRegistry([broken], handlers)


def test_registry_rejects_invalid_json_schema(handlers) -> None:
    wf = WorkflowRegistry.load_dir(WORKFLOW_DIR, handlers).get("US-301")
    broken = wf.model_copy(update={"params_schema": {"type": "not-a-type"}})
    with pytest.raises(ValueError, match="invalid params_schema"):
        WorkflowRegistry([broken], handlers)


def test_registry_rejects_l4_export(handlers) -> None:
    wf = WorkflowRegistry.load_dir(WORKFLOW_DIR, handlers).get("US-315")
    target = DistributionTarget(kind="file_sync", path_prefix="u/x")
    broken = wf.model_copy(update={"distribution": [target]})
    with pytest.raises(ValueError, match="L4"):
        WorkflowRegistry([broken], handlers)


def test_registry_rejects_duplicate_workflow(handlers) -> None:
    wf = WorkflowRegistry.load_dir(WORKFLOW_DIR, handlers).get("US-301")
    with pytest.raises(ValueError, match="duplicate"):
        WorkflowRegistry([wf, wf], handlers)


def test_registry_rejects_domain_step_without_uses() -> None:
    with pytest.raises(ValueError, match="require uses"):
        StepDef(id="x", type=StepType.DOMAIN, inputs={}, outputs=[])


# ---------------------------------------------------------------------------
# per-story fake end-to-end execution (69 tests)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("workflow_id", EXPECTED_IDS)
def test_story_end_to_end(registry: WorkflowRegistry, handlers, workflow_id: str) -> None:
    wf = registry.get(workflow_id)
    engine = FakeEngine(handlers)
    states, results, ctx = asyncio.run(engine.run(wf, sample_params(wf)))
    assert set(states.values()) == {"done"}
    assert len(states) == len(wf.steps)
    domain_names = [step.uses for step in wf.steps if step.type is StepType.DOMAIN]
    assert domain_names
    assert set(domain_names) <= set(engine.executed)
    assert ctx.artifacts.put_calls, f"{workflow_id} produced no artifacts"
    for name, payload in ctx.artifacts.put_calls:
        assert isinstance(name, str) and name
        assert isinstance(payload, bytes) and payload
    # every story ends in notify or approval gate as declared by the spec
    last_types = {step.type for step in wf.steps if not any(step.id in s.depends_on for s in wf.steps)}
    assert last_types <= {StepType.NOTIFY, StepType.APPROVAL_GATE}
    assert results[registry.topological_order(workflow_id)[-1]].status == "succeeded"


def test_one_domain_handler_maps_each_story(registry: WorkflowRegistry) -> None:
    for wf in registry.workflows:
        handlers_used = [step.uses for step in wf.steps if step.type is StepType.DOMAIN]
        covered = {us for name in handlers_used for us in HANDLER_US[name]}
        assert wf.id in covered, f"{wf.id} not covered by {handlers_used}"


@pytest.mark.parametrize("workflow_id", EXPECTED_IDS)
def test_story_runs_on_real_shared_engine(
    registry: WorkflowRegistry, handlers, workflow_id: str
) -> None:
    """Integration: shared WorkflowEngine + real 大型科技制造企业 handler + stub shared steps."""

    wf = registry.get(workflow_id)
    task = make_task(wf, sample_params(wf))
    sink = ArtifactSink()
    ctx = WorkflowContext(
        task=task,
        params=task.params,
        artifacts=sink,
        log=logging.getLogger("test.mfg.engine"),
    )
    engine_handlers = {name: SharedStepStub(name) for name in SHARED_STEP_NAMES}
    engine_handlers.update(handlers)
    engine = WorkflowEngine(engine_handlers, MemoryStore(), max_parallel=1)
    run = asyncio.run(engine.run(wf, task, ctx))
    assert run.is_complete
    assert set(run.step_states.values()) == {"done"}
    assert sink.calls, f"{workflow_id} produced no artifacts on the shared engine"