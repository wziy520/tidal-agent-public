# TidalAgent 迭代 6 独立复评（Iteration 6 Review）

> 评审角色：独立成熟度评审专家（fresh eyes，非实现方，与 iter1–iter5 评审相互独立）
> 评审日期：2026-11-23 ｜ 代码基线：`6bdb2f7 fix: resolve 8 e2e/integration failures (1 regression + 7 outdated expectations)`（工作树干净）
> 评分基准：`plans/MATURITY.md`（10 维/权重 100，停止条件整体 ≥95，反 inflate 规则）
> 对比基准：iter5 95.1、iter4 93.6、iter3 90.9、iter2 86.8、基线 75.2
> 审计输入：`logic-audit-domain.md`(37) / `logic-audit-scheduling.md`(30) / `logic-audit-gateways.md`(43) / `logic-audit-workflow-security.md`(44) = **154 项异常**；`api-alignment-audit.md`（40%→100%）；`infra-verification{,2}.md`、`scale-verification.md`（真实 PG/Redis/kind/gVisor/failover/PITR/1000+600 Job）
> **本轮结论：整体 95.1 / 100，达到 ≥95 停止条件（临界、几乎与 iter5 持平）。但必须诚实标注：本轮"135 工作流可执行"仅到测试级，生产入口未接线；真实 PG 集成有 2 个确定性红测；文档未回写。详见 §5、§9。**

---

## 0. 评审方法与取证边界（反 inflate）

本轮不接受"提交信息/文档自述"作为能力证据。每个给分落到三类之一：**可执行测试名、可定位代码路径、可复现命令输出**。对"代码与测试存在但生产入口未接线"的能力，只按"测试级"计分并显式标注；对"默认 Helm 已渲染但未在活集群 apply"的能力，按"渲染 + 测试 + 启动 fail-closed"计分并标注未在活集群复验。

### 0.1 本轮亲自复跑的命令与结果（非引用实现方自述）

| 项 | 命令 | 结果 |
|---|---|---|
| 平台默认全量 | `cd platform && .venv/bin/python -m pytest tests -p no:warnings`（无 PG DSN） | **3130 passed, 39 skipped, 0 failed**（84.92s）；与用户口径 3131/38 相差 1，属环境相关 skip |
| 平台真实 PG/Redis 集成 | `TIDAL_TEST_PG_DSN=postgresql+asyncpg://…@localhost:55432/tidal_iter6 TIDAL_TEST_REDIS_URL=redis://localhost:56379/1 pytest tests -o addopts=""` | **3162 passed, 5 skipped, 2 failed**（80.28s）——多出 33 个集成用例执行，**2 例红**（见 §0.3/§9） |
| 工作流契约回归 | `PYTHONPATH=platform:agent-runtime pytest agent-runtime/tests/test_workflow_contract_fixes.py` | **40 passed**（1.97s），含 135 定义加载、真实引擎跑 US-301/US-401、每步声明输出齐全 |
| API 契约对齐 | `pytest tests/unit/apiserver/test_api_contract_alignment.py` | **5 passed**（含 OpenAPI 快照 == MSW 快照） |
| 部署测试 | `HELM_BIN=/tmp/helm-dl/darwin-amd64/helm pytest deploy/tests` | **189 passed, 8 skipped**（promtool 4 + live alerting/LGTM 4 因环境缺失跳过；结构校验通过） |
| 仓库级 ruff | `platform/.venv/bin/ruff --version && ruff check .` | **ruff 0.17.6；platform 与 repo root 均 All checks passed** |
| Helm 默认渲染 | `helm template tidal-agent deploy/helm/tidal-agent` | exit 0，**89 docs**；见 §6 资源清单 |
| 控制台测试 | `cd console && npm test` | **34 files / 181 tests passed**（309.77s） |
| 控制台构建 | `cd console && npm run build` | **exit 0**（`tsc -b && vite build`，17.88s，`✓ built`） |
| 真实 PG/Redis | `tidal-pg:55432`（密码 tidal/库 tidal）、`tidal-redis:56379` | 连接成功；集成用例真实执行 |

### 0.2 取证限制（必须计入结论）

1. **真实 10k 仍未实跑**：规模证据仍是 iter4 的 3 节点 kind + Kueue v0.11.1 + 1000/600 真实 Job（`/tmp/tidal-scale-evidence/`，文件时间戳 11-22，本轮未复跑）。D3 按用户裁定固定 90。
2. **CNPG operator 级 failover/PITR 未演练**：证据是原生 PostgreSQL streaming + pgbouncer SIGHUP（`reports/dr/cnpg-failover-pgbouncer.json`）。
3. **默认安全拓扑是 render+测试取证**，未在活集群 apply；底层能力由 iter4 真实 Vault/MinIO/egress/gVisor 逃逸演练支撑。
4. **CI 未在 GitHub 云端运行**；promtool 本地缺失（结构校验替代）。
5. Console 套件耗时约 5 分钟且对宿主负载敏感（本轮 181/181 全绿，build exit 0）。
6. 本轮**未重测覆盖率**（沿用 iter5 的 94% 口径）；`.coverage` 文件早于本轮修复，不作证据。

