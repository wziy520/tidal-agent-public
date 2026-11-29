# TidalAgent 迭代 2 独立复评（Iteration 2 Review）

> 评审角色：独立成熟度评审专家（fresh eyes，未参与实现，与基线评审相互独立）
> 评审日期：2026-11-22 ｜ 代码基线：`84f4b43 feat: E6a console self-service MCP config + PAT management + API docs`
> 评分基准：`plans/MATURITY.md`（10 维权重合计 100，停止条件 ≥95，反 inflate 规则）
> 对比基线：`plans/reviews/baseline-review.md`（75.2）
> 真实基础设施证据：`plans/reviews/infra-verification.md`（PG 10 / Redis 4 / kind K8s Job 链路）
> 本轮结论：**整体 86.8 / 100，未达到 95 停止条件**。企业纵深（D5 +23、D6 +35）与主链路生产装配提升显著；
> 但 ABAC 默认 shadow 且两个 PEP 未接线、配额树/命名空间池未进入生产路径、WORM 与审批仓仍为内存实现、
> 真实 10k/DR 演练/gVisor 仍缺，构成 95 前的硬天花板。

---

## 0. 评审方法与反 inflate 声明

本次复评不接受“文档自述/提交信息自述”作为能力证据。所有给分必须能落到以下三类之一：
**可执行测试名、可定位代码路径、可复现命令输出**。凡只有模板/渲染而无真实运行时证据的能力，
按 `MATURITY.md` 的反 inflate 规则处理：未经真实集群验证的维度上限 80%，除非同时具备
fake-first 覆盖、runbook 明确清单与 fail-closed 降级论证。

本轮统一复跑：

```bash
# 1) 全量平台测试
cd platform && .venv/bin/python -m pytest tests -p no:warnings
# 结果：2510 collected，2486 passed，24 skipped，0 failed（exit 0）

# 2) 覆盖率
.venv/bin/python -m coverage run --source=tidal,services -m pytest tests -p no:warnings -q
.venv/bin/coverage report
# 结果：TOTAL 24527 statements，1836 missed，93%

# 3) 真实 PG/Redis 集成
TIDAL_TEST_PG_DSN=postgresql+asyncpg://postgres:tidal@localhost:55432/tidal \
TIDAL_TEST_REDIS_URL=redis://localhost:56379/0 \
.venv/bin/python -m pytest tests -m integration -q
# 结果：23 passed，1 skipped（K8s 用例默认门控）

# 4) 真实 kind 集群
NO_PROXY=127.0.0.1,localhost TIDAL_TEST_K8S=1 \
.venv/bin/python -m pytest tests/integration/test_k8s_gateway_real.py -q
# 结果：1 passed（真实 API：冷启动读、具名 SSA、get、list、delete）

# 5) 静态检查
platform/.venv/bin/ruff check .
# 结果：Found 3 errors（scripts/sdk_example.py：EXE001/RUF100/I001）

# 6) 部署
PYTHONPATH=platform platform/.venv/bin/python -m pytest deploy/tests -q
# 结果：160 passed，4 skipped（promtool 未安装）

/tmp/helm-dl/darwin-amd64/helm template tidal deploy/helm/tidal-agent
# 结果：exit 0，82 个 YAML 文档；kubectl kustomize prod exit 0

# 7) 控制台
cd console && npx vitest run && npm run build
# 结果：25 test files / 136 tests passed；tsc + vite build 成功
```

**取证限制**：
1. `helm` 与 `promtool` 未在 PATH 中；本次使用 `/tmp/helm-dl/darwin-amd64/helm v3.16.4` 完成渲染，
   `promtool` 缺失导致规则仅做 YAML 结构校验（4 个 skip）。
2. 真实 PG（`tidal-pg:55432`）、Redis（`tidal-redis:56379`）、kind（`tidal-control-plane:v1.31.0`）均在运行，
   本轮复跑了集成与 K8s 用例；K8s 用例必须清除 `https_proxy` 并设置 `NO_PROXY`，否则 aiohttp 会把
   127.0.0.1 也送到代理（这是运维注意事项，不是代码缺陷）。
3. 无真实 10k 控制面压测报告、无真实 DR 演练记录、无 gVisor 运行时节点；相关维度按规则限分。

---

## 1. 十维评分表

| 维度 | 权重 | 得分 | 加权 | 基线 | Δ | 一句话结论 |
|---|---:|---:|---:|---:|---:|---|
| D1 架构与设计 | 12 | 91% | 10.92 | 86 | +5 | 纯域模型/端口/组合根继续扎实，市场借鉴大面积吸收；但存在“实现了未接线”的集成债 |
| D2 核心功能 | 14 | 92% | 12.88 | 82 | +10 | E6 三方式自助、500 repo changeset、runner 生产入口全部落地；Helm runner 入口与计划页仍缺 |
| D3 规模与性能 | 10 | 80% | 8.00 | 73 | +7 | 真实 PG 队列/Redis/kind Job 已证；无真实 10k 与多节点 Kueue，上限未解除 |
| D4 安全与隔离 | 16 | 84% | 13.44 | 78 | +6 | ABAC 四 PEP、lease、预算 fail-closed、Merkle 均真实；但默认 shadow、PEP-3/4 未接线、WORM 内存 |
| D5 企业集成 | 12 | 88% | 10.56 | 65 | +23 | 层级租户/SCIM/PAT/MCP 自助完整；配额树与 namespace 池未进入生产执行路径 |
| D6 数据主权 | 8 | 85% | 6.80 | 50 | +35 | 五层 egress/气隙 A-B-C/L1-L4/本地遥测/域内供应链齐备；出口网关只是决策服务、WORM 未接对象锁 |
| D7 可观测与运维 | 10 | 80% | 8.00 | 67 | +13 | CNPG/Sentinel/备份/DR 脚本/12 告警/大盘齐全；无真实 failover/PITR 演练，默认 values 未开 HA |
| D8 工程质量 | 10 | 91% | 9.10 | 86 | +5 | 2510 测试/93% 覆盖/真实集成/控制台 136 用例；ruff 3 错、gateway 默认覆盖 53%、无 CI |
| D9 文档与 Spec | 4 | 88% | 3.52 | 84 | +4 | Spec10/11 与 E5 runbook 充实；基线指出的时间/θ/密度矛盾未修，alembic 陈述仍过时 |
| D10 分发与结算 | 4 | 89% | 3.56 | 78 | +11 | changeset 状态机/preview/partial/reconcile 真实；tokens_out 仍恒 0、无计划控制台 |
| **合计** | **100** |  | **86.8** | **75.2** | **+11.6** | **未达 95；距停止条件 8.2 分** |

---

## 2. 分维详评（给分证据与扣分缺口）

### D1 架构与设计成熟度：91%

**给分依据**

1. **纯域层继续扩展且无 I/O**：新增 `tidal/org.py`（343 行）、`tidal/authz.py`（154 行）、
   `tidal/quota_tree.py`（388 行）、`tidal/sovereignty.py`（522 行）、`tidal/merkle.py`（232 行）、
   `tidal/lease.py`（984 行）、`tidal/changeset.py`（455 行）、`tidal/tenancy.py`（248 行）、
   `tidal/selfservice.py`（172 行），全部 frozen Pydantic、时钟注入、无 I/O；域核心覆盖率
   96%–98%（`coverage report`：org 97%、authz 98%、quota_tree 96%、lease 97%、changeset 98%、tenancy 97%）。
2. **服务边界清晰**：新增 `services/policy/**`（PDP/OPA/bundle/cosign/decision log/explain/四 PEP）、
   `services/egressgateway/**`（FQDN/DLP/TOCTOU/DNS RPZ 语义）、`services/identity_sync/**`
   （SCIM saga/token revoker）、`services/wiring/production.py`（组合根）。
   `services/runner/main.py` 明确 production/memory 两种装配，production 缺依赖即失败。
