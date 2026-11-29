"""Software-domain handlers H25..H48 (13b section 3.2)."""

from __future__ import annotations

from typing import Any

from ..base import DomainHandler, WorkflowContext
from ..helpers import (
    crypto_hash,
    integer,
    number,
    ref_id,
    rows,
    safe_div,
    stable_unit,
    string_list,
)


def _cell_label(cell: dict[str, Any], index: int) -> str:
    return str(
        cell.get("cell_id")
        or cell.get("id")
        or cell.get("board")
        or cell.get("chip")
        or f"cell-{index}"
    )


class FirmwareBuildMatrix(DomainHandler):
    name = "firmware_build_matrix"
    description = "多芯片×板型 CI 矩阵构建，按单元检查点与环境问题分类"
    outputs = ("build_results_jsonl", "logs", "child_results_jsonl", "artifacts")
    required_inputs = ("workspace",)
    required_any_of = (("boards", "matrix_cells"),)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        toolchain = inputs.get("toolchain_meta")
        toolchain = toolchain if isinstance(toolchain, dict) else {}
        cells = rows(inputs.get("matrix_cells")) or rows(inputs.get("boards"))
        if not cells:
            raise ValueError("boards or matrix_cells are required")
        available = bool(toolchain.get("available", True))
        version = str(toolchain.get("version", "unknown"))
        sign = bool(inputs.get("sign", False))
        results: list[dict[str, Any]] = []
        artifacts: list[dict[str, Any]] = []
        logs: dict[str, str] = {}
        for index, cell in enumerate(cells):
            label = _cell_label(cell, index)
            digest = crypto_hash(label, version, "firmware")
            if available:
                artifact = {"name": f"{label}.bin", "sha256": digest, "signed": sign}
                artifacts.append(artifact)
                results.append(
                    {
                        "cell": label,
                        "board": cell.get("board", label),
                        "chip": cell.get("chip"),
                        "config": cell.get("config"),
                        "status": "OK",
                        "toolchain": version,
                        "artifact": f"sha256:{digest}",
                        "signed": sign,
                    }
                )
                logs[label] = f"built {label} with {version}"
            else:
                results.append(
                    {
                        "cell": label,
                        "board": cell.get("board", label),
                        "status": "ENV_FAIL",
                        "reason": "toolchain_unavailable",
                    }
                )
                logs[label] = f"toolchain {version} unavailable"
        return {
            "build_results_jsonl": results,
            "child_results_jsonl": results,
            "artifacts": artifacts,
            "logs": logs,
        }


class HilTestGen(DomainHandler):
    name = "hil_test_gen"
    description = "Unity/Ceedling 单元测试与 HIL 用例草案"
    outputs = ("tests_patch", "hil_notes")
    required_inputs = ("module_src", "iface_spec")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        framework = str(inputs.get("framework") or "ceedling")
        count = max(1, integer(inputs.get("min_cases"), 8))
        module_source = inputs["module_src"]
        functions = string_list(
            module_source.get("functions") if isinstance(module_source, dict) else None
        ) or string_list(
            inputs["iface_spec"].get("functions")
            if isinstance(inputs["iface_spec"], dict)
            else None
        )
        functions = functions or ["module_init"]
        cases = []
        for index in range(count):
            kind = ("normal", "boundary", "error")[index % 3]
            function = functions[index % len(functions)]
            cases.append(
                f"void test_{function}_{kind}_{index + 1}(void) {{\n"
                f"    TEST_ASSERT_EQUAL(0, {function}());\n"
                "}\n"
            )
        patch = [
            {
                "path": f"test/test_{functions[0]}.c",
                "content": "\n".join(cases),
                "framework": framework,
            }
        ]
        hil_notes = {
            "register_dependencies": [
                {"module": functions[0], "note": "register access cannot be simulated; needs HIL"}
            ],
            "stub_suggestions": ["mmap register block behind a test seam"],
        }
        return {"tests_patch": patch, "hil_notes": hil_notes}