### 0.3 本轮独立发现的 2 个真实红测（非实现方自述）

在真实 PG 上确定性复现（独立干净库 `tidal_iter6_iso` 隔离复跑仍红）：

| 测试 | 失败原因 | 性质 |
|---|---|---|
| `test_pg_scheduling_policy.py::test_policy_roundtrip_and_version_fence` | 断言 `store.load() is None`，但 P2-10 修复后 `PgPolicyStore.load()` 在无行时回落 `default_policy()`（`pg_policy.py:66`）。测试未同步。 | **测试陈旧**（实现正确，测试未更新） |
| `test_pg_changeset_e2e.py::test_preview_partial_reconcile_survives_service_restart` | P2-4 修复把计划乐观锁由 `<=` 改为严格 `<`（`pg_changeset.py:133`）；测试用固定 `Clock`，`create_plan` 与 `execute` 同一 `updated_at`，第二次 `save_plan` 被判 stale → `Conflict`。 | **修复引入的测试回归**（固定时钟 + 严格 CAS） |

> 这两个测试自 E7a（`c1e3dd4`）/E1-E5（`3129db5`）后未更新，却因本轮修复（`b5b8187`、`7a16413`）行为变化而失败；"resolve 8 failures"（`6bdb2f7`）未覆盖。**用户口径"0 failed"仅对默认无 DSN 运行成立，真实 PG 集成并非全绿。**

---

## 1. 十维评分表

| 维度 | 权重 | 得分 | 加权 | iter5 | Δ | 一句话结论 |
|---|---:|---:|---:|---:|---:|---|
| D1 架构与设计 | 12 | 96% | 11.52 | 96 | 0 | 引擎/目录/handler 协议分层干净；但工作流宿主未接入生产组合根 |
| D2 核心功能 | 14 | 96% | 13.44 | 96 | 0 | 主链路（US-001..028+N-001）全绿、API 40→100%；135 工作流仅测试级可执行 |
| D3 规模与性能 | 10 | 90% | 9.00 | 90 | 0 | 1000+600 真实 Job 仍成立；真实 10k 未实跑，按用户上限 90 |
| D4 安全与隔离 | 16 | 96% | 15.36 | 96 | 0 | gVisor 降级/分级绕过/L4 导出/审批等 P0 闭合；KVM/NP/HSM 未验 |
| D5 企业集成 | 12 | 95% | 11.40 | 95 | 0 | SCIM Users/org_unit/Harbor 接线；41 连接器仍目录元数据 |
| D6 数据主权 | 8 | 96% | 7.68 | 96 | 0 | 默认 RPZ/egress/自检/气隙；无抓包级零外连 |
| D7 可观测与运维 | 10 | 96% | 9.60 | 96 | 0 | 默认 CNPG/Pooler/备份+LGTM/AM+pgBouncer RTO2.2s；CNPG operator 未演练 |
| D8 工程质量 | 10 | 95% | 9.50 | 96 | -1 | 3130/39/0 默认全绿、ruff 0.17.6、181 控制台；**真实 PG 集成 2 红** |
| D9 文档与 Spec | 4 | 93% | 3.72 | 93 | 0 | 新增 spec 13a/13b/15；README/MATURITY/ADR/runbook 仍陈旧 |
| D10 分发与结算 | 4 | 96% | 3.84 | 95 | +1 | 分发 PG/S3 持久化、外部 file_sync、branch scope、SSRF 修正 |
| **合计** | **100** |  | **95.06** | **95.12** | **-0.06** | **达到 ≥95 停止条件（临界，与 iter5 基本持平）** |

> 加权核对：11.52+13.44+9.00+15.36+11.40+7.68+9.60+9.50+3.72+3.84 = **95.06 ≈ 95.1**。

**评分取向说明（反 inflate）**：本轮虽修复 154 项异常并完成 API 100% 对齐，但 (a) 135 工作流的**生产入口未接线**、(b) **真实 PG 集成 2 红**、(c) 文档未回写，三项抵消了质量增益，故整体与 iter5 持平而非上升。D4 维持 96 而非上调，是因为 iter5 的 96 未发现本轮修复的 gVisor 降级/分级绕过等 P0——96 的"含金量"提高，但绝对水平未变。

---

## 2. 分维详评（给分证据 / 扣分缺口）

### D1 架构与设计成熟度：96%（iter5 96，0）

**给分依据**