3. **市场借鉴真实吸收**：B-18 多仓 changeset（`tidal/changeset.py` + `distributor/changeset.py`）、
   B-19 batch spec（`batchspec.py`）、B-21 虚拟密钥（`modelgateway/virtual_keys.py`）、
   B-22 预算 fail-closed/per-model（`budget.py`/`quota.py`）、B-26 lease（`tidal/lease.py`）、
   B-30 OPA 风格 PDP（`policy/pdp.py` 与 Rego 规则表）均已进入代码，而非只停留在调研。
4. **e2e 不是函数直调**：`tests/e2e/test_abac_four_peps.py` 在 ASGI HTTP 上验证 PEP-1/PEP-2/PEP-3/PEP-4；
   `test_runner_production_wiring.py` 经真实 `build_production_runtime` 走 launch→heartbeat→complete；
   `test_multi_repo_changeset.py` 以 500 repo 验证 preview/partial/retry/reconcile。

**扣分缺口**

- **“实现但未接线”的架构债**：`services/mcpgateway/policy_gate.py:20` 的 `ToolPolicyGate` 仅被
  `tests/unit/policy/test_peps.py` 使用，MCP gateway 的 `pipeline.py` 未调用它；同理
  `services/apiserver/data_read_gateway.py:90` 的 `DataReadGateway` 只被单测引用；
  `tidal/quota_tree.py` 只被 `tests/e2e/test_quota_inheritance_e2e.py` 直接构造；
  `services/runner/namespace_pool.py` 的 `NamespacePool` 在 `wiring/production.py:322` 被
  `StaticNamespacePool` 替代。架构上“端口→适配器→组合根”的闭环在这四处断开。
- **policy 服务未作为独立 Deployment 部署**：`services/policy/main.py` 存在，但 Helm 模板中无
  `deployment-policy.yaml`；生产实际走 apiserver/runner 进程内的 `OpaStylePDP`，OPA sidecar/HTTP
  的独立扩展路径未验证。
- **无 CI/镜像构建定义**：仓库只有 `agent-runtime/Dockerfile` 与 `deploy/compose/Dockerfile`，
  没有 apiserver/runner/scheduler 等服务的 Dockerfile 或 CI workflow，Helm 引用的
  `tidal-agent/runner:0.1.0` 镜像如何构建不可审计。

### D2 核心功能完整度：92%

**给分依据**

1. **E6 三方式自助配置完整**：
   - 控制台：`console/src/router.tsx:43-45` 增加 `/mcp`、`/settings/api-keys`、`/api-docs`；
     `McpPage.tsx`（263 行）实现 41 连接器目录、搜索/分类/认证过滤、绑定本人 vault 凭据、工具白名单；
     `ApiKeysPage.tsx`/`ApiDocsPage.tsx` 实现 PAT 生命周期与 Swagger/快速开始。
   - API：`routers/mcp_config.py`（目录/我的连接器/工具发现）、`routers/pats.py`、
     `auth/pat.py`（`pat_<uid>_<random>`，仅存 SHA-256，scope 表 deny-by-default）。
   - AI：`services/apiserver/mcp_tools.py` 注册 `tidal_list_connectors`、`tidal_configure_connector`、
     `tidal_list_my_connectors`、`tidal_manage_credential`、`tidal_create_pat`、`tidal_list_pats`
     等平台 MCP 工具，敏感工具二次确认（`SENSITIVE_TOOLS`）。
   - 测试：`tests/unit/mcp_config/*`（21）、`tests/unit/pats/*`（18）、`tests/e2e/test_selfservice_flow.py`、
     `test_selfservice_pg.py`、`test_selfservice_sdk.py`、`console/tests/mcpPage.test.tsx` 等。
2. **多仓 changeset 真实闭环**：`services/distributor/routes.py:121-242` 暴露
   `POST /api/v1/distribution-plans`、`preview`、`execute`、`cancel`、`reconcile`、
   `POST /api/v1/changesets/{id}/retry`；`tidal/changeset.py` 定义 PlanState/ChangesetState 与
   frozen 迁移；`test_multi_repo_changeset.py:66` 断言 500 repo 的 preview 零写入、partial、
   逐 repo retry、reconcile 收敛；`test_pg_changeset_e2e.py` 验证真实 PG 下服务重启后状态不丢。
3. **runner 生产装配恢复**：`services/runner/main.py` 默认 production，调用
   `build_production_runtime`；`compose/docker-compose.yml:159-184` 显式
   `python -m services.runner.main` 且依赖 PG/MinIO 健康；`runner_assembly/test_production_wiring.py`
   覆盖“无 None 依赖/拒绝 memory 仓/拒绝 memory 模式/拒绝 latest 镜像/依赖表 ready”。
4. **主链路 e2e 未回归**：`test_main_flow.py`、`test_branches.py`、`test_http_job_control.py`、
   `test_distribution_flow.py`、`test_settlement_flow.py` 全绿。

**扣分缺口**

- **Helm 的 runner Deployment 未覆写 command/args**：`deploy/helm/tidal-agent/templates/deployment-runner.yaml`
  只有一行 include；`_helpers.tpl` 的通用容器模板不含 `command`。渲染后的 runner 容器（`helm template`
  第 694 行附近）确实没有 `command`，只能依赖镜像 entrypoint。Spec10 §5.2.3/E4-T9 要求
  “Helm 覆写 command/args + helm test launch/cancel”，未完成。compose 路径正确，但集群路径不可证。
- **控制台无 changeset/plan 页面**：`console/src` 无 `distribution-plans` 相关调用；
  用户只能通过 API 使用 500 repo 能力，“哪些成功/失败/为什么”的 UI 未落地（Spec10 §5.2.1 第 4 点）。
- **PEP-3 工具调用未走 ABAC gate**：MCP gateway 仍只做原有工具等级/参数约束/钉住，
  `ToolPolicyGate` 未进入 `pipeline.call()`；E6 的“任务选用 MCP 工具”只校验 owner + allowed_tools，
  不校验项目/密级/跨 BU。功能可用，但“四决策点”在工具面只完成了凭据面。
- **usage 的 `tokens_out` 仍恒 0**：`services/apiserver/services/usage_service.py:98`，
  E3-T「成本归因」未闭环（见 D10）。

### D3 规模与性能：80%（上限未解除）

**给分依据**

- **真实 PG 队列**：本轮用 `TIDAL_TEST_PG_DSN` 复跑 23 个集成用例，包含
  `test_skip_locked_never_hands_out_the_same_entry`（50 任务/10 并发零重复）、
  `test_queue_two_phase_position_depth_requeue`、`test_audit_chain_and_tamper_detection`、
  `test_create_schema_idempotent`、`test_pg__optimistic_lock` 等；真实 PG 队列语义已从“skip”变为“passed”。
- **真实 Redis**：`test_lock_has_single_holder_across_clients`、`test_fence_is_monotonic_across_clients`、
  `test_token_bucket_drains_then_refills` 等 4 条通过；分布式锁/fence/令牌桶的 Lua 语义真实。
- **真实 kind K8s**：`tests/integration/test_k8s_gateway_real.py` 在 `TIDAL_TEST_K8S=1` + `NO_PROXY`
  下通过：冷启动 `get_job/count_nodes/runtimeclass_exists`、具名资源 SSA、幂等 SSA、`get_object`、
  `list_managed`、`delete_object` 全部走真实 kube-apiserver。`infra-verification.md` 另记录了
  renderer→SSA→Job Complete→ConfigMap 校验→Running/删除 的完整生命周期（自定义脚本，未入库复跑）。
