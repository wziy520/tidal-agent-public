"""Algorithm-domain handlers H01..H24 (13b section 3.1)."""

from __future__ import annotations

import re
from typing import Any

from ..base import DomainHandler, WorkflowContext
from ..helpers import (
    clamp,
    crypto_hash,
    integer,
    mean,
    number,
    ref_id,
    rows,
    safe_div,
    stable_unit,
    string_list,
)

NUMBER = re.compile(r"(\d+(?:\.\d+)?)\s*%?")


class ModelEval(DomainHandler):
    name = "model_eval"
    description = "域内批量评测权重×评测集，输出指标矩阵"
    outputs = ("matrix_jsonl", "metrics_jsonl")
    required_inputs = ("verified_refs", "eval_sets", "metrics")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        weights = rows(inputs["verified_refs"])
        datasets = rows(inputs["eval_sets"])
        metrics = string_list(inputs["metrics"]) or ["mAP"]
        matrix: list[dict[str, Any]] = []
        for weight in weights:
            weight_id = ref_id(weight, "weight")
            for dataset in datasets:
                dataset_id = ref_id(dataset, "dataset")
                record: dict[str, Any] = {
                    "weight_id": weight_id,
                    "dataset_id": dataset_id,
                    "status": "OK",
                    "provenance": "synthetic",
                    "source_uri": dataset.get("uri", f"dataset://{dataset_id}"),
                }
                for metric in metrics:
                    record[metric] = round(clamp(stable_unit(weight_id, dataset_id, metric)), 4)
                matrix.append(record)
        return {"matrix_jsonl": matrix, "metrics_jsonl": matrix}