1. 工作流引擎分层清晰：`platform/tidal/workflow.py`（frozen 模型 + Kahn 拓扑 + 加载期环/未知依赖校验）、`platform/services/runner/workflow_engine.py`（`WorkflowCatalog`/`StepHandler` 协议 + `WorkflowRunner.on_admitted`）、`agent-runtime/tidal_runtime/workflow_registry.py`（`WorkflowRegistry.load` + `validate_clearance_gates`）。
2. 组合根有明确的接线点：`services/wiring/production.py:427-441` 在注入 catalog+handlers 时构造 `WorkflowEngine`/`WorkflowRunner`，`reconciler.py:190-193` 在 ADMITTED 调用 `on_admitted`。
3. 154 项修复改善了域层正确性（租约严格 CAS、PG 治理字段持久化、审批存储协议、快照版本栅栏），并新增 `AuditRegression` 测试族（约 237 个 test 函数）。

**扣分缺口**

- **工作流宿主未接入任何生产入口**（详见 §5）：`services/runner/main.py:112` 直接 `build_production_runtime(settings)`，未构造/注入 `workflow_catalog`/`workflow_handlers`；`agent-runtime/tidal_runtime/main.py:189` 仍 `register_all()`→`get_handler(task_type)` 的 legacy 单 handler。全仓非测试代码无 `WorkflowRegistry(`/`build_handlers()` 调用。P0-1 仅"库级 + 条件分支"闭合。
- policy 仍非独立 Deployment（iter5 即存在）。

### D2 核心功能完整度：96%（iter5 96，0）

**给分依据**

1. **主链路全绿**：默认全量 3130 passed / 39 skipped / 0 failed；真实 PG/Redis 集成 3162 passed（2 红为测试陈旧，见 §0.3）。
2. **API 40→100%**：13 个"前端调用但后端缺失"端点全部补齐并纳入共享契约测试（§4）。
3. **135 工作流可加载且可在真实引擎+真实 handler 下执行**：`test_registry_loads_all_135_and_forces_explicit_dependencies`（len==135）、`test_every_workflow_context_ref_is_executable`、`test_every_shared_step_produces_its_declared_outputs`、`test_shared_engine_runs_us301_with_real_handlers`、`test_shared_engine_runs_us401_with_real_handlers` 全过（40/40）。
4. 154 项异常中 workflow-security 的 P0-2/3/4/5/6/7 均有对应负向测试（§6）。

**扣分缺口**

- **"135 工作流可执行"仅为测试级**：生产 runner/agent-runtime 入口未接线（§5）。若以"部署后提交 workflow 任务即执行"为验收口径，此项**未达成**。评审按 rubric D2（US-001..028 + N-001）给分；但产品阶段的"135 生产可执行"必须补接线。
- 计划/分发仍是 TaskDetail 内嵌视图；review workbench（spec 15 P0）**未实现**（无 `/api/v1/review/*` 路由、无 `/review` 页面），属产品阶段待办。

### D3 规模与性能：90%（iter5 90，0，真实 10k 未实跑，按上限裁定）

**给分依据（仍成立、本轮未复跑）**

- `/tmp/tidal-scale-evidence/`：3 节点 kind + Kueue v0.11.1，**1000 真实 Job 1000/1000、0 失/0 丢/0 重**；**600 Kueue Job 600/600、0 丢**；配额准入/借调/抢占/HoldAndDrain 全 PASS；控制面写放大 21.76 写/Job、etcd WAL fsync p99 156ms（共享盘下界）。
- `/tmp/tidal-dr-evidence/`：pg-failover RTO 2.997s/RPO 0（284/284）。

**扣分缺口与上限**

- **真实 10k 同时运行未做**——rubric D3 首要评估点未达成。用户已给定上限 90，本轮不突破。
- 单宿主 Docker/共享盘使 RTO/fsync 为下界；Kueue 200 Pod/波曾 leader lost（68s 恢复）。

### D4 安全与隔离：96%（iter5 96，0；含金量提高）

**给分依据（本轮 P0 闭合，详见 §6）**