- **20k fake-first soak**：`deploy/tests/test_loadgen_sim.py::test_10k_soak` 仍通过，
  断言 20,000 提交、队列深度 ≥10k、p95<10s、p99<30s、恢复率 ≥0.99；`scripts/loadgen/cli.py`
  提供 `--mode real` 与 Prometheus/PG collector，`report.py` 明示 fake 模式不覆盖 Kueue 准入。

**扣分缺口**

- **没有真实 10k 压测报告**：仓库内无 `loadgen-*-real*.json/md`；`scripts/loadgen/report.py:84`
  的“容量五问”仍是问题清单，不是答案。真实 PG `dequeue_batch(500)` 的 p95、连接池、etcd fsync、
  apiserver 100 Pod/s 均未测。
- **多节点/Kueue/Koordinator 未验证**：kind 是单节点 all-in-one，未安装 Kueue，`kueue_enabled` 关闭；
  HoldAndDrain、配额借用、抢占恢复 ≥99% 只在仿真中成立。
- **gVisor 仅 fail-closed，无真实隔离**：kind 节点无 `gvisor` RuntimeClass，只验证了
  “untrusted 渲染注入 runtimeClassName + preflight 拒绝”，未验证 runsc 实际隔离与逃逸防护。
- **按规则本维上限 80%**：fake-first 覆盖 + runbook §7 清单 + 无丢任务论证存在，但缺少真实 10k
  这一核心证据，故上限不解除。给 80% 已是上限值，不是“表现满分”。

### D4 安全与隔离：84%（按例外条款部分解除 80% 上限）

**给分依据（本维证据最硬）**

1. **ABAC 四决策点代码与拒绝语义真实**：
   - `tidal/authz.py` 定义 `DecisionRequest/Decision/PolicyEngine`，`hard_deny` 不可覆盖；
   - `services/policy/pdp.py` 按“硬拒绝（离职/密级/出口管制/zone/L4 egress）→ RBAC→ABAC→动作”顺序，
     单测 `test_pdp.py` 覆盖 `clearance_insufficient`、`export_control`、`zone_mismatch`、
     `l4_cannot_distribute_or_egress`、`need_to_know`、`cross_bu_project_requires_grant`；
   - `test_pep1_api.py` 断言 hard deny 403 且“任务表零新增”，`test_abac_four_peps.py` 在 HTTP 上
     验证 PEP-1/2/4 拒绝发生在任何 manifest/密文之前，PEP-3 拒绝发生在解密与 lease 之前。
2. **凭据三重绑定与 lease**：`tests/unit/distributor/test_security_invariants.py` 六条不变量仍在；
   `tidal/lease.py`（984 行）实现 issue/renew/revoke/revoke_prefix/sweep、TTL ≤ 任务窗口、
   50% 续租、max_renews、跨 owner/窗外/策略拒绝自动吊销、敏感凭据审批（单/双人、超时拒绝、
   单次使用）；`test_lease*.py` 约 40 条，`test_lease_offboarding_e2e.py` 验证离职后 lease/PAT 全量收敛；
   `test_pg_enterprise.py::test_lease_repo_renew_compare_and_set_and_offboard` 在真实 PG 上验证 CAS 续租与吊销。
3. **预算 fail-closed**：`modelgateway/quota.py`/`budget.py` 默认 `fail_mode=closed`，Redis 异常
   `BudgetUnavailable(503)` 且不调用上游；`test_budget_failclosed.py` 覆盖 outage→503→half-open，
   `test_quota.py` 覆盖“超额不扣费”“degrade 到 UsageRepo 仍拒绝”；模型白名单在别名解析后校验，
   `test_alias_cannot_bypass_per_model_budget`、`test_request_cannot_select_deployment_or_upstream` 通过。
4. **审计链**：真实 PG 上 `audit_chain_and_tamper_detection` 通过；`tidal/merkle.py` 实现
   root/proof/verify，`test_merkle.py` 覆盖奇数节点、篡改定位、100 万条 <5s；
   `services/apiserver/audit_anchor.py` 实现 WORM 协议、签名分离、幂等锚定、篡改检测。
5. **沙箱 fail-closed**：`runner/sandbox.py` 对 untrusted 强制 gVisor，RuntimeClass 缺失直接
   `SandboxUnavailable`，绝不回退 runc；真实 K8s preflight 已验证拒绝路径。

**扣分缺口**

- **ABAC 默认不生效**：`tidal/config.py:107` 的 `policy_mode` 默认 `shadow`，且
  `deploy/helm/tidal-agent/templates/configmap-platform.yaml` 与 `values.yaml` **没有任何
  `TIDAL_POLICY_MODE` 设置**（全仓 grep 为空）。这意味着默认 Helm 安装下 PEP-1/2/3/4 只记录
  “would deny”，不阻断；`test_abac_four_peps.py` 是手工构造 `PolicyClient(mode="enforce")`。
  “四决策点真实生效”在当前默认部署中不成立，必须显式设 `enforce` 才成立。
- **PEP-3/PEP-4 未接线**：`ToolPolicyGate` 未被 `mcpgateway/pipeline.py` 调用；
  `DataReadGateway` 未被任何路由/服务调用。工具面的 ABAC 与数据读取的行过滤/列掩码仍是
  “库函数 + 单测”，不是运行时执行点。凭据面（vault.use/lease）已接线，故只说“两个 PEP 半接线”。
- **生产 WORM 是内存实现**：`services/wiring/enterprise.py:143` 在未注入时使用
  `MemoryWormStore()`；仓库只有 Memory/Failing 两种 WormStore，没有 S3/MinIO Object Lock 适配器。
  真实 Helm 有 `minio-worm.yaml` 桶模板，但进程不写它；锚点 root 虽落 PG（`PgAuditAnchorRepo`），
  “WORM/不可删改”证据仍停留在单测。
- **审批仓是内存实现**：`enterprise.py:119` 固定 `MemoryApprovalRepo()`，即使 apiserver 有 PG
  session_factory。默认 2 副本下，副本 A 的审批在副本 B 不可见；重启后 pending 审批丢失。
  这是敏感凭据审批的真实可用性缺陷。
- **签名器不是 KMS**：`enterprise.py:144` 的 `_signer()` 使用 HMAC + `dev_auth_secret` 或进程随机密钥；
  `TIDAL_MERKLE_SIGNING_KEY_REF` 只是标签，没有 KMS/HSM 集成。密钥与审计管理员分离的论证不足。
- **gVisor 真实隔离缺失**：仍无 runsc 节点/逃逸演练；按规则这是本维不能到 90+ 的主因。
- **上限判定**：本维通过反 inflate 例外条款给到 84%——fake-first 覆盖充分（四 PEP/lease/预算/
  WORM 单测）、runbook §7 有真实集群清单、gVisor 缺失时 fail-closed 不降级；但 gVisor 与
  真实网络策略执行未验证，故不给 90+。

### D5 企业集成：88%

**给分依据**

1. **层级租户模型真实**：`tidal/org.py` 定义 `OrgKind`（group/bg/bu/division/dept/section）、
   `OrgUnit`（path/parent/cost_center/data_domain/sovereignty_profile、环检测、kind 层级校验）、
   `Membership`（有效期/状态）、`ProjectGrant`（项目/角色/数据级别/need_to_know/期限）、
   `Clearance`（密级/范围/依据/期限）；`validate_org_tree` 校验重复 id/path、缺失父、kind 非法、路径不一致。
2. **组织 API 与 PG 目录**：`routers/org.py` 暴露 units/members/attributes/grants/clearances；
   `tidal/adapters/pg_org.py` 的 `PgOrgDirectory` 在真实 PG 上完成 org/quota 往返
   （`test_org_directory_round_trip_and_quota`）；`Tenant` additive 字段
   `kind="org_unit"`、`org_unit_id/bu/data_domain/sovereignty_profile` 已加入 `tidal/models.py:189-197`。
