"""Deterministic review rules (SQL / SAST / incident / contract)."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from tidal_runtime.handlers.common import stable_id, truncate

SEVERITY_ORDER = {"blocker": 0, "critical": 1, "major": 2, "minor": 3}


def _finding(
    rule: str, severity: str, message: str, evidence: str, sources: list[str]
) -> dict[str, Any]:
    return {
        "id": stable_id(rule, evidence),
        "rule": rule,
        "severity": severity,
        "message": message,
        "evidence": truncate(evidence, 200),
        "sources": sources,
    }


def sql_findings(texts: list[str], sources: list[str]) -> list[dict[str, Any]]:
    joined = "\n".join(texts)
    upper = joined.upper()
    findings: list[dict[str, Any]] = []
    if re.search(r"SELECT\s+\*", upper):
        findings.append(
            _finding("sql.select_star", "major", "SELECT * 读取全部列", "SELECT *", sources)
        )
    if "CROSS JOIN" in upper:
        findings.append(
            _finding("sql.cross_join", "major", "CROSS JOIN 存在基数爆炸风险", "CROSS JOIN", sources)
        )
    for keyword in ("UPDATE", "DELETE", "DROP", "INSERT", "TRUNCATE"):
        if re.search(rf"\b{keyword}\b", upper):
            findings.append(
                _finding(
                    f"sql.write_{keyword.lower()}",
                    "blocker",
                    f"只读审查中检测到写操作 {keyword}",
                    keyword,
                    sources,
                )
            )
    if "SELECT" in upper and "WHERE" not in upper:
        findings.append(
            _finding(
                "sql.missing_filter",
                "major",
                "查询缺少 WHERE 过滤条件",
                "SELECT without WHERE",
                sources,
            )
        )
    return findings


def sast_findings(texts: list[str], sources: list[str]) -> list[dict[str, Any]]:
    severity_map = {
        "blocker": "blocker",
        "critical": "critical",
        "high": "critical",
        "major": "major",
        "medium": "major",
        "minor": "minor",
        "low": "minor",
    }
    findings: list[dict[str, Any]] = []
    for line in "\n".join(texts).splitlines():
        lowered = line.lower()
        for marker, severity in severity_map.items():
            if marker in lowered:
                findings.append(
                    _finding(
                        f"sast.{marker}",
                        severity,
                        "静态扫描发现需 triage 的问题",
                        line.strip(),
                        sources,
                    )
                )
                break
    return findings


def incident_findings(
    texts: list[str], sources: list[str], max_candidates: int = 10
) -> list[dict[str, Any]]:
    counter: Counter[str] = Counter()
    samples: dict[str, str] = {}
    for line in "\n".join(texts).splitlines():
        lowered = line.lower()
        if "error" not in lowered and "exception" not in lowered and "fail" not in lowered:
            continue
        signature = re.sub(r"\d+", "#", line.strip().lower())[:80]
        if not signature:
            continue
        counter[signature] += 1
        samples.setdefault(signature, line.strip())
    findings: list[dict[str, Any]] = []
    for rank, (signature, count) in enumerate(counter.most_common(max_candidates), 1):
        findings.append(
            _finding(
                "incident.signature",
                "critical" if rank == 1 else "major",
                f"候选根因 #{rank}（出现 {count} 次）",
                samples[signature],
                sources,
            )
        )
    return findings


def contract_findings(texts: list[str], sources: list[str]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    joined = "\n".join(texts)
    for line in joined.splitlines():
        lowered = line.lower()
        if "removed required" in lowered or "breaking" in lowered:
            findings.append(
                _finding("contract.breaking", "critical", "检测到破坏性接口变更", line.strip(), sources)
            )
    return findings


def sort_findings(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        findings,
        key=lambda item: (SEVERITY_ORDER.get(item["severity"], 9), item["rule"]),
    )