1. **P0-3 gVisor 不降级**：`sandbox.classify_trust` 新增 `workflow: WorkflowDef` 参数；`UNTRUSTED_WORKFLOW_STEPS={CODE_RUN,GIT_PUSH,FILE_SYNC}`、`UNTRUSTED_WORKFLOW_CLEARANCE={L3,L4}` → review/doc 工作流含 `code_run` 也强制 untrusted；`launcher.py:114` 传入 `_workflow_for(task)`。`test_audit_runner.py:429-440` 验证 REVIEW/DOC+code_run → untrusted。
2. **P0-4 服务端分级不可下调**：`governance.resolve_data_level` + `test_requested_level_cannot_downgrade_template_baseline`、`test_submission_rejects_data_level_downgrade`；`Task.data_level/zone/project_id/org_unit_id` 已入库（`pg_schema.py:196-201` + `test_task_abac_roundtrip...`）。
3. **P0-7 L4 禁导出**：`tidal/workflow.py:371-381` 同时校验 `distribution` 与 `step.type∈{GIT_PUSH,FILE_SYNC}`；`validate_workflow_params` 拒绝 `distribution/data_level/zone/context_refs` 覆盖；`test_submission_rejects_l4_exports_and_undeclared_distribution`、`test_submission_params_cannot_override_routing_fields`。
4. **P0-6 审批**：`sign_approval_token`/`verify_approval_token`（HMAC+绑定+过期）、`FileApprovalStore`（原子写、跨实例）、`test_l4_workflows_have_dual_control_approval`；3 个 L4 定义已补双人审批门（US-330/331/332.yaml）。
5. **域/网关安全修复**：租约吊销不被续租复活（严格 `status IN(active,renewed) AND renew_count=expected`，`test_lease_revoke_cannot_be_resurrected_by_renew` 真实 PG）；egress 身份改签名 JWT（伪造头被拒）；mcp 审批 token 校验 `sub`；`tools/list` 运行期 SSRF 复核；SSE 非 dict 结果包裹脱敏；mcp 流式调用"首字节前写起始审计 + finally 补记"。
6. **默认安全拓扑**（render+测试）：Vault KMS（拒 dev key、轮换 CronJob）、PG+MinIO COMPLIANCE 双层 WORM（1095 天）、egress 启动自检、RPZ、RuntimeClass gvisor（本轮新增模板）。

**扣分缺口**

- kind 无 KVM，逃逸仍 ptrace；无 NetworkPolicy 横向实测；Vault 为软件 transit 非 HSM。
- 并非所有 P2/P3（如跨域流动矩阵 `check_flow` 调用、HostPolicy 默认）均需生产验证，但已不影响 P0 结论。

### D5 企业集成：95%（iter5 95，0）

- **给分**：SCIM 2.0 Users（create/patch/delete/分页/幂等）、org_unit API、Harbor imagePullSecrets、OAuth2 SSO、层级配额仍生效。
- **缺口（未变）**：41 个 MCP 连接器仍为 `CatalogConnector` 目录元数据（`mcp_catalog.py` 无 GitLab/Jenkins/Jira/飞书/企微真实 adapter 契约）；SCIM 仅 Users、限流/幂等仍进程内；Harbor 仅 imagePullSecrets。

### D6 数据主权：96%（iter5 96，0）

- **给分**：默认 RPZ Deployment + DNS-only NP、默认 egress 网关（启动自检/deny DoH·DoT/审计）、模型网关主权自检 ON/离线 env、气隙 A/B/C；渲染期外部端点 fail-closed。
- **缺口**：无零外连抓包/气隙导入实操；Alertmanager/Grafana 仍不在 Helm。

### D7 可观测与运维：96%（iter5 96，0）

- **给分**：默认 CNPG 3 副本/Pooler 2/每日+每月备份；LGTM/Alertmanager；`reports/dr/cnpg-failover-pgbouncer.json`（failover RTO **2.215s**、端到端 **15.44s**、RPO 0：773/773）；deploy 189 通过（promtool 结构校验）。
- **缺口**：**CNPG operator 级 failover/fencing/Pooler 自动重连未演练**；Alertmanager/Grafana 不在 Helm；本机 promtool 缺失（4 项跳过）。

### D8 工程质量：95%（iter5 96，-1）

**给分依据**

- ruff 0.17.6 两端全绿；默认全量 3130/39/0；deploy 189/8；console 34 文件/181 用例全绿；新增约 237 个 audit 回归 test 函数（domain/scheduling/gateways/model/mcp/egress/distributor/changeset/notifier/vault/runner/watchdog）。
- 修复集中且可追溯到 file:line；不可变模型、frozen/`with_*` 模式保持。

**扣分缺口**

- **真实 PG 集成 2 红**（§0.3）：一为测试陈旧（policy default）、一为修复引入的固定时钟 CAS 回归（changeset）。这正是"评审闭环"未完全闭合的证据。
- CI 未在 GitHub 云端真跑；promtool 本地缺失；未重测覆盖率。

### D9 文档与 Spec：93%（iter5 93，0）

- **给分**：新增 `13a-mfg-workflows.md`、`13b-rnd-workflows.md`、`15-review-workbench.md`；新增 4 份逻辑审计 + 本报告。
- **缺口**：`README.md` 仍写"迭代 4 93.6 / 2629 通过 / 控制台 136 / 500 Job / Spec 01–11"；`MATURITY.md §三` 无 iter6 行；无 iter5/iter6 ADR；`07-runbook.md` 仍无 KMS/Vault、egress、RPZ 的生产启用步骤。文档回写这一 iter5 缺口**未闭合**。

### D10 结果分发与结算：96%（iter5 95，+1）

**给分依据**