3. **SCIM/HR 生命周期**：`services/identity_sync/routes.py` 暴露
   `POST /internal/v1/identity/events` 与 `/reconcile`（服务令牌）；`saga.py` 实现入职/调岗/离职/
   长期休假/孤儿对账，幂等 `event_id`，每步审计；`token_revoker.py` 实现 `revoke_prefix` 与撤销标记；
   `test_lifecycle.py` 覆盖“离职 1 小时内全量失效”“lease sweep 失败仍撤 token”“孤儿 24h 隔离”。
4. **MCP 自助与 PAT**：41 个连接器目录（`services/apiserver/mcp_catalog.py` 41 个 dataclass）、
   用户级 `UserConnectorConfig`（owner 绑定、工具白名单、凭据 purpose=mcp）、
   `PersonalAccessToken`（哈希存储、scope、过期、吊销、离职联动）；
   `test_mcp_config_api.py`/`test_pat_api.py` 覆盖跨用户 403、scope 越权、明文仅一次、
   `test_catalog_lists_41_connectors_with_metadata` 等。
5. **配额树与命名空间池的域实现**：`tidal/quota_tree.py` 实现祖先 min、子超父拒绝、borrow_limit、
   窗口关闭不可借、`reason_chain` 可解释；`tidal/tenancy.py` + `runner/namespace_pool.py` 实现
   acquire/release、warm/cold 水位、5000 上限、per-task SA/NetworkPolicy、dedicated L4 namespace；
   `test_quota_tree.py` 与 `test_namespace_pool.py` 覆盖边界。

**扣分缺口**

1. **配额继承没有进入提交/调度路径**：`QuotaTree` 只在 `tests/e2e/test_quota_inheritance_e2e.py`
   被直接构造；`services/apiserver/services/task_service.py`、`scheduler/admission.py` 均无
   `QuotaTree` 引用。也就是说，“子层超父层 100% 拒绝”目前是域函数测试，不是生产准入行为；
   真实提交仍走 `TenantQuota` 与 Kueue，层级配额不生效。
2. **Namespace 池没有进入生产装配**：`wiring/production.py:322` 默认
   `StaticNamespacePool()`，`namespace_for()` 直接返回 `tenant.namespace`；`runner/namespace_pool.py`
   的池化/上限/回收只在单测与 e2e 域测试中使用。E1-T8 的“30 万员工不建 30 万 namespace”尚未在
   生产路径成立。
3. **Tenant API schema 未开放 org_unit**：`services/apiserver/schemas/tenants.py:35` 仍是
   `Literal["employee","team"]`，模型层已 additive 但 API 创建租户无法选择 `org_unit`（只能直接写库）。
4. **MCP 连接器只有目录元数据，没有 41 个真实 adapter**：`mcp_catalog.py` 提供名称/类别/协议/
   认证模型/工具清单，运行时仍依赖用户手工注册的 mcp-gateway server；GitLab/Jenkins/Jira/飞书/
   企微/Harbor 等具体 adapter 与契约测试未落地（E12/E13 仍缺）。
5. **Harbor 只到配置层**：`values.yaml` 有 `registry.internal/tidal`、`imagePullSecrets`、
   Kyverno 验签模板；无按 BU 建 project、push 即扫描、digest 固定/未签名拒绝的运行时验证。
6. **SCIM 只验内部 saga，未接真实 IdP**：路由与幂等真实，但没有企业 IdP 的 SCIM 2.0 schema
   兼容测试、批量分页、限流与重放演练。

> 结论：D5 的“模型 + API + 单测”非常完整，但“配额/命名空间”两个执行面未接线，故 88% 而不是 93%+。

### D6 数据主权与本地化：85%

**给分依据**

1. **L1–L4 分级与跨域矩阵**：`tidal/sovereignty.py` 定义 `DataClass/ExportControl/
   SovereigntyProfile/FlowDecision`；`check_flow` 覆盖同域、低密级越权、L4 永不出安全区、
   跨 BU 双签、L3 原始数据不得以报告出域、OT→研发仅聚合遥测、公网→办公仅代理等；
   `test_classification.py` 表驱动逐格断言，`test_sovereignty_negative.py` 验证负向路径与审计篡改定位。
2. **五层 egress 生成器**：`services/runner/renders/egress.py` 生成 CiliumClusterwideNetworkPolicy +
   K8s default-deny，显式放行 DNS/NTP/registry/对象存储/gateway/runner，显式 deny
   `169.254.0.0/16` 与 10250/2379/6443，按 BU 标签拒绝跨 BU；`test_egress.py` 覆盖
   “空规则集无效”“deny all 被拒绝”“airgap A 无外部路径”“airgap B 仅白名单 CIDR”
   “airgap C 只读代理”“逃逸尝试被阻断”；`validate_cilium_policy` 对语义陷阱做校验。
3. **出口网关**：`services/egressgateway/policy.py` 实现 FQDN/SNI 白名单、方法/端口、直连 IP 拒绝、
   DoH/DoT 阻断、DNS 二次解析抗 TOCTOU、DLP 扫描、airgap 模式判断、审计 fail-closed
   （`require_audit_sink`）；`test_fqdn_dlp.py`/`test_policy.py` 覆盖解析翻转、元数据 IP、DLP。
4. **气隙 A/B/C 与本地遥测/供应链**：`values-airgap-{a,b,c}.yaml` 与
   `deploy/tests/test_airgap.py` 验证 A 档无 egress gateway/无互联网代理、B 档网关仅域内、
   C 档只读代理；`otel-collector.yaml`/`loki.yaml`/`tempo.yaml` 只配域内 OTLP，
   `test_no_saas_telemetry_exporter_is_rendered` 拦截 SaaS exporter；
   `kyverno/verify-images.yaml` 使用 cosign key mode + digest + SBOM 证明；
   `scripts/airgap/import_bundle.py` 覆盖签名/哈希/4-eyes/蓝绿回退负向路径。
5. **WORM/Merkle**：`tidal/merkle.py` + `audit_anchor.py` 实现每日 root、proof、签名分离、
   Object Lock 协议、删除 payload 保留哈希；`test_audit_anchor.py` 覆盖空日拒绝、断链拒绝、
   WORM 删除/覆盖拒绝、签名/root 篡改检测、100 万条性能。

**扣分缺口**

1. **出口网关是“决策 API”，不是透明代理/唯一出域路径**：`services/egressgateway/routes.py`
   只提供 `/check` 决策与 `/healthz`/`/readyz`，没有 CONNECT/转发实现；Cilium 渲染里
   `egress_gateway_cidr` 是可选放行，但 runner/agent 没有注入 `HTTP(S)_PROXY` 指向网关。
   因此“网关外 egress 连接数为 0”的运行时不变量未成立；当前只能证明“决策引擎会拒绝”。
2. **模型端点启动自检默认关闭**：`services/modelgateway/config.py:66`
   `sovereignty_startup_check=False`，且 Helm 的 configmap/platform values 没有
   `TIDAL_MGW_SOVEREIGNTY_STARTUP_CHECK`（全仓 grep 为空）。`test_airgap_startup_e2e.py`
   手工设 `True` 才能验证“外部端点启动失败”。默认部署仍允许任意 `https://api.openai.com`
   只要 Cilium 放行；这把运行时不变量降级为可选开关。
3. **生产 WORM 未接对象锁**：同上 D4，`MemoryWormStore` 是默认；`minio-worm.yaml` 桶模板没有
   S3 适配器消费，`TIDAL_AUDIT_WORM_BUCKET` 只是配置标签。