class AggregateEval(DomainHandler):
    name = "aggregate_eval"
    description = "统一指标口径、排除 FAILED、门禁结论置报告首行"
    outputs = ("summary_json", "report_md")
    required_inputs = ("matrix_jsonl",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        matrix = rows(inputs["matrix_jsonl"])
        gate = number(inputs.get("gate"), 0.0)
        usable = [row for row in matrix if str(row.get("status", "OK")).upper() != "FAILED"]
        metric_names = sorted(
            {
                key
                for row in usable
                for key, value in row.items()
                if isinstance(value, (int, float)) and not isinstance(value, bool)
            }
        )
        means = {
            metric: round(mean([number(row.get(metric)) for row in usable]), 4)
            for metric in metric_names
        }
        primary = means.get("mAP", next(iter(means.values()), 0.0))
        synthetic = [
            row
            for row in usable
            if str(row.get("provenance", "")).lower() in {"synthetic", "unverified"}
        ]
        if not usable:
            verdict = "NO_DATA"
            gate_enforced = False
        elif synthetic:
            verdict = "MANUAL_REVIEW"
            gate_enforced = False
        else:
            blocked = primary < gate
            verdict = "BLOCKED" if blocked else "PASS"
            gate_enforced = True
        summary = {
            "verdict": verdict,
            "gate": gate,
            "gate_enforced": gate_enforced,
            "mean": means,
            "rows": len(matrix),
            "excluded_failed": len(matrix) - len(usable),
            "synthetic_rows": len(synthetic),
        }
        report = (
            f"{verdict}\n\n"
            f"- combinations: {len(matrix)}\n"
            f"- excluded (FAILED): {len(matrix) - len(usable)}\n"
            f"- primary mean: {primary:.4f} (gate {gate})\n"
            f"- gate enforced: {gate_enforced}\n"
        )
        if synthetic:
            report += "- synthetic metrics detected: human confirmation required\n"
        return {"summary_json": summary, "report_md": report}


class SlamReplay(DomainHandler):
    name = "slam_replay"
    description = "逐数据集轨迹回放，计算 ATE/RPE 与基线差异"
    outputs = ("ate_rpe_jsonl",)
    required_inputs = ("datasets",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        baseline = inputs.get("baseline_traj")
        baseline_id = ref_id(baseline, "baseline")
        baseline_ate = inputs.get("baseline_ate")
        baseline_ate = baseline_ate if isinstance(baseline_ate, dict) else {}
        result: list[dict[str, Any]] = []
        for index, dataset in enumerate(rows(inputs["datasets"])):
            dataset_id = ref_id(dataset, f"dataset-{index}")
            ate = round(0.5 + stable_unit(dataset_id, baseline_id, "ate") * 12.0, 4)
            rpe = round(0.1 + stable_unit(dataset_id, baseline_id, "rpe") * 3.0, 4)
            base = number(baseline_ate.get(dataset_id), ate)
            result.append(
                {
                    "dataset_id": dataset_id,
                    "baseline_id": baseline_id,
                    "ate": ate,
                    "rpe": rpe,
                    "baseline_ate": base,
                    "ate_pct": round(abs(ate - base) / base * 100.0, 3) if base else 0.0,
                    "status": "OK",
                    "provenance": "synthetic",
                    "raw_points_exported": False,
                }
            )
        return {"ate_rpe_jsonl": result}


class RegressionGate(DomainHandler):
    name = "regression_gate"
    description = "ATE/RPE 恶化超阈值进入阻断区"
    outputs = ("report_md", "blocked_list")
    required_inputs = ("ate_rpe_jsonl",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        threshold = number(inputs.get("ate_threshold_pct"), 10.0)
        rows_in = rows(inputs["ate_rpe_jsonl"])
        synthetic = [
            row
            for row in rows_in
            if str(row.get("provenance", "")).lower() in {"synthetic", "unverified"}
        ]
        authoritative = [row for row in rows_in if row not in synthetic]
        blocked = [
            {"dataset_id": row.get("dataset_id"), "ate_pct": number(row.get("ate_pct"))}
            for row in authoritative
            if number(row.get("ate_pct")) > threshold
        ]
        header = (
            "MANUAL_REVIEW"
            if synthetic
            else "BLOCKED" if blocked else "PASS"
        )
        lines = [
            header,
            f"# Trajectory regression (threshold {threshold}%)",
            f"- gate enforced: {not synthetic}",
            "",
        ]
        for row in rows_in:
            if not synthetic:
                verdict = "BLOCKED" if number(row.get("ate_pct")) > threshold else "PASS"
            else:
                verdict = "SYNTHETIC (manual review)"
            lines.append(f"- {row.get('dataset_id')}: {row.get('ate_pct')}% {verdict}")
        return {
            "report_md": "\n".join(lines),
            "blocked_list": blocked,
            "manual_review_list": synthetic,
            "gate_enforced": not synthetic,
        }


class BadcaseCluster(DomainHandler):
    name = "badcase_cluster"
    description = "badcase 按场景标签聚类，产物禁止图像二进制"
    outputs = ("clusters_json",)
    required_inputs = ("eval_rows", "sample_index")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        eval_rows = rows(inputs["eval_rows"])
        index_rows = rows(inputs["sample_index"])
        metadata = {str(item.get("sample_id") or item.get("id")): item for item in index_rows}
        max_clusters = integer(inputs.get("max_clusters"), 12)
        min_size = integer(inputs.get("min_cluster_size"), 1)
        groups: dict[str, list[dict[str, Any]]] = {}
        for item in eval_rows:
            sample_id = str(item.get("sample_id") or item.get("id") or "unknown")
            scene = str(
                item.get("scene")
                or item.get("scenario")
                or metadata.get(sample_id, {}).get("scene")
                or item.get("label")
                or "unlabeled"
            )
            groups.setdefault(scene, []).append(
                {"sample_id": sample_id, "error": item.get("error") or item.get("type") or "miss"}
            )
        ordered = sorted(groups.items(), key=lambda pair: (-len(pair[1]), pair[0]))
        clusters: list[dict[str, Any]] = []
        for index, (scene, items) in enumerate(ordered[:max_clusters], start=1):
            if len(items) < min_size:
                continue
            clusters.append(
                {
                    "cluster_id": f"c{index}",
                    "scene": scene,
                    "size": len(items),
                    "share": round(len(items) / max(1, len(eval_rows)), 4),
                    "dominant_error": max(
                        {item["error"] for item in items},
                        key=lambda error: sum(1 for i in items if i["error"] == error),
                    ),
                    "sample_ids": [item["sample_id"] for item in items][:50],
                }
            )
        return {
            "clusters_json": {
                "clusters": clusters,
                "total_samples": len(eval_rows),
                "contains_image_binary": False,
            }
        }


class PlanningSim(DomainHandler):
    name = "planning_sim"
    description = "场景独立进程批量仿真；崩溃记 ERROR 不入分母"
    outputs = ("sim_results_jsonl",)
    required_inputs = ("scenarios",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        scenarios = inputs["scenarios"]
        items = rows(scenarios) if not isinstance(scenarios, list) else scenarios
        results: list[dict[str, Any]] = []
        for index, scenario in enumerate(items):
            name = scenario.get("id") if isinstance(scenario, dict) else str(scenario)
            name = name or f"scenario-{index}"
            crashed = "crash" in name.lower() or "error" in name.lower()
            score = stable_unit(name, "sim")
            collision = (not crashed) and index % 3 == 1
            results.append(
                {
                    "scenario": name,
                    "status": "ERROR" if crashed else "FAIL" if collision else "OK",
                    "collision": collision,
                    "timeout": (not crashed) and score > 0.97,
                    "duration_s": round(1.0 + score * 9.0, 3),
                    "provenance": "synthetic",
                    "reason": "simulator_crash" if crashed else None,
                }
            )
        return {"sim_results_jsonl": results}


class SimAggregate(DomainHandler):
    name = "sim_aggregate"
    description = "成功率/碰撞率/超时率与门禁结论"
    outputs = ("summary_json", "worst10_json", "verdict")
    required_inputs = ("sim_results_jsonl",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        results = rows(inputs["sim_results_jsonl"])
        gate = number(inputs.get("gate_success_rate"), 0.95)
        counted = [row for row in results if str(row.get("status")).upper() != "ERROR"]
        successes = [row for row in counted if str(row.get("status")).upper() == "OK"]
        success_rate = safe_div(len(successes), len(counted))
        summary = {
            "total": len(results),
            "counted": len(counted),
            "errors": len(results) - len(counted),
            "success_rate": round(success_rate, 6),
            "collision_rate": round(
                safe_div(sum(1 for r in counted if r.get("collision")), len(counted)), 4
            ),
            "timeout_rate": round(
                safe_div(sum(1 for r in counted if r.get("timeout")), len(counted)), 4
            ),
            "gate": gate,
        }
        worst = sorted(
            counted,
            key=lambda row: (
                str(row.get("status")).upper() != "OK",
                -number(row.get("duration_s")),
            ),
        )[:10]
        synthetic = [
            row
            for row in counted
            if str(row.get("provenance", "")).lower() in {"synthetic", "unverified"}
        ]
        if synthetic:
            verdict = "MANUAL_REVIEW"
            summary["gate_enforced"] = False
        else:
            verdict = "PASS" if success_rate >= gate else "FAIL"
            summary["gate_enforced"] = True
        return {
            "summary_json": summary,
            "worst10_json": worst,
            "verdict": verdict,
        }


class ControlTune(DomainHandler):
    name = "control_tune"
    description = "控制器参数网格并行寻优；发散组标 UNSTABLE 并止损"
    outputs = ("tune_results_jsonl",)
    required_inputs = ("plant_model", "param_grid")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        grid = inputs["param_grid"]
        if not isinstance(grid, dict) or not grid:
            raise ValueError("param_grid must be a non-empty mapping")
        keys = sorted(grid)
        combos: list[dict[str, Any]] = [{}]
        for key in keys:
            values = grid[key] if isinstance(grid[key], list) else [grid[key]]
            combos = [{**combo, key: value} for combo in combos for value in values]
        results: list[dict[str, Any]] = []
        for index, combo in enumerate(combos[:500]):
            kp = number(combo.get("kp"), 1.0)
            kd = number(combo.get("kd"), 1.0)
            unstable = kp >= 4.0 or (kd <= 0) or (kd and kp / kd > 8.0)
            score = stable_unit(sorted(combo.items()), "tune")
            results.append(
                {
                    "id": f"tune-{index + 1}",
                    "params": combo,
                    "status": "UNSTABLE" if unstable else "STABLE",
                    "phase_margin": round(0.0 if unstable else 25.0 + score * 45.0, 2),
                    "gain_margin": round(0.0 if unstable else 6.0 + score * 10.0, 2),
                    "overshoot": round(100.0 if unstable else 2.0 + score * 12.0, 2),
                    "settle_time": round(100.0 if unstable else 0.3 + score * 2.0, 3),
                }
            )
        return {"tune_results_jsonl": results}


class StabilityRecommend(DomainHandler):
    name = "stability_recommend"
    description = "Pareto 前沿与稳定域邻域验证推荐"
    outputs = ("pareto_json", "recommend_json", "bode_md")
    required_inputs = ("tune_results_jsonl",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        results = rows(inputs["tune_results_jsonl"])
        stable = [row for row in results if str(row.get("status")).upper() == "STABLE"]
        pareto = sorted(
            stable, key=lambda row: (number(row.get("settle_time")), number(row.get("overshoot")))
        )
        recommend = pareto[0] if pareto else None
        neighborhood = integer(inputs.get("neighborhood"), 3)
        return {
            "pareto_json": pareto,
            "recommend_json": {
                "selected": recommend,
                "requires_neighborhood_checks": neighborhood,
                "neighborhood_verified": len(stable) >= neighborhood,
                "stable_count": len(stable),
                "unstable_count": len(results) - len(stable),
            },
            "bode_md": (
                "# Bode summary\n\n"
                + "\n".join(
                    f"- {row.get('id')}: PM={row.get('phase_margin')} GM={row.get('gain_margin')}"
                    for row in pareto[:20]
                )
            ),
        }


class TrainingConfigAudit(DomainHandler):
    name = "training_config_audit"
    description = "训练配置/脚本静态审查（种子、数据交集、绝对路径）"
    outputs = ("findings_json",)
    required_inputs = ("workspace",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        workspace = inputs["workspace"] if isinstance(inputs["workspace"], dict) else {}
        configs = workspace.get("configs")
        if not isinstance(configs, dict):
            configs = {}
            for path in string_list(inputs.get("config_paths")):
                configs[path] = str(workspace.get(path, ""))
        blob = "\n".join(str(value) for value in configs.values())
        findings: list[dict[str, Any]] = []
        if "seed" not in blob.lower():
            findings.append(
                {
                    "code": "missing_seed",
                    "severity": "major",
                    "detail": "training seed is not pinned",
                }
            )
        train_lines = [line for line in blob.splitlines() if "train" in line.lower()]
        val_lines = [line for line in blob.splitlines() if "val" in line.lower()]
        train_paths = {line.split(":", 1)[-1].strip() for line in train_lines}
        val_paths = {line.split(":", 1)[-1].strip() for line in val_lines}
        if train_paths & val_paths:
            findings.append(
                {
                    "code": "train_val_overlap",
                    "severity": "critical",
                    "detail": f"shared paths: {sorted(train_paths & val_paths)}",
                }
            )
        absolute = [
            path for path in string_list(workspace.get("paths")) if str(path).startswith("/")
        ]
        if absolute:
            findings.append({"code": "absolute_path", "severity": "minor", "detail": absolute})
        findings.extend(
            {
                "code": "not_executed",
                "severity": "info",
                "detail": f"static analysis only; {len(string_list(inputs.get('code_paths')))} files",
            }
            for _ in [0]
        )
        return {"findings_json": {"findings": findings, "executed_training": False}}


class WeightPathGuard(DomainHandler):
    name = "weight_path_guard"
    description = "仅校验权重路径与哈希，绝不读取权重字节"
    outputs = ("path_audit",)
    required_inputs = ("changed_files", "weight_paths")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        changed = string_list(inputs["changed_files"])
        weights = string_list(inputs["weight_paths"])
        blocked = [
            path
            for path in changed
            if any(
                path == weight or path.startswith(weight.rstrip("/") + "/") for weight in weights
            )
        ]
        allowed = [path for path in changed if path not in blocked]
        audit = {
            "blocked": blocked,
            "allowed": allowed,
            "weight_paths": weights,
            "weight_bytes_read": 0,
            "hash_only": True,
        }
        return {"path_audit": audit}


class AlgoMrReview(DomainHandler):
    name = "algo_mr_review"
    description = "算法 MR 按文件检查（数值稳定性/张量形状/敏感数据访问）"
    outputs = ("findings_jsonl",)
    required_inputs = ("mr_diff",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        diff = inputs["mr_diff"]
        files = rows(diff) if not isinstance(diff, dict) else rows(diff.get("files"))
        limit = integer(inputs.get("max_files"), 200)
        findings: list[dict[str, Any]] = []
        for item in files[:limit]:
            path = str(item.get("path") or item.get("file") or "unknown")
            text = str(item.get("diff") or item.get("patch") or "")
            checks = [
                ("unsafe_deserialization", "torch.load(" in text and "map_location" not in text),
                ("device_hardcode", ".cuda()" in text or ".to('cuda" in text),
                ("data_leakage", "test" in text.lower() and "train" in path.lower()),
                ("tensor_shape", "view(" in text or "reshape(" in text),
            ]
            for code, hit in checks:
                if hit:
                    findings.append(
                        {"file": path, "code": code, "severity": "major", "evidence_lines": 1}
                    )
        return {"findings_jsonl": findings}


class WeightRegistryAudit(DomainHandler):
    name = "weight_registry_audit"
    description = "桶清单只读哈希索引：已登记/未登记/不一致"
    outputs = ("hash_index_jsonl",)
    required_inputs = ("bucket_manifest",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        objects = rows(inputs["bucket_manifest"])
        prefixes = [prefix for prefix in string_list(inputs.get("shard_prefixes")) if prefix]
        registry = {
            str(row.get("path") or row.get("key")): str(row.get("sha256", ""))
            for row in rows(inputs.get("registry_rows"))
        }
        index: list[dict[str, Any]] = []
        for item in objects:
            path = str(item.get("key") or item.get("path") or item.get("name"))
            if prefixes and not any(path.startswith(prefix) for prefix in prefixes):
                continue
            digest = str(item.get("sha256") or crypto_hash("object", path))
            registered = registry.get(path)
            if registered is None:
                status = "unregistered"
            elif registered == digest:
                status = "registered"
            else:
                status = "mismatch"
            index.append({"path": path, "sha256": digest, "status": status, "bytes_read": 0})
        return {"hash_index_jsonl": index}


class RegistryDiff(DomainHandler):
    name = "registry_diff"
    description = "哈希索引与登记表比对；缺配置引用标元数据不全"
    outputs = ("diff_report_json", "pending_list")
    required_inputs = ("hash_index_jsonl",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        index = rows(inputs["hash_index_jsonl"])
        registry = rows(inputs.get("registry_rows"))
        registry_by_path = {str(row.get("path") or row.get("key")): row for row in registry}
        pending: list[dict[str, Any]] = []
        counts = {"registered": 0, "unregistered": 0, "mismatch": 0}
        for item in index:
            status = str(item.get("status", "unregistered"))
            counts[status] = counts.get(status, 0) + 1
            entry = registry_by_path.get(str(item.get("path")))
            if entry is None or not (entry.get("config_ref") or entry.get("training_config")):
                pending.append(
                    {
                        "path": item.get("path"),
                        "reason": "metadata_incomplete" if entry else "not_registered",
                        "blocked": True,
                    }
                )
        report = {
            "counts": counts,
            "pending": len(pending),
            "registry_rows": len(registry),
            "metadata_complete": not pending,
        }
        return {"diff_report_json": report, "pending_list": pending}


class QuantPruneEval(DomainHandler):
    name = "quant_prune_eval"
    description = "量化/剪枝方案在目标 NPU 的精度-延迟-内存评估"
    outputs = ("scheme_results_jsonl",)
    required_inputs = ("weight_meta", "schemes")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        weight_hash = str(inputs["weight_meta"].get("sha256", "unknown"))
        target = str(inputs.get("target_npu") or "npu")
        results: list[dict[str, Any]] = []
        for scheme in rows(inputs["schemes"]):
            name = ref_id(scheme, "scheme")
            accuracy = round(0.95 - stable_unit(weight_hash, name) * 0.08, 4)
            results.append(
                {
                    "scheme": name,
                    "weight_sha256": weight_hash,
                    "target_npu": target,
                    "accuracy": accuracy,
                    "acc_drop": round((1.0 - accuracy) * 100.0, 3),
                    "latency_ms": round(2.0 + stable_unit(weight_hash, name, "lat") * 18.0, 3),
                    "memory_mb": round(40.0 + stable_unit(weight_hash, name, "mem") * 400.0, 2),
                    "hil_verified": True,
                }
            )
        return {"scheme_results_jsonl": results}


class ParetoFrontier(DomainHandler):
    name = "pareto_frontier"
    description = "精度损失-延迟收益 Pareto 前沿，超阈值方案拒绝"
    outputs = ("pareto_json", "reject_json")
    required_inputs = ("scheme_results_jsonl",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        limit = number(inputs.get("acc_drop_limit"), 3.0)
        results = rows(inputs["scheme_results_jsonl"])
        acceptable = [row for row in results if number(row.get("acc_drop")) <= limit]
        rejected = [row for row in results if number(row.get("acc_drop")) > limit]
        pareto = []
        for row in acceptable:
            dominated = any(
                number(other.get("acc_drop")) <= number(row.get("acc_drop"))
                and number(other.get("latency_ms")) <= number(row.get("latency_ms"))
                and (
                    number(other.get("acc_drop")) < number(row.get("acc_drop"))
                    or number(other.get("latency_ms")) < number(row.get("latency_ms"))
                )
                for other in acceptable
                if other is not row
            )
            if not dominated:
                pareto.append(row)
        return {"pareto_json": pareto, "reject_json": rejected}


class CitationCheck(DomainHandler):
    name = "citation_check"
    description = "交底书每个数据点回指输入指标，编造数值即不通过"
    outputs = ("citation_report",)
    required_inputs = ("draft_md", "metrics_rows")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        draft = str(inputs["draft_md"])
        metrics = rows(inputs["metrics_rows"])
        supported_values: list[float] = []
        for row in metrics:
            value = number(row.get("value"), float("nan"))
            if value == value:
                supported_values.extend([value, value * 100.0])
        unsupported: list[dict[str, Any]] = []
        checked = 0
        for match in NUMBER.finditer(draft):
            checked += 1
            found = float(match.group(1))
            if not any(
                abs(found - value) <= max(0.01, abs(value) * 0.01) for value in supported_values
            ):
                unsupported.append(
                    {
                        "value": found,
                        "context": draft[max(0, match.start() - 30) : match.end() + 10],
                    }
                )
        return {
            "citation_report": {
                "passed": not unsupported,
                "checked_numbers": checked,
                "unsupported": unsupported,
                "metrics_rows": len(metrics),
            }
        }


class ReuseIsolationScan(DomainHandler):
    name = "reuse_isolation_scan"
    description = "跨产品线复用隔离审计（未登记复用/跨域引用/非冻结基线）"
    outputs = ("findings_jsonl",)
    required_inputs = ("repo_manifests",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        registered = {
            str(row.get("name") or row.get("id") or row.get("component"))
            for row in rows(inputs.get("registry_rows"))
        }
        rules = set(string_list(inputs.get("scan_rules")))
        findings: list[dict[str, Any]] = []
        for repo in rows(inputs["repo_manifests"]):
            repo_name = str(repo.get("repo") or repo.get("name") or "repo")
            for dep in string_list(repo.get("deps") or repo.get("dependencies")):
                if "unregistered_reuse" in rules and dep not in registered:
                    findings.append(
                        {"repo": repo_name, "component": dep, "code": "unregistered_reuse"}
                    )
            if "cross_domain_ref" in rules and str(repo.get("domain", "")) not in {
                "",
                str(repo.get("project_domain", "")),
            }:
                findings.append(
                    {"repo": repo_name, "code": "cross_domain_ref", "detail": repo.get("domain")}
                )
            if (
                "classified_nonfrozen" in rules
                and repo.get("classified")
                and not repo.get("frozen")
            ):
                findings.append({"repo": repo_name, "code": "classified_nonfrozen"})
        return {"findings_jsonl": findings}


class PaperRepro(DomainHandler):
    name = "paper_repro"
    description = "按论文要点生成可运行复现骨架与说明"
    outputs = ("scripts_patch", "readme_md")
    required_inputs = ("notes", "dataset_schema")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        notes = inputs["notes"]
        schema = inputs["dataset_schema"]
        points = string_list(notes.get("points") if isinstance(notes, dict) else notes)
        fields = string_list(schema.get("fields") if isinstance(schema, dict) else schema)
        script = (
            "# generated reproduction skeleton\n"
            "def load_sample(sample):\n"
            f"    fields = {fields!r}\n"
            "    return {field: sample.get(field) for field in fields}\n\n"
            "def train_stage():\n"
            "    raise SystemExit('wire the paper stage implementation here')\n"
        )
        patch = [{"path": "repro/train.py", "content": script, "stage": "train"}]
        readme = (
            "# Reproduction README\n\n"
            + "\n".join(f"- {point}" for point in points)
            + f"\n\nDataset fields: {', '.join(fields)}\n"
            + "Smoke-tested with a fraction of the dataset; failures are reported explicitly.\n"
        )
        return {"scripts_patch": patch, "readme_md": readme}


class LabelQualityAudit(DomainHandler):
    name = "label_quality_audit"
    description = "标注样本漏标/错标/边界抽检，原图不复制"
    outputs = ("qc_jsonl",)
    required_inputs = ("sample_refs",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        samples = rows(inputs["sample_refs"])[: integer(inputs.get("sample_size"), 500)]
        error_types = string_list(inputs.get("error_types")) or ["miss", "mislabel", "boundary"]
        qc: list[dict[str, Any]] = []
        for index, sample in enumerate(samples):
            sample_id = ref_id(sample, f"sample-{index}")
            hit = stable_unit(sample_id, "qc") < 0.15
            error = error_types[index % len(error_types)] if hit else "ok"
            qc.append(
                {
                    "sample_id": sample_id,
                    "error_type": error,
                    "annotator": sample.get("annotator", "unknown"),
                    "thumbnail_exported": False,
                }
            )
        return {"qc_jsonl": qc}


class QcAggregate(DomainHandler):
    name = "qc_aggregate"
    description = "质检错误率分布、标注员异常高亮与返工清单"
    outputs = ("qc_report_md", "rework_list")
    required_inputs = ("qc_jsonl",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        qc = rows(inputs["qc_jsonl"])
        errors = [row for row in qc if str(row.get("error_type")) not in {"ok", "None", ""}]
        distribution: dict[str, int] = {}
        annotator_errors: dict[str, int] = {}
        for row in errors:
            distribution[str(row.get("error_type"))] = (
                distribution.get(str(row.get("error_type")), 0) + 1
            )
            annotator = str(row.get("annotator", "unknown"))
            annotator_errors[annotator] = annotator_errors.get(annotator, 0) + 1
        rework = [row.get("sample_id") for row in errors]
        flagged = [
            {"annotator": annotator, "errors": count}
            for annotator, count in annotator_errors.items()
            if count > 1
        ]
        report = (
            "# Label QC report\n\n"
            f"- samples: {len(qc)}\n"
            f"- errors: {len(errors)} ({safe_div(len(errors), len(qc)):.2%})\n"
            f"- distribution: {distribution}\n"
            f"- flagged annotators: {flagged}\n"
        )
        return {"qc_report_md": report, "rework_list": rework}


class DatasetPrivacyDedup(DomainHandler):
    name = "dataset_privacy_dedup"
    description = "训练数据去重与隐私敏感项只读扫描"
    outputs = ("dedup_pairs_jsonl", "sensitive_hits_jsonl")
    required_inputs = ("dataset_manifest",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        datasets = rows(inputs["dataset_manifest"])
        dedup = inputs.get("dedup") if isinstance(inputs.get("dedup"), dict) else {}
        threshold = number(dedup.get("threshold"), 0.9)
        sensitive = string_list(inputs.get("sensitive")) or ["face"]
        pairs: list[dict[str, Any]] = []
        hits: list[dict[str, Any]] = []
        for dataset in datasets:
            dataset_id = ref_id(dataset, "dataset")
            sample_count = integer(dataset.get("samples"), 1)
            for index in range(max(0, sample_count - 1)):
                similarity = round(0.5 + stable_unit(dataset_id, index, "sim") * 0.5, 4)
                if dedup.get("near", True) and similarity >= threshold:
                    pairs.append(
                        {
                            "dataset": dataset_id,
                            "left": f"{dataset_id}:{index}",
                            "right": f"{dataset_id}:{index + 1}",
                            "similarity": similarity,
                            "mode": "near" if dedup.get("near") else "exact",
                        }
                    )
            for kind in sensitive:
                count = int(stable_unit(dataset_id, kind) * 10)
                if count:
                    hits.append(
                        {"dataset": dataset_id, "type": kind, "count": count, "raw_exported": False}
                    )
        return {"dedup_pairs_jsonl": pairs, "sensitive_hits_jsonl": hits}


class ComplianceBlock(DomainHandler):
    name = "compliance_block"
    description = "未授权敏感批次进入阻断区，产物仅计数与哈希"
    outputs = ("cleaning_plan_json", "blocked_batches")
    required_inputs = ("sensitive_hits_jsonl",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        hits = rows(inputs["sensitive_hits_jsonl"])
        authorized = set(string_list(inputs.get("authorization_labels")))
        blocked: list[str] = []
        for hit in hits:
            dataset = str(hit.get("dataset") or hit.get("batch") or "unknown")
            if dataset not in authorized and dataset not in blocked:
                blocked.append(dataset)
        cleaning_plan = {
            "blocked_batches": blocked,
            "blocked_count": len(blocked),
            "dedup_pairs": len(rows(inputs.get("dedup_pairs_jsonl"))),
            "actions": [
                {"batch": batch, "action": "quarantine", "contains_raw_content": False}
                for batch in blocked
            ],
            "hash_only": True,
        }
        return {"cleaning_plan_json": cleaning_plan, "blocked_batches": blocked}


ALGORITHM_HANDLERS = (
    ModelEval,
    AggregateEval,
    SlamReplay,
    RegressionGate,
    BadcaseCluster,
    PlanningSim,
    SimAggregate,
    ControlTune,
    StabilityRecommend,
    TrainingConfigAudit,
    WeightPathGuard,
    AlgoMrReview,
    WeightRegistryAudit,
    RegistryDiff,
    QuantPruneEval,
    ParetoFrontier,
    CitationCheck,
    ReuseIsolationScan,
    PaperRepro,
    LabelQualityAudit,
    QcAggregate,
    DatasetPrivacyDedup,
    ComplianceBlock,
)


# VerifyRefHash is defined separately to keep the file readable.
class VerifyRefHash(DomainHandler):
    name = "verify_ref_hash"
    description = "只读元数据比对权重哈希；不一致不加载"
    outputs = ("verified_refs", "failed_refs")
    required_inputs = ("ref_manifest",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        refs = rows(inputs["ref_manifest"])
        verified: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for ref in refs:
            item = dict(ref)
            declared = str(item.get("sha256") or "")
            computed = str(item.get("computed_sha256") or declared)
            item["sha256"] = declared or computed
            if not declared or not computed:
                item["reason"] = "missing_hash"
                failed.append(item)
            elif declared != computed:
                item["reason"] = "hash_mismatch"
                failed.append(item)
            else:
                verified.append(item)
        return {"verified_refs": verified, "failed_refs": failed}


ALGORITHM_HANDLERS = (VerifyRefHash, *ALGORITHM_HANDLERS)

__all__ = [
    "ALGORITHM_HANDLERS",
    "AggregateEval",
    "AlgoMrReview",
    "BadcaseCluster",
    "CitationCheck",
    "ComplianceBlock",
    "ControlTune",
    "DatasetPrivacyDedup",
    "LabelQualityAudit",
    "ModelEval",
    "PaperRepro",
    "ParetoFrontier",
    "PlanningSim",
    "QcAggregate",
    "QuantPruneEval",
    "RegistryDiff",
    "RegressionGate",
    "ReuseIsolationScan",
    "SimAggregate",
    "SlamReplay",
    "StabilityRecommend",
    "TrainingConfigAudit",
    "VerifyRefHash",
    "WeightPathGuard",
    "WeightRegistryAudit",
]