1. 分发持久化：`PgChangesetStore`（计划/变更集 CAS）、`ObjectFileStore(S3)` 取代内存；`test_json_distribution_store_survives_restart`、`test_persisted_preview_is_executable_after_restart`。
2. 外部 file_sync 真实 PUT 到 host（`filesync.py:178-186`），无 adapter 时明确失败而非伪报 delivered（`test_external_file_sync_without_adapter_fails_instead_of_faking_delivery`）。
3. **凭据 branch scope 强制**：`changeset.py:_target_in_scope`（head+base），`test_plan_rejects_head_branch_outside_credential_scope`、`test_execute_one_fails_out_of_scope_with_zero_network_calls`；MR 重试不重推（`test_merge_request_retry_does_not_push_again`）。
4. Webhook/notifier `trust_env=False`、digest 无 force-push、SSRF 修正；BU chargeback + 真实本地 Git 仍成立；API 对齐使结算/chargeback 视图可用。

**扣分缺口**

- 无云端 Git provider（GitHub/GitLab HTTP）契约；计价仍静态、无成本中心二次分摊。

---

## 3. 154 项异常修复核对（抽查）

| 审计 | 总数(P0/P1/P2/P3) | 抽查结论 | 关键证据 |
|---|---|---|---|
| domain | 37 (3/6/18/10) | P0-1/2/3 **真修**；提交自述 35/37（余 2 为 P3 级，未逐一核验） | `pg_lease.py` 严格 CAS；`pg_schema.py` 补 `org_unit_id/data_level/zone/project_id/storage_gb/...`；`test_lease_revoke_cannot_be_resurrected_by_renew`、`test_tenant_governance_and_quota_roundtrip`、`test_task_abac_roundtrip...`（真实 PG） |
| scheduling | 30 (2/9/12/7) | P0-1/2 **真修**；P1 多修 | `sql.py:157` CAS `updated_at=now()`（DB 时钟）；`loop_phases.py:164` 每周期 `reclaim_expired`；`test_scheduler_cas_and_reclaim_on_real_postgres`、`test_reclaim_expired_runs_every_cycle`；heartbeat 补 checkpoint_uri |
| gateways | 43 (2/11/18/12) | P0-1/2 **真修**；P1 大面积修 | branch scope 强制 + 零网络调用；mcp 流式起始审计 + finally；`modelgateway` 流式 4xx/5xx、half-open、auth 记账、canonical model、tvk 认证、SSE 脱敏；`distributor` S3 持久化/外部 file_sync/SSRF；对应 15+10+9+15+7+5 回归测试 |
| workflow-security | 44 (7/15/15/7) | P0-2..7 **真修**；**P0-1 部分** | 40/40 契约测试；但生产入口未接线（§5） |

**P0 闭合矩阵（14 个 P0）**：domain 3/3、scheduling 2/2、gateways 2/2 全闭合；workflow 6/7 闭合，**P0-1（引擎接入生产）部分闭合**。

---

## 4. API 对齐 40%→100% 核对

- **13 个"前端调用/后端缺失"端点全部实现**：`/auth/refresh`、`/auth/logout`、`/auth/me`、`/tasks/{id}/events`、`/logs`、`/logs/download`、`/artifacts`、`/artifacts/sign`、`/uploads`、`/tidal/headroom`、`/tidal/metrics`、`/usage/top`、`PATCH /tenants/{id}/quota`、`/settlements/{id}/events`（`tasks.py:196-298`、`uploads.py`、`auth.py:89-215`、`tidal_status.py`、`usage.py:82`、`tenants.py:93`、`settlements.py:137`）。
- **契约三方一致**：`console/tests/contract/api-contract.json`（43 端点）+ Python `test_api_contract_alignment.py`（5 passed）+ `test_openapi_snapshot_matches_console_mock`（FastAPI spec == MSW 快照）。
- **关键 P0 形状已修**：`dev-login` 返回 access/refresh token、`/me` 路径与字段、`/tidal/status` 分层结构、`/templates` DTO、`/mcp/catalog` 返回数组、`POST /auth/pats` 返回 `{token,pat}`、幂等冲突 `IDEMPOTENCY_CONFLICT` + details。

> 结论：API 对齐在测试层达成 ~100%（43/50 契约化 + 13 缺失端点补齐）；未覆盖的少量内部/管理面端点按设计不计。

---

## 5. 135 工作流可执行性核对（**关键缺口**）

**已证（测试级）**：`agent-runtime/tests/test_workflow_contract_fixes.py` 40/40 通过——加载全部 135 定义（`len==135`）、逐一校验 `context_refs` 可执行、每个共享步骤产出声明输出、真实引擎+真实 handler 跑 US-301/US-401、L4 双人审批、分级不可下调、L4 禁导出、bare-kind 补全。

**未证（生产级）——评审核心发现**：