4. **DNS RPZ 未应用到集群解析器**：`dns-rpz.yaml` 生成 CoreDNS Corefile + rpz.db 的 ConfigMap，
   但没有任何 Deployment/ DaemonSet 挂载它；`grep tidal-dns-rpz` 只命中定义本身。要生效需
   人工替换集群 CoreDNS，runbook 未给出步骤。
5. **本地遥测只到模板**：Loki/Tempo/OTel 的 StatefulSet/DaemonSet 模板存在，未在 kind 或预发
   实际启动；“零外部连接”抓包脚本 `test_zero_egress_script_flags_external_connections` 只测脚本逻辑。
6. **气隙导入未真跑**：`test_airgap_import_pipeline_negative_paths` 是函数级负向测试；
   没有 A 档离线包、签名清单、单向导入的实操记录。

> 结论：D6 从 50 到 85 是本轮最大跃迁，负向测试在域层“硬”，但运行时网络/WORM/遥测仍缺，
> 85% 是“设计+渲染+单测”能支撑的上限。

### D7 可观测与可运维：80%（上限未解除）

**给分依据**

1. **HA 模板真实**：`pg-cluster.yaml` 渲染 CloudNativePG `instances=3`、
   `synchronous_commit=remote_apply`、`minSyncReplicas/maxSyncReplicas`、`enablePDB`、
   barmanObjectStore（gzip+AES256）、Pooler；`redis-cluster.yaml` 渲染 3 节点 StatefulSet、
   AOF everysec、Sentinel monitor/quorum/down-after/failover-timeout；`minio-cluster.yaml`
   纠删码/版本化/Object Lock；`poddisruptionbudget.yaml` 覆盖控制面，
   `_helpers.tpl` 提供 topologySpread、required anti-affinity、priorityClass、
   terminationGrace、startup/readiness/liveness、preStop。
2. **备份与 DR 实现**：`backup-cronjob.yaml` 每日/每月 CNPG ScheduledBackup + 备份校验 CronJob；
   `wal-archive.yaml` 每 5 分钟检查 `pg_stat_archiver` 延迟并告警；
   `scripts/dr/drill.py` 编排“快照→恢复→校验→smoke→报告”，`scripts/restore/restore_pg.py`
   有生产 namespace 守卫；`deploy/tests/test_dr.py` 覆盖 dry-run 成功、RTO/RPO 超限失败、
   校验失败、禁止恢复生产 namespace、CLI 退出码。
3. **告警与大盘**：`deploy/prometheus/rules/tidal-ha.yaml` 等 8 组规则，`test_alerts.py`
   断言 12 条 HA/DR 告警（RunnerNotReady、PolicyBundleStale、BudgetUnavailable、
   AuditAnchorFailed、BackupFailed、WALArchiveLag、PGReplicationLag、RedisFailover、EgressDeniedSpike 等）、
   Alertmanager 抑制/路由、runbook 链接；新增 `sovereignty.json`、`dr.json`、`cost.json`
   三张大盘并通过结构校验。
4. **真实 K8s 生命周期**：`infra-verification.md` 记录 renderer→SSA→Job Complete→ConfigMap→
   幂等→Running→删除；本轮 `test_k8s_gateway_real.py` 复跑通过，生产 gateway 的冷启动、
   `call_api` 签名、具名 SSA 三缺陷已在 `services/runner/gateway.py` 修复（单测
   `test_cold_start_reads_initialise_client_before_binding_method`、
   `test_server_side_apply_targets_named_resource`、`test_get_object_uses_supported_call_api_arguments`）。
5. **Runbook 有实质内容**：`07-runbook.md` 新增 §10 HA/DR/可观测（安装顺序、drain 演练、
   备份/PITR、DR 演练命令、12 条告警处置、发布门禁清单）。

**扣分缺口**

1. **默认 values 未开 HA/备份**：`values.yaml:380-381` `postgresql.ha.enabled=false`；
   `:408-409` `redis.ha.enabled=false`；`:443-444` `backup.enabled=false`；
   `:458-459` `backup.verify.enabled=false`。也就是说，默认 `helm install` 得到的是
   2 副本内置 PG + 单点 Redis + 无备份，HA/DR 能力是 opt-in 模板，不是默认部署。
2. **没有真实 failover/PITR 演练记录**：`scripts/dr/drill.py` 只有 dry-run 测试；
   仓库无 `reports/dr/`、无杀主/恢复实测 RTO/RPO、无 `tidal-dr-evidence` 归档。
   runbook §10.7 仍是 checkbox，不是证据。
3. **告警未到人**：Alertmanager 配置与抑制有，但没有真实值班系统投递、升级链、
   告警送达演练；`AlertDeliveryFailing` 规则本身也未实测。
4. **OTel/Loki/Tempo 未运行**：只有模板与结构测试，没有在 kind 起 LGTM 栈、无 trace 关联、
   无集中日志查询验证。
5. **runner Helm 入口缺失**（同 D2）：`deployment-runner.yaml` 无 command，镜像 entrypoint
   不在仓库；这对“可运维”是直接风险——集群里 runner 可能启动成 apiserver 默认 CMD。
6. **按规则本维上限 80%**：真实 K8s 生命周期与 gateway 修复是实质进展，但 HA/DR 的
   “真实切换/恢复”没有证据，fake-first 只覆盖 dry-run，未达到例外条款的完整要求，故不解除。

### D8 工程质量：91%

**给分依据**

- **测试规模与稳定性**：2510 collected / 2486 passed / 24 skipped / 0 failed；相比基线 1899
  增加 611 条。skip 全部为基础设施门控（PG/Redis/K8s/promtool/性能基准），不是失败隐藏。
- **覆盖率**：`coverage run --source=tidal,services` 结果 TOTAL 24527 statements、1836 missed、93%；
  新增域文件 92%–98%，policy/egressgateway/identity_sync 多在 93%–100%；`services/policy/client.py` 100%。
- **真实集成成为常规证据**：PG 10 类适配器、Redis 4 类原语、K8s gateway 真实 API；
  `tests/e2e` 23 个文件覆盖主链路、ABAC、预算、lease、changeset、自服务、主权、
  runner 装配、OAuth2、结算。
- **前端质量**：25 个 vitest 文件 / 136 用例通过；`tsc -b && vite build` 成功；
  MSW contract 测试与 `selfServiceContract.test.ts` 保证前后端契约；MCP/PAT/API Docs 页面均有测试。
- **部署测试**：160 passed / 4 skipped；Helm 渲染、Kustomize overlays、compose、Grafana、
  Prometheus、loadgen、bootstrap、airgap、backup、DR、alerts 均有断言；`values.schema.json`
  继续拒绝 latest/危险配置。
- **不可变小文件**：域模型 frozen、`with_*` 返回新对象；新增文件多在 100–500 行，
  `lease.py` 984 行偏大但按职责聚合。

**扣分缺口**

- **ruff 不是全绿**：`ruff check .` 仍有 3 个错误，全部在 `scripts/sdk_example.py`
  （EXE001 shebang 不可执行、RUF100 无用 noqa、I001 import 排序）。Spec10 §9.2 的合并门禁
  要求“ruff 全绿”，本轮不成立。基线 deploy 29 错已修复，这是明显进步，但不能算全绿。
- **runner/gateway.py 默认覆盖率 53%**：真实 K8s 用例默认 skip，覆盖率运行未包含它；
  187 行中 87 行未覆盖。生产最关键的 K8s 网关反而成为覆盖洼地（虽有真实集群用例）。
- **无 CI/无镜像构建/无安全扫描**：仓库无 `.github/workflows`、无 bandit/trivy/cosign CI、
  无 mutation testing；发布门禁靠人工命令，不可审计。