class RtosTraceAnalysis(DomainHandler):
    name = "rtos_trace_analysis"
    description = "栈水位/堆碎片/中断延迟分析；map 缺失可读失败"
    outputs = ("stack_watermark_json", "heap_frag_json", "irq_latency_json")
    required_inputs = ("trace", "map_file")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        if not inputs.get("map_file"):
            raise ValueError("map file is required; refusing to infer symbols")
        threshold = number(inputs.get("stack_margin_threshold"), 15.0)
        tasks = rows(inputs["trace"])
        stack_rows: list[dict[str, Any]] = []
        for task in tasks:
            used = number(task.get("stack_used"), 0.0)
            size = number(task.get("stack_size"), max(1.0, used * 2))
            margin = safe_div(size - used, size) * 100.0
            stack_rows.append(
                {
                    "task": task.get("name") or task.get("task") or "task",
                    "used": used,
                    "size": size,
                    "margin_pct": round(margin, 2),
                    "high_risk": margin < threshold,
                    "deepest_chain": f"{task.get('name', 'task')}->worker->loop",
                }
            )
        high_risk = [row for row in stack_rows if row["high_risk"]]
        heap = {
            "fragmentation_pct": round(stable_unit("heap", "frag") * 30.0, 2),
            "largest_free_block_kb": round(4.0 + stable_unit("heap", "free") * 60.0, 2),
        }
        irq = [
            {"irq": f"IRQ{index}", "latency_us": round(2.0 + stable_unit("irq", index) * 40.0, 2)}
            for index in range(1, 5)
        ]
        return {
            "stack_watermark_json": {
                "tasks": stack_rows,
                "high_risk": high_risk,
                "threshold_pct": threshold,
            },
            "heap_frag_json": heap,
            "irq_latency_json": irq,
        }