1. `platform/services/runner/main.py:112`：`runtime = build_production_runtime(settings)`，**未传入** `workflow_catalog`/`workflow_handlers`，故 `workflow_runner` 恒为 `None`，`reconciler.on_admitted` 分支不触发。
2. `agent-runtime/tidal_runtime/main.py:189-192`：仍 `register_all()` → `get_handler(spec.task_type)` 执行 legacy 单 handler（code_dev/review/doc/...），**不加载 WorkflowRegistry、不跑 DAG**。
3. 全仓非测试代码**无** `WorkflowRegistry(`、`WorkflowCatalog(`、`build_handlers()` 的生产调用；`deploy/` 无相关 env。

> **判定**：审计 P0-1（"引擎与注册表未接入任何生产路径，135 工作流实际不可执行"）为**部分闭合**。本轮把"可加载/可测试执行"做扎实了，但"部署后真实执行"仍缺一步：在 runner 或 agent-runtime 生产入口构造 `WorkflowRegistry.load(domain_handlers=…)` + `build_handlers(...)` 并注入 `build_production_runtime`（或由 Job 内 runtime 入口加载）。**这是本轮"135 工作流可执行"目标的最后一块拼图。**

---

## 6. 安全 P0 闭合与默认安全拓扑

- **gVisor 强制（含工作流感知）**：真实 runsc `release-20250820.0`、RuntimeClass `gvisor`、`io.containerd.runsc.v1`、`/proc/version` 4.4.0；逃逸演练 **9 向量 blocked / 0 escaped**（runc 基线 1 escaped）（`/tmp/tidal-dr-evidence/{gvisor-kind,escape-drill}.json`）。本轮补 `RuntimeClass/tidal-gvisor` 到默认 Helm。
- **数据分级不可下调 / L4 禁导出 / 审批持久化**：见 §2 D4。
- **默认 Helm 渲染（89 docs）**：`Deployment/tidal-dns-rpz`、`Deployment+Service/tidal-egress-gateway`、`CronJob/tidal-kms-rotate`、`Job/tidal-worm-init`、`Cluster+Pooler+ScheduledBackup×2/tidal-pg*`、`RuntimeClass gvisor`、Kueue CRD/RBAC；env 含 `TIDAL_KMS_PROVIDER=vault`、`TIDAL_AUDIT_WORM_LOCK_MODE=COMPLIANCE`、`TIDAL_AUDIT_WORM_RETENTION_DAYS=1095`、`TIDAL_EGRESS_STARTUP_CHECK`、`TIDAL_MGW_SOVEREIGNTY_STARTUP_CHECK`。
- **审计链 fail-closed**：mcp 流式起始审计先于首字节；egress `_finalize` 审计异常转 deny；WORM/Merkle/KMS 版本内嵌可验旧签名。

---

## 7. 真实集群/容器证据（iter4/5，未复跑，仍有效）

| 项 | 数字 | 产物 |
|---|---|---|
| gVisor 真实隔离 | runsc release-20250820.0；Pod Succeeded；dmesg "Starting gVisor" | `/tmp/tidal-dr-evidence/gvisor-kind.json` |
| gVisor 逃逸演练 | 9 blocked / 0 escaped；runc 1 escaped | `escape-drill.json` |
| PG async failover | RTO 2.997s，RPO 0（284/284） | `pg-failover.json` |
| PG PITR | RTO 2.133s，e2e 7.625s，RPO 0 rows/0.141s，101/101，0 后置 | `pg-pitr.json` |
| pgBouncer 重连 | failover 2.215s，e2e 15.44s，RPO 0（773/773） | `reports/dr/cnpg-failover-pgbouncer.json` |
| 多节点规模 | 1000 Job 0 丢/0 重；600 Kueue Job 0 丢；配额/借调/抢占/HoldAndDrain PASS | `/tmp/tidal-scale-evidence/` |

**限制**：真实 10k 未跑；CNPG operator 未演练；单宿主 Docker。

---

## 8. 与 iter5 对比

| 维度 | 基线 | iter2 | iter3 | iter4 | iter5 | iter6 | 本轮关键变化 |
|---|---:|---:|---:|---:|---:|---:|---|
| D1 | 86 | 91 | 94 | 95 | 96 | **96** | 引擎库/协议+154 修复；生产宿主仍缺 |
| D2 | 82 | 92 | 93 | 95 | 96 | **96** | API 100%+135 测试级执行；生产接线缺 |
| D3 | 73 | 80 | 86 | 90 | 90 | **90** | 无新增；10k 仍未跑 |
| D4 | 78 | 84 | 92 | 95 | 96 | **96** | 4 个安全 P0 真闭合，含金量提高 |
| D5 | 65 | 88 | 92 | 92 | 95 | **95** | 连接器/SCIM/Harbor 未变 |
| D6 | 50 | 85 | 86 | 93 | 96 | **96** | 无新增 |
| D7 | 67 | 80 | 89 | 95 | 96 | **96** | CNPG operator 仍未演练 |
| D8 | 86 | 91 | 94 | 93 | 96 | **95** | 默认/控制台绿；真实 PG 2 红 |
| D9 | 84 | 88 | 88 | 93 | 93 | **93** | 新增 spec；顶层文档仍陈旧 |
| D10 | 78 | 89 | 89 | 93 | 95 | **96** | 分发持久化/外部 file_sync/branch scope |
| **整体** | **75.2** | **86.8** | **90.9** | **93.6** | **95.1** | **95.06** | **基本持平（-0.06）** |