- **测试数量与文档记录不同步**：MATURITY.md 迭代记录仍停在 baseline 1889，未回写 2510；
  评审闭环的“记录一致性”仍不足。

### D9 文档与 Spec：88%

**给分依据**

- **增量 Spec 质量高**：`specs/10-enterprise-enhancements.md` 1185 行，E1–E5 五工作流、
  45 张 TDD 卡、文件边界互斥表、additive 契约表、验收口径、风险缓解；
  `specs/11-user-selfservice-mcp-api.md` 覆盖 E6 三方式、PAT、OpenAPI/SDK、平台 MCP 工具。
- **Runbook 扩展**：`07-runbook.md` 新增 E5 §10（HA/DR/备份/PITR/告警/发布门禁），
  与 `test_alerts.py::test_runbook_documents_ha_dr_operations` 联动，文档不是孤立文本。
- **调研与用例**：07 市场扫描（32 条借鉴）、08 数据主权（20 条增强）、大型科技制造企业 用例仍在，
  Spec10 明确把 B-18/19/21/22/25/26/27/29/30 与 E01–E20 映射到实现边界。
- **部署文档有 airgap/DR/告警章节**：`deploy/README.md`、`values-airgap-*.yaml` 注释可读。

**扣分缺口（具体到行）**

1. `plans/specs/00-architecture-brief.md:15` 仍写“默认 20:00–08:00”，同文件 `:82` 写
   “18:00–08:00”；`ADR-001-011.md:24` 与 `01a-domain-contract.md:102/110` 仍写 20:00；
   实际 `tidal/config.py` 与 `01a:177` 是 18:00。四处不一致未修。
2. `01a-domain-contract.md:129` 的 Hysteresis 注释仍写 θ_start=0.35/θ_stop=0.20，
   同文件 `:175` 与 D-019 写 0.25/0.15；实现按后者。
3. `01a:202` 仍写“密度上限 48/节点”，同文件 `:176` 与架构简报 `:146` 写 96；
   `07-runbook.md:318` 也仍写“密度 ≤48”。实现按 96。
4. `deploy/README.md:69` 仍称“platform 尚无 alembic.ini”，`07-runbook.md:99` 仍称
   “当前 platform 需先补齐 alembic.ini”；实际 `platform/alembic/` 与 0001–0007 迁移已存在，
   且 `alembic heads` 为单一 head `0007_selfservice`。
5. MATURITY.md §三迭代记录未写入本轮 2510/86.8；QUESTIONS.md 技术债未回写。
6. Spec10/11 没有“实现状态表”（已设计/已实现/未接线），读者仍无法区分
   `ToolPolicyGate`（已实现未接线）与 PEP-1（已接线）。

### D10 结果分发与结算：89%

**给分依据**

- **多仓 changeset 真实**：`tidal/changeset.py` 定义 PlanState（draft/previewing/previewed/
  executing/delivered/partial/failed/cancelled）与 ChangesetState（pending/…/merged/closed/
  failed/skipped），非法迁移抛错；`distributor/changeset.py` 实现 preview 零写入、
  execute 逐 repo 独立、partial 汇总、retry ≤3、cancel 关闭 draft、幂等键；`reconcile.py`
  轮询 open/merged/closed、stale 告警、不重复开 PR；`test_multi_repo_changeset.py` 500 repo 通过。
- **安全语义保持**：`gitproxy.py` 非快进回退 MR、绝不 force-push；`webhook.py` SSRF；
  `planner.py` host/repo/branch scope；`authz_gate.py` 在分发前做 PEP（策略拒绝则不执行）。
- **通知与结算**：in-app/IM/email 三通道 + deadletter；`SettlementRecord` 状态机
  pending→confirmed→settled/disputed，RBAC/审计/非法迁移拒绝；e2e 通过。
- **成本**：`metering.py` 记录 tenant/task/model/deployment/tokens；usage CSV 导出。

**扣分缺口**

- **`tokens_out` 仍恒 0**：`services/apiserver/services/usage_service.py:98` 明确
  `tokens_out=0`，只用 `totals.tokens` 当 tokens_in，成本无法区分输入/输出（B-25 仍半成品）。
- **结算定价静态**：`cost_cpu_hour`/`cost_per_1k_tokens` 配置常量，无 BU 分摊、预算闸、
  争议复核流；E18 chargeback 只有字段，没有分摊算法。
- **控制台无 plan/changeset 视图**：用户无法在 UI 看到 500 repo 的逐 repo 状态、重试、
  失败原因；只能调 API。
- **无 GitHub/GitLab 真实 adapter 的契约测试**：changeset 的 pusher 是抽象 + fake，
  未对真实 host 的 rate limit/二级限流/PR 模板做验证。

---

## 3. 与基线对比：哪些缺口真的闭合了

| 基线缺口 | 本轮状态 | 证据 |
|---|---|---|
| runner 无生产入口、compose 空 RunnerServices、launch 502 | **基本闭合**：`runner/main.py` + `build_production_runtime` + compose 显式 command；集群 Helm command 仍缺 | `test_runner_production_wiring.py`、`compose:159-184` |
| 层级租户 + ABAC 全缺 | **域/API 闭合，执行面部分闭合**：org/grant/clearance/SCIM/租户 additive 已实现；默认 shadow、配额树/namespace 池未接线 | `tidal/org.py`、`routers/org.py`、`identity_sync`、`config.py:107` |
| 模型端点无白名单/负向自检 | **代码闭合，部署未开**：`endpoint_allowed` + 负向 DNS + 离线变量 + 503；`sovereignty_startup_check=False` 且 chart 未设 | `sovereignty_check.py`、`test_airgap_startup_e2e.py` |
| 五层 egress/气隙缺失 | **生成器/模板闭合**：Cilium 五层、A/B/C values、DNS RPZ、OTel；网关只是决策服务、RPZ 未挂载 | `renders/egress.py`、`values-airgap-*`、`test_airgap.py` |
| 预算 fail-open | **闭合**：默认 closed、503、不调上游、half-open；有 e2e | `budget.py`、`test_budget_failclosed.py` |
| 凭据无 lease | **闭合**：issue/renew/revoke/prefix/审批；PG CAS 真实 | `tidal/lease.py`、`test_pg_enterprise.py` |
| 多仓 changeset 缺失 | **闭合**：plan/preview/execute/partial/retry/reconcile | `distributor/changeset.py`、`test_multi_repo_changeset.py` |
| 审计 WORM/Merkle 缺失 | **协议/单测闭合，生产 WORM 未接** | `merkle.py`、`audit_anchor.py`、`enterprise.py:143` |
| DR 只有文档 | **脚本/模板/测试闭合，演练未执行** | `scripts/dr/drill.py`、`test_dr.py`、`pg-cluster.yaml` |
| 真实 PG/K8s 未验证 | **PG/Redis 真实通过，K8s gateway/生命周期通过**；10k/gVisor 仍缺 | 23 integration passed、`test_k8s_gateway_real.py` |
| MCP 连接器未落地 | **目录 41 + 用户自助闭合；真实 adapter 仍缺** | `mcp_catalog.py`、`routers/mcp_config.py` |
| 用户自助 MCP/PAT/API 文档缺失 | **闭合**：控制台/API/AI 三方式 + SDK + OpenAPI | `console/src/pages/*`、`mcp_tools.py`、`scripts/sdk_example.py` |

**结论**：基线 Top8 中，runner 装配、预算、lease、changeset、ABAC 域模型、真实 PG/K8s
已实质推进；未闭合的是“执行面接线、真实运行时、真实演练”三类。

---

## 4. 市场借鉴与 20 条增强吸收审计

### 4.1 07 报告借鉴项（重点）