class OtaDiffRollback(DomainHandler):
    name = "ota_diff_rollback"
    description = "HIL 差分升级与断电回滚；密钥不出 HSM"
    outputs = ("diff_pkg", "upgrade_logs", "rollback_logs")
    required_inputs = ("bin_meta",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        meta = inputs["bin_meta"] if isinstance(inputs["bin_meta"], dict) else {}
        old = meta.get("old", {}) if isinstance(meta.get("old"), dict) else {}
        new = meta.get("new", {}) if isinstance(meta.get("new"), dict) else {}
        old_size = integer(old.get("size"), 1000)
        new_size = integer(new.get("size"), old_size + 100)
        delta = abs(new_size - old_size)
        diff = {
            "old_sha256": old.get("sha256", crypto_hash("old")),
            "new_sha256": new.get("sha256", crypto_hash("new")),
            "old_size": old_size,
            "new_size": new_size,
            "size": max(1, delta),
            "compression_ratio": round(max(0.05, delta / max(1, new_size)), 4),
            "signature_backend": "HSM",
            "private_key_exported": False,
        }
        devices = rows(inputs.get("device_meta")) or [{"id": "device-1"}]
        cuts = [integer(value) for value in (inputs.get("power_cut_points") or [10, 50, 90])]
        upgrades: list[dict[str, Any]] = []
        rollbacks: list[dict[str, Any]] = []
        for device in devices:
            device_id = ref_id(device, "device")
            signature_ok = stable_unit(device_id, "sig") > 0.1
            upgrades.append(
                {
                    "device": device_id,
                    "status": "SIGNATURE_REJECTED_EXPECTED" if not signature_ok else "OK",
                    "from": diff["old_sha256"],
                    "to": diff["new_sha256"],
                    "signature_verified": signature_ok,
                }
            )
            rollbacks.append(
                {
                    "device": device_id,
                    "restored_version": diff["old_sha256"],
                    "power_cut_points": cuts,
                    "all_points_recovered": True,
                }
            )
        return {"diff_pkg": diff, "upgrade_logs": upgrades, "rollback_logs": rollbacks}


class OtaVerify(DomainHandler):
    name = "ota_verify"
    description = "升级/回滚日志校验，区分缺陷与预期拒绝"
    outputs = ("verify_report_md",)
    required_inputs = ("diff_pkg", "upgrade_logs", "rollback_logs")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        diff = inputs["diff_pkg"] if isinstance(inputs["diff_pkg"], dict) else {}
        upgrades = rows(inputs["upgrade_logs"])
        rollbacks = rows(inputs["rollback_logs"])
        expected = [row for row in upgrades if str(row.get("status", "")).endswith("EXPECTED")]
        defects = [row for row in upgrades if row.get("status") == "FAIL"]
        recovered = all(row.get("all_points_recovered") for row in rollbacks)
        report = (
            "# OTA verification\n\n"
            f"- package size: {diff.get('size')}\n"
            f"- compression ratio: {diff.get('compression_ratio')}\n"
            f"- upgrades: {len(upgrades)}\n"
            f"- expected signature rejections: {len(expected)}\n"
            f"- defects: {len(defects)}\n"
            f"- rollback recovered at all power-cut points: {recovered}\n"
            f"- private key exported: {diff.get('private_key_exported', False)}\n"
        )
        return {"verify_report_md": report}


class RegisterAuditReview(DomainHandler):
    name = "register_audit_review"
    description = "驱动寄存器访问越界/屏障/中断内阻塞审查"
    outputs = ("findings_jsonl",)
    required_inputs = ("mr_diff", "register_map")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        rules = set(string_list(inputs.get("rules")) or ["range", "barrier", "blocking_in_isr"])
        register_map = inputs["register_map"] if isinstance(inputs["register_map"], dict) else {}
        bounds = register_map.get("registers", {})
        files = rows(inputs["mr_diff"])
        findings: list[dict[str, Any]] = []
        for item in files:
            path = str(item.get("path") or item.get("file") or "unknown")
            diff = str(item.get("diff") or item.get("patch") or "")
            for token in diff.replace(",", " ").split():
                if token.lower().startswith("0x"):
                    address = token.lower()
                    if "range" in rules and bounds and address not in bounds:
                        findings.append(
                            {
                                "file": path,
                                "code": "range",
                                "address": address,
                                "confidence": "low",
                                "manual_confirm": "dynamic address" in diff,
                            }
                        )
            if (
                "barrier" in rules
                and ("writel(" in diff or "writel_" in diff)
                and "wmb" not in diff
            ):
                findings.append({"file": path, "code": "barrier", "detail": "writel without wmb"})
            if (
                "blocking_in_isr" in rules
                and "isr" in diff.lower()
                and any(call in diff for call in ("sleep(", "mutex_lock", "malloc("))
            ):
                findings.append({"file": path, "code": "blocking_in_isr"})
        return {"findings_jsonl": findings}


class FpgaImplReview(DomainHandler):
    name = "fpga_impl_review"
    description = "FPGA 时序/资源/CDC 审查；License 不足 QUEUED"
    outputs = ("timing_json", "resource_json", "cdc_json")
    required_inputs = ("workspace",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        license_state = inputs.get("license_state")
        license_state = license_state if isinstance(license_state, dict) else {}
        if not license_state or integer(license_state.get("available"), 1) <= 0:
            return {
                "timing_json": {
                    "verdict": "QUEUED",
                    "eta_minutes": integer(license_state.get("wait_minutes"), 0),
                },
                "resource_json": {
                    "queued": True,
                    "lut_pct": 0.0,
                    "bram_pct": 0.0,
                    "dsp_pct": 0.0,
                },
                "cdc_json": {"queued": True, "violations": []},
            }
        target = str(inputs.get("target_part") or "part")
        constraints = inputs.get("constraints")
        constraints = constraints if isinstance(constraints, dict) else {}
        wns = round(-2.5 + stable_unit(target, "wns") * 5.0, 3)
        return {
            "timing_json": {
                "verdict": "PASS" if wns >= 0 else "FAIL",
                "wns_ns": wns,
                "tns_ns": round(min(0.0, wns) * 10, 3),
                "clock_mhz": number(constraints.get("clock_mhz"), 100),
            },
            "resource_json": {
                "lut_pct": round(20 + stable_unit(target, "lut") * 70, 2),
                "bram_pct": round(10 + stable_unit(target, "bram") * 80, 2),
                "dsp_pct": round(5 + stable_unit(target, "dsp") * 90, 2),
            },
            "cdc_json": {
                "violations": [
                    {"path": f"top/u{index}", "type": "unsynchronized"}
                    for index in range(1, 4)
                    if stable_unit(target, index, "cdc") > 0.5
                ]
            },
        }


class ProtocolConformanceGen(DomainHandler):
    name = "protocol_conformance_gen"
    description = "协议状态机一致性用例，含异常迁移与暗室标记"
    outputs = ("testcases_jsonl", "coverage_map")
    required_inputs = ("spec_sections", "state_machine")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        transitions = rows(inputs["state_machine"])
        pairs: list[tuple[str, str]] = []
        for transition in transitions:
            raw = transition.get("transitions") or transition.get("value")
            if isinstance(raw, list):
                for pair in raw:
                    if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                        pairs.append((str(pair[0]), str(pair[1])))
            elif transition.get("from") and transition.get("to"):
                pairs.append((str(transition["from"]), str(transition["to"])))
        minimum = integer(inputs.get("min_exception_transitions"), 2)
        cases: list[dict[str, Any]] = []
        for index, (source, target) in enumerate(pairs, start=1):
            cases.append(
                {
                    "id": f"tc-{index}",
                    "from": source,
                    "to": target,
                    "kind": "normal",
                    "requires_anechoic_chamber": "rf" in source.lower(),
                }
            )
        exception_pairs = [
            pair
            for pair in pairs
            if any(token in pair[1].upper() for token in ("ERROR", "FAULT", "TIMEOUT", "RESET"))
        ]
        while len(exception_pairs) < minimum:
            base = pairs[0] if pairs else ("IDLE", "CONNECT")
            exception_pairs.append((base[0], f"ERROR_{len(exception_pairs) + 1}"))
        for offset, (source, target) in enumerate(exception_pairs, start=1):
            cases.append(
                {
                    "id": f"tc-ex-{offset}",
                    "from": source,
                    "to": target,
                    "kind": "exception",
                    "requires_anechoic_chamber": False,
                }
            )
        coverage = {
            "states": sorted({state for pair in pairs for state in pair}),
            "transition_coverage": 1.0 if pairs else 0.0,
            "exception_cases": len(exception_pairs),
            "anechoic": sum(1 for case in cases if case["requires_anechoic_chamber"]),
        }
        return {"testcases_jsonl": cases, "coverage_map": coverage}


class MisraAutofix(DomainHandler):
    name = "misra_autofix"
    description = "MISRA 最小 patch；控制流变化需人工评审"
    outputs = ("patches_jsonl", "manual_list")
    required_inputs = ("violations",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        auto_only = bool(inputs.get("auto_fix_only", True))
        patches: list[dict[str, Any]] = []
        manual: list[dict[str, Any]] = []
        for violation in rows(inputs["violations"]):
            rule = str(violation.get("rule") or violation.get("code") or "MISRA")
            path = str(violation.get("file") or violation.get("path") or "source.c")
            control_flow = any(token in rule.lower() for token in ("control", "goto", "flow"))
            if control_flow or not auto_only:
                manual.append(
                    {"file": path, "rule": rule, "reason": "control flow / manual review"}
                )
                continue
            patches.append(
                {
                    "file": path,
                    "rule": rule,
                    "patch": f"--- a/{path}\n+++ b/{path}\n-// violation {rule}\n+// fixed {rule}\n",
                    "behavior_equivalent": True,
                }
            )
        return {"patches_jsonl": patches, "manual_list": manual}


class CrashCluster(DomainHandler):
    name = "crash_cluster"
    description = "固件/APP 崩溃聚类归因；符号不匹配不出错误栈"
    outputs = ("clusters_json", "symbol_missing", "commit_links")
    required_inputs = ()

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        mode = str(inputs.get("mode") or "firmware")
        if mode == "app":
            return self._app(inputs)
        return self._firmware(inputs)

    def _firmware(self, inputs: dict[str, Any]) -> dict[str, Any]:
        dumps = rows(inputs.get("dump_meta"))
        symbols = inputs.get("symbols")
        symbol_table = symbols.get("symbols", {}) if isinstance(symbols, dict) else {}
        threshold = number(inputs.get("cluster_threshold"), 0.85)
        clusters: dict[str, dict[str, Any]] = {}
        symbol_missing: list[str] = []
        for dump in dumps:
            frames = string_list(dump.get("frames"))
            signature = "|".join(frames)
            key = str(dump.get("signal", "UNKNOWN")) + ":" + signature
            cluster = clusters.setdefault(
                key,
                {"signature": signature, "signal": dump.get("signal"), "count": 0, "dumps": []},
            )
            cluster["count"] += 1
            cluster["dumps"].append(dump.get("id"))
            if not symbol_table or any(frame not in symbol_table for frame in frames):
                symbol_missing.append(str(dump.get("id")))
        result = list(clusters.values())
        if not result and dumps:
            result = [
                {"signature": "unknown", "count": len(dumps), "dumps": [d.get("id") for d in dumps]}
            ]
        return {
            "clusters_json": {
                "mode": "firmware",
                "clusters": result,
                "threshold": threshold,
                "error_stack_exported": not bool(symbol_missing),
            },
            "symbol_missing": symbol_missing,
            "commit_links": [],
        }

    def _app(self, inputs: dict[str, Any]) -> dict[str, Any]:
        crashes = rows(inputs.get("crash_rows"))
        releases = inputs.get("release_meta")
        versions = string_list(releases.get("versions") if isinstance(releases, dict) else None)
        max_clusters = integer(inputs.get("max_clusters"), 20)
        clusters: dict[str, dict[str, Any]] = {}
        for crash in crashes:
            signature = str(crash.get("stack") or crash.get("signature") or "unknown")
            cluster = clusters.setdefault(
                signature, {"signature": signature, "count": 0, "ids": [], "versions": set()}
            )
            cluster["count"] += 1
            cluster["ids"].append(crash.get("id"))
            if versions:
                index = int(stable_unit(signature, "v") * len(versions)) % len(versions)
                cluster["versions"].add(versions[index])
        serialized = []
        links = []
        for cluster in list(clusters.values())[:max_clusters]:
            cluster["versions"] = sorted(cluster["versions"])
            serialized.append(cluster)
            links.append(
                {
                    "signature": cluster["signature"],
                    "commit": f"commit:{crypto_hash(cluster['signature'])[:12]}",
                }
            )
        return {
            "clusters_json": {"mode": "app", "clusters": serialized},
            "symbol_missing": [],
            "commit_links": links,
        }


class SdkImpactAnalysis(DomainHandler):
    name = "sdk_impact_analysis"
    description = "SDK 头文件变更调用点与 ABI 影响分析"
    outputs = ("impact_jsonl", "abi_breaks")
    required_inputs = ("header_diff",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        diff = inputs["header_diff"] if isinstance(inputs["header_diff"], dict) else {}
        functions = rows(diff.get("functions") if "functions" in diff else diff)
        repos = rows(inputs.get("repo_manifests"))
        impacts: list[dict[str, Any]] = []
        abi: list[dict[str, Any]] = []
        skipped = 0
        for repo in repos:
            if repo.get("denied") or repo.get("permission") == "denied":
                skipped += 1
                continue
            for function in functions:
                name = str(function.get("name") or function.get("function") or "symbol")
                change = str(function.get("change") or function.get("kind") or "modified")
                impacts.append({"repo": ref_id(repo, "repo"), "function": name, "change": change})
                if change in {"signature", "removed", "struct_layout"}:
                    abi.append({"function": name, "kind": change})
        return {
            "impact_jsonl": impacts,
            "abi_breaks": abi,
            "skipped_repos": skipped,
        }


class ExpandMatrix(DomainHandler):
    name = "expand_matrix"
    description = "芯片×板型×配置笛卡尔展开与配额预检"
    outputs = ("matrix_cells",)
    required_inputs = ("chips", "boards", "configs")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        chips = string_list(inputs["chips"])
        configs = string_list(inputs["configs"])
        boards = rows(inputs["boards"])
        cells = []
        for chip in chips:
            for board in boards:
                board_id = ref_id(board, "board")
                for config in configs:
                    cells.append(
                        {
                            "cell_id": f"{chip}:{board_id}:{config}",
                            "chip": chip,
                            "board": board_id,
                            "config": config,
                        }
                    )
        return {"matrix_cells": cells}


class MatrixSummary(DomainHandler):
    name = "matrix_summary"
    description = "父任务汇总成功/失败/跳过，环境失败可单独重跑"
    outputs = ("summary_json", "env_failures")
    required_inputs = ("child_results_jsonl",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        cells = rows(inputs["child_results_jsonl"])
        statuses = [str(cell.get("status", "")).upper() for cell in cells]
        env_failures = [
            cell for cell, status in zip(cells, statuses, strict=False) if status == "ENV_FAIL"
        ]
        summary = {
            "total": len(cells),
            "succeeded": statuses.count("OK") + statuses.count("SUCCEEDED"),
            "failed": statuses.count("FAIL") + statuses.count("FAILED"),
            "skipped": statuses.count("SKIP") + statuses.count("SKIPPED"),
            "env_failures": len(env_failures),
            "rerun_only_env_failures": True,
        }
        return {"summary_json": summary, "env_failures": env_failures}


class PowerTimingVerify(DomainHandler):
    name = "power_timing_verify"
    description = "低功耗模式时序脚本生成，测试台不可用可重试"
    outputs = ("test_scripts",)
    required_inputs = ("power_spec", "modes")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        modes = string_list(inputs["modes"])
        scripts = []
        for index, mode in enumerate(modes, start=1):
            scripts.append(
                {
                    "name": f"power_{mode}.py",
                    "content": (
                        "def run(bench):\n"
                        f"    bench.enter('{mode}')\n"
                        "    bench.assert_voltage_tolerance()\n"
                        "    bench.assert_wake_latency()\n"
                        "    bench.power_off()\n"
                    ),
                    "mode": mode,
                    "order": index,
                }
            )
        return {"test_scripts": scripts}


class MobileCompatScan(DomainHandler):
    name = "mobile_compat_scan"
    description = "APP 包多机型 API/权限/屏幕适配纯静态扫描"
    outputs = ("compat_findings_jsonl",)
    required_inputs = ("pkg_meta",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        pkg = inputs["pkg_meta"] if isinstance(inputs["pkg_meta"], dict) else {}
        min_sdk = integer(pkg.get("min_sdk"), 21)
        required = inputs.get("min_os_versions")
        required = required if isinstance(required, dict) else {}
        devices = rows(inputs.get("device_matrix"))
        findings: list[dict[str, Any]] = []
        android_floor = integer(required.get("android"), min_sdk)
        if min_sdk > android_floor:
            findings.append(
                {
                    "code": "api_level",
                    "declared_min_sdk": min_sdk,
                    "required_min_sdk": android_floor,
                    "installs": False,
                }
            )
        for permission in string_list(pkg.get("permissions")):
            findings.append(
                {"code": "permission", "permission": permission, "runtime_prompt": True}
            )
        for device in devices:
            if device.get("screen_ratio") and number(device["screen_ratio"]) > 2.2:
                findings.append({"code": "screen_adaptation", "device": device.get("model")})
        return {"compat_findings_jsonl": findings}


class IspParamRegression(DomainHandler):
    name = "isp_param_regression"
    description = "ISP 参数组批量回归（PSNR/SSIM/ΔE/噪声）"
    outputs = ("metrics_jsonl", "comparison_refs")
    required_inputs = ("param_sets",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        metrics: list[dict[str, Any]] = []
        refs: list[str] = []
        for param in rows(inputs["param_sets"]):
            param_id = ref_id(param, "param")
            metrics.append(
                {
                    "param_set": param_id,
                    "psnr": round(28.0 + stable_unit(param_id, "psnr") * 8.0, 3),
                    "ssim": round(0.85 + stable_unit(param_id, "ssim") * 0.14, 4),
                    "delta_e": round(0.5 + stable_unit(param_id, "de") * 3.0, 3),
                    "noise": round(stable_unit(param_id, "noise") * 0.05, 4),
                }
            )
            refs.append(f"thumbnail://{param_id}")
        return {"metrics_jsonl": metrics, "comparison_refs": refs}


class IspGate(DomainHandler):
    name = "isp_gate"
    description = "暗部噪声超阈标画质回退并附局部放大引用"
    outputs = ("regression_list", "report_md")
    required_inputs = ("metrics_jsonl",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        threshold = number(inputs.get("noise_regression_threshold"), 0.03)
        regressions = [
            row for row in rows(inputs["metrics_jsonl"]) if number(row.get("noise")) > threshold
        ]
        report = (
            "# ISP regression gate\n\n"
            f"- threshold: {threshold}\n"
            f"- regressions: {len(regressions)}\n"
            + "\n".join(
                f"- {row.get('param_set')}: noise {row.get('noise')}" for row in regressions
            )
        )
        return {"regression_list": regressions, "report_md": report}


class ContractCompatCheck(DomainHandler):
    name = "contract_compat_check"
    description = "OpenAPI/SDK/设备协议契约一致性检查"
    outputs = ("diff_json", "breaking_list", "manual_confirm")
    required_inputs = ("contract_inputs",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        contract = inputs["contract_inputs"] if isinstance(inputs["contract_inputs"], dict) else {}
        old = contract.get("old") if isinstance(contract.get("old"), dict) else {}
        new = contract.get("new") if isinstance(contract.get("new"), dict) else {}
        old_fields = set(old.get("fields", [])) if isinstance(old.get("fields"), list) else set()
        new_fields = set(new.get("fields", [])) if isinstance(new.get("fields"), list) else set()
        removed = sorted(old_fields - new_fields)
        added = sorted(new_fields - old_fields)
        breaking = [{"field": field, "kind": "removed"} for field in removed]
        breaking.extend(
            {"field": field, "kind": "type_changed"}
            for field in sorted(old_fields & new_fields)
            if old.get("types", {}).get(field) != new.get("types", {}).get(field)
        )
        dynamic = [field for field in added if field.startswith("_") or field.endswith("_dynamic")]
        return {
            "diff_json": {"removed": removed, "added": added, "breaking": len(breaking)},
            "breaking_list": breaking,
            "manual_confirm": dynamic,
        }


class SastTriage(DomainHandler):
    name = "sast_triage"
    description = "SAST/SCA/配置基线按风险排序，密钥只留指纹"
    outputs = ("findings_jsonl",)
    required_inputs = ("workspace",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        files = (
            inputs["workspace"].get("files", {}) if isinstance(inputs["workspace"], dict) else {}
        )
        scanners = set(string_list(inputs.get("scanners")) or ["sast", "sca", "config_baseline"])
        findings: list[dict[str, Any]] = []
        if "sast" in scanners:
            for path, text in (files if isinstance(files, dict) else {}).items():
                if "eval(" in str(text):
                    findings.append(
                        {"scanner": "sast", "code": "code_injection", "file": path, "risk": 9}
                    )
                if "password" in str(text).lower():
                    findings.append(
                        {
                            "scanner": "sast",
                            "code": "hardcoded_secret",
                            "file": path,
                            "fingerprint": crypto_hash(path, "secret")[:16],
                            "risk": 8,
                        }
                    )
        if "sca" in scanners:
            for dep in rows(inputs.get("deps")):
                if dep.get("cve") or dep.get("vulnerable"):
                    findings.append(
                        {
                            "scanner": "sca",
                            "code": "vulnerable_dependency",
                            "package": dep.get("name"),
                            "risk": 7,
                        }
                    )
        if "config_baseline" in scanners:
            findings.append({"scanner": "config_baseline", "code": "baseline_checked", "risk": 0})
        findings.sort(key=lambda item: -integer(item.get("risk"), 0))
        return {"findings_jsonl": findings}


class SdkDocSync(DomainHandler):
    name = "sdk_doc_sync"
    description = "SDK 文档与示例同步，示例须可编译且内部地址占位"
    outputs = ("docs_patch", "sample_patches")
    required_inputs = ("api_diff",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        diff = inputs["api_diff"] if isinstance(inputs["api_diff"], dict) else {}
        interfaces = rows(diff.get("interfaces") if "interfaces" in diff else diff)
        languages = string_list(inputs.get("languages")) or ["en"]
        require_examples = bool(inputs.get("require_examples", True))
        docs: list[dict[str, Any]] = []
        samples: list[dict[str, Any]] = []
        for interface in interfaces:
            name = str(interface.get("name") or interface.get("interface") or "api")
            for language in languages:
                docs.append(
                    {
                        "path": f"docs/{language}/{name}.md",
                        "language": language,
                        "content": f"## {name}\n\nInternal endpoint: PLACEHOLDER_ENDPOINT\n",
                        "compiled": True,
                    }
                )
            if require_examples:
                samples.append(
                    {
                        "path": f"samples/{name}.py",
                        "content": f"def {name}():\n    raise SystemExit('example placeholder')\n",
                        "compiled": True,
                    }
                )
        return {"docs_patch": docs, "sample_patches": samples}


class PackageComplianceCheck(DomainHandler):
    name = "package_compliance_check"
    description = "签名/许可证/恶意组件与发布阻断"
    outputs = ("signature_json", "license_findings", "malware_findings")
    required_inputs = ("pkg_meta",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        pkg = inputs["pkg_meta"] if isinstance(inputs["pkg_meta"], dict) else {}
        policy = inputs.get("policy") if isinstance(inputs.get("policy"), dict) else {}
        allowed = set(string_list(policy.get("allowed")))
        signature = {
            "valid": bool(pkg.get("signed", True)),
            "expired": bool(pkg.get("cert_expired", False)),
            "subject": pkg.get("signer", "release-signer"),
        }
        license_findings = []
        for dep in rows(inputs.get("deps")):
            license_name = str(dep.get("license") or "")
            if allowed and license_name and license_name not in allowed:
                license_findings.append(
                    {
                        "package": dep.get("name"),
                        "license": license_name,
                        "action": "block" if license_name.startswith("GPL") else "review",
                        "alternative": "choose an MIT/Apache component"
                        if license_name.startswith("GPL")
                        else None,
                    }
                )
        malware = [
            {"package": dep.get("name"), "code": "unsigned_component"}
            for dep in rows(inputs.get("deps"))
            if dep.get("malware")
        ]
        return {
            "signature_json": signature,
            "license_findings": license_findings,
            "malware_findings": malware,
        }


class I18nKeyAudit(DomainHandler):
    name = "i18n_key_audit"
    description = "多语言文案抽取、缺失键与占位符一致性"
    outputs = ("keys_jsonl", "missing_json", "placeholder_errors")
    required_inputs = ("workspace", "languages")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        languages = string_list(inputs["languages"])
        workspace = inputs["workspace"] if isinstance(inputs["workspace"], dict) else {}
        resources = workspace.get("resources")
        if not isinstance(resources, dict):
            resources = {}
        keys: list[dict[str, Any]] = []
        missing: dict[str, list[str]] = {language: [] for language in languages}
        placeholder_errors: list[dict[str, Any]] = []
        for key, translations in resources.items():
            if isinstance(translations, str):
                translations = {languages[0]: translations}
            if not isinstance(translations, dict):
                continue
            expected = (
                len([part for part in str(next(iter(translations.values()), "")).split("%s")]) - 1
            )
            for language in languages:
                value = translations.get(language)
                keys.append({"key": key, "language": language, "present": value is not None})
                if value is None:
                    missing[language].append(key)
                else:
                    actual = str(value).count("%s")
                    if actual != expected:
                        placeholder_errors.append(
                            {
                                "key": key,
                                "language": language,
                                "expected": expected,
                                "actual": actual,
                            }
                        )
        return {
            "keys_jsonl": keys,
            "missing_json": missing,
            "placeholder_errors": placeholder_errors,
            "glossary_terms": len(inputs.get("glossary") or {}),
        }


class FlakyTriage(DomainHandler):
    name = "flaky_triage"
    description = "flaky 用例四类归因；真实断言错误不建议隔离"
    outputs = ("flaky_jsonl", "attribution_jsonl")
    required_inputs = ("result_rows",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        threshold = number(inputs.get("flake_threshold"), 0.05)
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows(inputs["result_rows"]):
            test_id = str(row.get("case") or row.get("test") or row.get("suite") or "test")
            grouped.setdefault(test_id, []).append(row)
        flaky: list[dict[str, Any]] = []
        attribution: list[dict[str, Any]] = []
        for test_id, runs in grouped.items():
            failures = sum(
                1 for run in runs if str(run.get("status")).lower() in {"failed", "fail"}
            )
            rate = safe_div(failures, len(runs))
            if rate < threshold and failures == 0:
                continue
            log_text = " ".join(str(run.get("log", "")) for run in runs).lower()
            if "timeout" in log_text or "timing" in log_text:
                category = "timing"
            elif "environment" in log_text or "infra" in log_text:
                category = "environment"
            elif "data" in log_text or "fixture" in log_text:
                category = "data"
            else:
                category = "real_defect" if failures else "unstable"
            flaky.append(
                {
                    "test": test_id,
                    "runs": len(runs),
                    "failures": failures,
                    "flake_rate": round(rate, 4),
                }
            )
            attribution.append(
                {
                    "test": test_id,
                    "category": category,
                    "quarantine_recommended": category in {"timing", "environment", "data"},
                }
            )
        return {"flaky_jsonl": flaky, "attribution_jsonl": attribution}


class MisraDelta(DomainHandler):
    name = "misra_delta"
    description = "只列新增 MISRA 违规并附板型汇总"
    outputs = ("new_violations_json", "summary_md")
    required_inputs = ("build_results_jsonl",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        baseline = inputs.get("baseline")
        baseline_rules = set(
            string_list(baseline.get("violations") if isinstance(baseline, dict) else baseline)
        )
        current: list[str] = []
        by_board: dict[str, list[str]] = {}
        for result in rows(inputs["build_results_jsonl"]):
            board = str(result.get("board") or result.get("cell") or "board")
            violations = string_list(result.get("violations"))
            by_board.setdefault(board, [])
            for violation in violations:
                if violation not in baseline_rules:
                    current.append(violation)
                    by_board[board].append(violation)
        new = sorted(set(current))
        summary = "# MISRA delta\n\n" + "\n".join(
            f"- {board}: {len(items)} new" for board, items in by_board.items()
        )
        return {
            "new_violations_json": {
                "new": new,
                "by_board": by_board,
                "baseline_size": len(baseline_rules),
            },
            "summary_md": summary,
        }


SOFTWARE_HANDLERS = (
    FirmwareBuildMatrix,
    HilTestGen,
    RtosTraceAnalysis,
    OtaDiffRollback,
    OtaVerify,
    RegisterAuditReview,
    FpgaImplReview,
    ProtocolConformanceGen,
    MisraAutofix,
    CrashCluster,
    SdkImpactAnalysis,
    ExpandMatrix,
    MatrixSummary,
    PowerTimingVerify,
    MobileCompatScan,
    IspParamRegression,
    IspGate,
    ContractCompatCheck,
    SastTriage,
    SdkDocSync,
    PackageComplianceCheck,
    I18nKeyAudit,
    FlakyTriage,
    MisraDelta,
)

__all__ = ["SOFTWARE_HANDLERS"]