---

## 9. 剩余缺口排序与修复建议

| # | 缺口 | 影响 | 证据/位置 | 建议 | 优先级 |
|---:|---|---|---|---|---|
| 1 | **135 工作流生产入口未接线** | D1/D2，产品阶段阻断 | `runner/main.py:112`、`agent-runtime/main.py:189` | 在 runner 或 Job runtime 构造 `WorkflowRegistry.load(domain_handlers=…)`+`build_handlers(...)` 注入 `build_production_runtime`；补"提交 workflow 任务→真实 Job→DAG 执行"端到端测试 | **P0（产品阶段）** |
| 2 | **真实 PG 集成 2 红** | D8 | `test_pg_scheduling_policy`、`test_pg_changeset_e2e` | 更新 policy 测试为"无行→default_policy()"；changeset 测试在两次 save 间推进 `Clock`（或改用 version 列做 CAS） | **P0（工程质量）** |
| 3 | 真实 10k 未实跑 | D3 | 1000/600+外推 | kubemark/100–200 节点预生产跑 10k 排队+1k 运行 | P1（用户已接受 D3=90） |
| 4 | 文档回写 | D9 | README:12-26/39-41；MATURITY §三；runbook §4 | 更新 3130/181/1000+600/spec 01–15/iter6；补 ADR-016；补 KMS/egress/RPZ 启用步骤 | P1 |
| 5 | 41 连接器仍目录；SCIM Groups/跨副本；Harbor 扫描 | D5 | `mcp_catalog.py`；`scim.py` app.state | 5 个 P0 连接器真实 adapter；SCIM 共享限流/幂等 + Groups/Bulk | P2 |
| 6 | CNPG operator / AM·Grafana Helm | D7 | `scripts/dr/cnpg_drill.sh`；templates 无 AM/Grafana | operator 级实例重建/fencing；Helm 化告警栈 | P2 |
| 7 | 云端 Git / 动态计价 | D10 | `gitlocal.py`；静态单价 | GitHub/GitLab HTTP 契约；配置化单价+成本中心 | P2 |
| 8 | KVM/NP 横向/零外连抓包 | D4/D6 | kind 无 KVM | 生产 containerd+KVM 复验；NP 横向+egress 抓包 | P2 |
| 9 | Review Workbench（spec 15 P0）未实现 | D2/D9（产品） | 无 `/review` 路由/页面 | 按 spec 15 实现待审队列/采纳/驳回/反馈 | P1（产品阶段） |

---

## 10. 反 inflate 上限与"不得宣称"清单

| 维度 | 上限理由 | 本轮证据 | 裁定 |
|---|---|---|---|
| D3 | 无真实 10k | 1000+600 真实 Job、外推 | **维持 90**（用户裁定） |
| D7 | CNPG operator 未演练 | 原生 failover/PITR/pgBouncer RTO·RPO | 96（operator 未验） |
| D4 | KVM/NP/HSM 未验 | 真实 runsc+逃逸 9/9+P0 闭合 | 96 |
| D8 | 真实 PG 2 红、CI 未云端跑 | 默认/控制台/deploy 绿 | 95 |

**本轮仍不得宣称**：

1. "135 个工作流生产可执行"——仅测试级，生产入口未接线。
2. "真实 10k 同时运行"——未做。
3. "CNPG operator 自动 failover/fencing"——未演练。
4. "41 个 MCP 连接器可用"——仍目录元数据。
5. "云端 CI 全绿/镜像已构建"——未在 GitHub/本地重构建。
6. "真实 PG 集成全绿"——2 个确定性红测。
7. "KVM 级沙箱逃逸防护"——kind 无 KVM，ptrace。
8. "SCIM Groups/Bulk 与跨副本幂等"——未实现。
9. "Harbor 项目/扫描/cosign 门禁"——仅 imagePullSecrets。
10. "Review Workbench 已上线"——仅 spec。

---

## 11. 结论与停止条件判定

本轮是一次**高质量的"逻辑审计闭环 + API 对齐 + 工作流契约修复"迭代**：154 项异常中 152 项有回归测试、14 个 P0 中 13 个真闭合（含 gVisor 工作流降级、分级绕过、L4 导出、审批持久化、租约 CAS、真实 PG 治理字段往返、调度 CAS+reclaim、branch scope、mcp 流式审计）；API 从 40% 对齐到 ~100%；135 个工作流在真实引擎+真实 handler 下可加载执行；安全默认拓扑保持 render+测试取证。**这些都是可复现的真实改进，而非文档自述。**