| 编号 | 能力 | 状态 | 证据/缺口 |
|---|---|---|---|
| B-05 | 准入 dry-run | 部分 | 有 E6/plan preview，但 `POST /tasks` 仍无 dry-run 接口 |
| B-18 | 多仓 changeset | **已实现** | `tidal/changeset.py`、500 repo e2e |
| B-19 | 声明式 batch spec | **已实现** | `batchspec.py`、严格 schema/白名单/max_targets |
| B-21 | 虚拟密钥层级 | **已实现** | `virtual_keys.py`、root/tenant/task、模型白名单 |
| B-22 | 预算防绕过 | **已实现** | 解析后校验、per-model、fail-closed、审计 |
| B-25 | 请求级成本归因 | 部分 | metering 有，usage `tokens_out=0` |
| B-26 | 动态凭据租约 | **已实现** | `lease.py`、审批、revoke_prefix、PG CAS |
| B-27 | JIT 审批 | **已实现** | `SensitiveCredentialPolicy`、单/双人、超时拒绝 |
| B-29 | ReBAC | 部分 | `Membership/ProjectGrant` 关系表 + owner 判断；未引入 OpenFGA |
| B-30 | OPA 准入 | **已实现（进程内）** | `policy/pdp.py` + `opa.py` + 签名 bundle；未部署独立 OPA |
| B-31 | 软件目录 | 部分 | MCP 目录 41；模板目录控制台页仍无 |
| B-32 | 脚手架/dry-run | 部分 | 向导 + JSON Schema 表单；无 dry-run 预览 |

### 4.2 08 报告 E01–E20（重点）

- **已实现/基本实现**：E02 数据分级（L1–L4/Zone/ExportControl）、E03 模型内网白名单与负向自检、
  E05 五层 egress 生成器、E06 Merkle/锚定协议、E07 OPA/ABAC 四 PEP（PEP-1/2 接线）、
  E08 OrgUnit/Membership/ProjectGrant/Clearance、E09 namespace 池域模型、E10 配额树域模型、
  E11 SCIM 生命周期 saga、E14 Harbor/cosign/SBOM 模板、E19 本地 OTel/Loki/Tempo 模板。
- **部分实现**：E04 气隙 A/B/C（values/导入脚本，未实操）、E09/E10 未接生产执行、
  E12/E13 adapter SDK/60 系统目录（只有元数据）、E15 KMS/HSM/国密（HMAC 占位）、
  E16 出口管制（PDP 规则，未接许可证系统）、E17 跨域共享（矩阵/审批模型，未接 DEX）、
  E18 BU chargeback（字段/静态计价）、E20 控制台合规视图（sovereignty 大盘，无完整视图）。
- **未实现**：E01 主权 Spec 的完整运行时闭环、E04 A 档离线包实操、E15 真实 KMS/HSM。

---

## 5. 反 inflate 与上限论证（本报告最重要的部分）

| 维度 | 未验证项 | 本报告处理 | 理由 |
|---|---|---|---|
| D3 | 真实 10k、多节点 Kueue、gVisor | **严格 80% 上限** | 只有 fake-first 20k + 单 Job kind；无真实 10k 报告；例外条款要求“fake-first + runbook + 降级”三者齐备，10k 的降级论证不足 |
| D4 | gVisor 真实隔离、网络策略执行 | **按例外解除至 84%** | fake-first 覆盖充分（四 PEP/lease/预算/WORM）、runbook §7 清单、gVisor 缺失时 fail-closed 不降级；但真实隔离缺失，不能 90+ |
| D7 | 真实 failover/PITR/告警投递/LGTM | **严格 80% 上限** | DR 只有 dry-run；HA/备份默认关闭；无演练记录；例外条款不满足 |
| D6 | 出口网关真实转发、WORM 对象锁、RPZ 挂载 | **按例外给 85%** | 域模型/生成器/负向测试硬、airgap 模板齐全、默认拒绝可降级；但运行时未闭环，不能 90+ |
| D8 | gateway 默认覆盖、CI | 不设上限，扣至 91% | 测试规模与真实集成足够，但 ruff/CI/覆盖洼地是工程质量缺口 |
| D5 | 配额/namespace 执行面 | 不设上限，扣至 88% | 域/API/测试完整，接线缺失是“最后一公里” |

**不计满分/不计已实现的清单**：

1. “ABAC 四决策点真实生效”——默认 shadow，PEP-3/4 未接线；只在显式 enforce 的测试中成立。
2. “WORM 审计”——协议与单测成立，生产默认内存；不能对外宣称不可删改。
3. “五层 egress 唯一出域路径”——出口网关只有决策 API，无转发；不能宣称网关外连接为 0。
4. “气隙 A/B/C 可部署”——values/模板/负向测试成立，未在无网环境实操。
5. “DR RTO≤30m/RPO≤5m”——脚本与 dry-run 成立，无实测。
6. “10k 同时运行”——20k 虚拟时钟仿真成立，真实控制面未测。
7. “gVisor 隔离”——fail-closed 门禁成立，runsc 未跑。
8. “41 个 MCP 连接器可用”——目录元数据成立，真实 adapter 未落地。

---

## 6. 剩余缺口排序（按权重影响 × 可行性）

> 排序原则：先修“高权重 × 低工作量 × 阻断真实生效”的接线；再修“高权重 × 中工作量”的持久化；
> 最后是“必须依赖真实环境”的验证。工作量为人日粗估。

| # | 缺口 | 影响维度 | 具体缺口（文件/行） | 建议修复 | 优先级 | 工作量 |
|---:|---|---|---|---|---|---|
| 1 | **ABAC 默认 shadow + PEP-3/4 未接线** | D4 16 / D5 12 | `tidal/config.py:107` 默认 shadow；Helm 无 `TIDAL_POLICY_MODE`；`mcpgateway/policy_gate.py:20` 只被单测用；`apiserver/data_read_gateway.py:90` 只被单测用 | chart 增 `TIDAL_POLICY_MODE=enforce` 与灰度开关；`pipeline.call()` 调 `ToolPolicyGate`；数据读取路由接 `DataReadGateway`；补 HTTP e2e | **P0** | 3–5 |
| 2 | **配额树 + namespace 池未进生产路径** | D5 12 / D2 14 | `quota_tree.py` 仅测试引用；`wiring/production.py:322` 用 `StaticNamespacePool` | `TaskService.submit`/scheduler admission 调 `QuotaTree.check`；`build_production_runtime` 用真实 `NamespacePool`；补提交/调度 e2e | **P0** | 5–8 |
| 3 | **WORM 与审批仓内存化** | D4 16 / D6 8 | `wiring/enterprise.py:119` `MemoryApprovalRepo`；`:143` `MemoryWormStore`；`:144` HMAC | 新增 `PgApprovalRepo`；新增 S3/MinIO Object Lock `WormStore`；KMS/HSM 签名适配；补 PG+MinIO 集成 | **P0** | 5–8 |
| 4 | **真实 10k + gVisor 运行时** | D3 10 / D4 16 | 无 10k 报告；kind 单节点无 runsc | 多节点 kind/GKE Sandbox + Kueue；`loadgen --mode real` 产出 p95/p99/恢复率报告；gVisor 逃逸演练 | **P0（环境依赖）** | 8–12 |
| 5 | **DR/HA 真实演练** | D7 10 | `values.yaml:380-381/408-409/443-444` 默认关闭；无 `reports/dr/` | 生产 overlay 开 CNPG 3 副本/Sentinel/备份；执行杀主+PITR；归档 RTO/RPO；告警投递演练 | **P0/P1** | 8–12 |
| 6 | **runner Helm 入口与镜像构建** | D2 14 / D7 10 | `deployment-runner.yaml` 无 command；无 runner Dockerfile/CI | 覆写 `command: python -m services.runner.main`；补 Dockerfile/CI；`helm test` launch/cancel | **P0** | 2–3 |
| 7 | **出口网关真实转发 + 启动自检开启** | D6 8 | `egressgateway/routes.py` 只有 `/check`；`config.py:66` 默认关；chart 无 env | 实现 CONNECT/转发或 mTLS relay；airgap values 设 `TIDAL_MGW_SOVEREIGNTY_STARTUP_CHECK=true`；DNS RPZ 挂 CoreDNS | **P1** | 5–8 |
| 8 | **成本口径 tokens_out** | D10 4 / D2 14 | `usage_service.py:98` | metering 拆分 input/output；usage/结算/CSV 全链路；对账告警 | **P1** | 2–3 |
| 9 | **控制台 changeset/plan 视图** | D2 14 / D10 4 | `console/src` 无 plans 调用 | 新增计划列表/详情/逐 repo 状态/重试；MSW + vitest | **P1** | 3–5 |
| 10 | **文档一致性与实现状态表** | D9 4 | `00-architecture-brief.md:15/82`、`01a:129/175/202`、`07-runbook.md:99/318`、`deploy/README.md:69` | 统一 18:00/0.25-0.15/96；补 alembic 事实；Spec10/11 增“已设计/已实现/未接线”表 | **P1** | 1–2 |
| 11 | **ruff/CI/覆盖洼地** | D8 10 | `scripts/sdk_example.py` 3 错；`runner/gateway.py` 53%；无 CI | 修 3 错；CI 跑全量+覆盖+ruff；把 K8s 用例纳入可选 job | **P1** | 2–4 |
| 12 | **MCP 真实 adapter 与 Harbor 自动化** | D5 12 | `mcp_catalog.py` 仅元数据；Harbor 仅 values | adapter SDK + 9 个 P0 连接器契约测试；Harbor project/扫描/digest 门禁 | **P2** | 15+ |