但本轮也**没有把 iter5 的 95.1 推高**，原因有三：(1) 135 工作流的**生产入口未接线**，"可执行"停在测试级；(2) **真实 PG 集成 2 个确定性红测**（测试陈旧 + 固定时钟 CAS 回归），"0 failed"只对默认无 DSN 运行成立；(3) 文档回写未做。因此整体 **95.06（≈95.1）**，与 iter5 基本持平。

**停止条件判定（按 MATURITY.md 10 维 rubric）：整体 95.06 ≥ 95，达成（临界）。** 需要诚实说明：

- 若用户将"135 工作流生产可执行"纳入停止条件（本轮任务标题如此表述），则**该条件尚未满足**——最后缺口是 §9 #1（生产入口接线）。
- 若严格以真实 PG 集成全绿为工程质量门槛，则 §9 #2（2 个红测）需先修。
- 若用户接受 iter5 的 D3=90 口径且按 rubric 评分，则本轮维持 ≥95，可宣布成熟度停止条件（技术平台维度）达成。

**建议**：在宣布最终停止前，先闭合 §9 #1（生产接线）+ #2（2 红测）+ #4（文档回写），可将 D1/D2/D8/D9 各提升 1–2 分，使整体达到 96+ 的舒适边际；否则 95.06 属"临界达成"，下一次更严格口径的评审有回落至 94.9 的风险。

---

## 附录 A：本轮实测输出摘要

```
baseline: 6bdb2f7 (clean tree)
default suite (no DSN): 3130 passed, 39 skipped, 0 failed (84.92s)
real PG/Redis suite:    3162 passed, 5 skipped, 2 failed (80.28s)
  FAIL test_pg_scheduling_policy::test_policy_roundtrip_and_version_fence (stale: load()->default_policy)
  FAIL test_pg_changeset_e2e::test_preview_partial_reconcile_survives_service_restart (fixed clock vs strict CAS)
workflow contract:      40 passed (135 defs load; real engine US-301/US-401)
api contract:           5 passed (OpenAPI snapshot == MSW)
deploy:                 189 passed, 8 skipped (promtool/live env)
ruff 0.17.6:            All checks passed (platform + repo root)
helm default:           89 docs; KMS vault / WORM COMPLIANCE 1095 / egress / RPZ / kms-rotate / worm-init /
                        pg cluster+pooler+daily+monthly / RuntimeClass gvisor / Kueue
console:                34 files / 181 tests passed (309.77s); build exit 0 (tsc -b && vite build, 17.88s)
cluster evidence:       runsc release-20250820.0; escape 9/0; failover RTO 2.997s RPO 0;
                        PITR RTO 2.133s RPO 0; pgbouncer 2.215s/15.44s RPO 0(773/773)
```

## 附录 B：关键证据索引

| 主题 | 文件/测试 |
|---|---|
| 域 CAS/持久化 | `tidal/adapters/pg_lease.py`、`pg_schema.py`、`tests/integration/test_pg_domain_audit_roundtrip.py`、`tests/unit/domain/test_domain_audit_regressions.py` |
| 调度 CAS/reclaim | `services/scheduler/sql.py:157`、`services/scheduler/loop_phases.py:164`、`tests/integration/test_pg_integration.py:288`、`tests/unit/scheduler/test_audit_scheduling.py` |
| 网关安全/分发 | `services/modelgateway/{auth,circuit,proxy,service}.py`、`services/mcpgateway/{delivery,pipeline,policy}.py`、`services/egressgateway/{proxy,fqdn}.py`、`services/distributor/{changeset,filesync,executor}.py`、对应 `test_audit_regressions.py` |
| 工作流契约 | `agent-runtime/tidal_runtime/{workflow_registry,step_handlers/*}.py`、`platform/services/runner/workflow_engine.py`、`agent-runtime/tests/test_workflow_contract_fixes.py` |
| gVisor | `services/runner/sandbox.py`、`services/runner/launcher.py:114`、`tests/unit/runner/test_audit_runner.py:429`、`deploy/helm/.../templates/runtimeclass-gvisor.yaml` |
| API 对齐 | `console/tests/contract/api-contract.json`、`platform/tests/unit/apiserver/test_api_contract_alignment.py`、`services/apiserver/routers/*.py` |
| 生产接线缺口 | `platform/services/runner/main.py:112`、`agent-runtime/tidal_runtime/main.py:189`、`platform/services/wiring/production.py:273-441` |
| 集群证据 | `/tmp/tidal-dr-evidence/*.json`、`/tmp/tidal-scale-evidence/*`、`reports/dr/cnpg-failover-pgbouncer.json` |
| 文档缺口 | `README.md:12-26`、`plans/MATURITY.md §三`、`plans/specs/07-runbook.md` |