### Top 6 一句话版

1. **把 ABAC 从 shadow 切到 enforce，并把 PEP-3 工具门与 PEP-4 数据门真正接进请求路径**——否则“四决策点”只是库函数。
2. **把 QuotaTree 与真实 NamespacePool 接进提交/调度**——否则“层级配额/5000 namespace 池”只在测试里成立。
3. **把 WORM 与审批仓从内存换成 PG + 对象锁 + KMS**——否则多副本/重启下审计与审批不可信。
4. **跑真实 10k 与 gVisor**——否则 D3/D4 永远卡在 80% 上限。
5. **执行一次真实 DR 演练并开默认 HA/备份**——否则 RTO/RPO 只是文档。
6. **补 runner Helm command/镜像与 CI，顺手修 3 个 ruff 错**——否则集群路径和“全绿”声明都不成立。

---

## 7. 结论

本轮是**实质性迭代**，不是“补文档”：从 75.2 到 86.8，D5/D6 分别 +23/+35，D2/D10 各 +10/+11，
真实 PG（10 类适配器）、真实 Redis（4 类原语）、真实 kind K8s（gateway 冷启动/具名 SSA/生命周期）
都从“未验证”变成“可复现证据”；E6 的控制台/API/AI 三方式自助、500 repo changeset、
runner 生产组合根、lease/预算 fail-closed、Merkle/气隙/五层 egress 都是真代码真测试。

但它**没有达到 95**，也没有达到“生产可宣称”的状态。原因是三类硬缺口：

1. **执行面未接线**：ABAC 默认 shadow、PEP-3/4 未接、QuotaTree/NamespacePool 未进生产；
   这是“实现完成度”与“运行时生效”的差距，权重集中在 D4/D5。
2. **持久化/运行时未闭环**：WORM/审批内存、出口网关无转发、RPZ 未挂载、模型启动自检默认关；
   这是“可演示”与“可合规”的差距，权重集中在 D4/D6。
3. **真实环境证据不足**：10k、gVisor、DR failover/PITR、告警投递、LGTM 运行时；
   这是 D3/D7 的 80% 天花板，也是 95 前必须跨过的门槛。

**下一轮建议**：按 §6 的 Top 6 执行；若只做 1–3（接线 + 持久化），预计整体到 **90–91**；
若同时完成 4–5（真实 10k/gVisor/DR），可到 **93–94**；要冲 95，还需补 7–12
（真实转发、真实 adapter、控制台计划页、文档/CI 全绿）。在此之前，任何“95 已达成”的结论
都不符合 `MATURITY.md` 的取证标准。

---

## 附录 A：关键证据索引

| 主题 | 文件/测试 |
|---|---|
| 全量测试 | `platform/tests`，2510 collected / 2486 passed / 24 skipped |
| 覆盖率 | `platform/.venv/bin/coverage report`，93%（24527/1836） |
| 真实 PG/Redis | `tests/integration/test_pg_integration.py`、`test_redis_integration.py`、`test_pg_enterprise.py`、`test_pg_changeset_e2e.py` |
| 真实 K8s | `tests/integration/test_k8s_gateway_real.py`、`plans/reviews/infra-verification.md` |
| ABAC/PEP | `tidal/authz.py`、`services/policy/pdp.py`、`peps.py`、`tests/e2e/test_abac_four_peps.py`、`tests/unit/policy/*` |
| 凭据 lease | `tidal/lease.py`、`tests/unit/vault/test_lease*.py`、`tests/e2e/test_lease_offboarding_e2e.py` |
| 预算/模型白名单 | `modelgateway/{quota,budget,virtual_keys,service}.py`、`tests/e2e/test_budget_failclosed.py` |
| WORM/Merkle | `tidal/merkle.py`、`services/apiserver/audit_anchor.py`、`tests/unit/sovereignty/test_audit_anchor.py` |
| 层级租户 | `tidal/{org,tenancy,quota_tree,principal}.py`、`services/identity_sync/*`、`routers/org.py` |
| 配额/namespace 接线缺口 | `wiring/production.py:322`、`tests/e2e/test_quota_inheritance_e2e.py` |
| 数据主权 | `tidal/sovereignty.py`、`services/egressgateway/*`、`services/runner/renders/egress.py`、`values-airgap-*` |
| changeset | `tidal/changeset.py`、`distributor/{changeset,reconcile,batchspec}.py`、`tests/e2e/test_multi_repo_changeset.py` |
| E6 自助 | `console/src/pages/{McpPage,ApiKeysPage,ApiDocsPage}.tsx`、`routers/{mcp_config,pats}.py`、`mcp_tools.py` |
| HA/DR | `deploy/helm/.../{pg-cluster,redis-cluster,backup-cronjob,wal-archive}.yaml`、`scripts/dr/drill.py`、`deploy/tests/test_{ha,backup,dr,alerts}.py` |
| 运维上限缺口 | `deploy/helm/tidal-agent/values.yaml:380-381/408-409/443-444` |
| 文档矛盾 | `00-architecture-brief.md:15/82`、`01a:129/175/202`、`07-runbook.md:99/318`、`deploy/README.md:69` |
| ruff | `scripts/sdk_example.py`（EXE001/RUF100/I001） |

## 附录 B：本轮实测输出摘要

```
platform: 2510 collected, 2486 passed, 24 skipped, exit 0
coverage: TOTAL 24527 statements, 1836 missed, 93%
integration (PG+Redis): 23 passed, 1 skipped
k8s real (NO_PROXY + TIDAL_TEST_K8S=1): 1 passed
ruff: 3 errors (scripts/sdk_example.py)
deploy tests: 160 passed, 4 skipped; helm template: 82 docs, exit 0; kustomize prod: exit 0
console: 25 files / 136 tests passed; tsc + vite build pass
```