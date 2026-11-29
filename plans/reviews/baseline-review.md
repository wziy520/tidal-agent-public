# TidalAgent 基线独立深度审查（Baseline Review）

> 评审角色：独立成熟度评审专家（未参与实现，fresh eyes）
> 评审日期：2026-11-22 ｜ 代码基线：`21db6f3 feat: wave5 integration ... (1889 tests)`
> 评分基准：`plans/MATURITY.md`（10 维权重合计 100，停止条件 ≥95，反 inflate 规则）
> 输入：架构简报、域契约、市场扫描 07、数据主权 08、大型科技制造企业 用例、QUESTIONS、代码/测试/部署物料
> 结论：**整体 75.2 / 100**。主链路与安全骨架真实可用，但“超大型企业（层级租户 + ABAC + 数据主权）”
> 与“生产可运维（runner 进程装配 + DR + 真实集群验证）”尚未闭环，距离 95 停止条件仍有 4–5 轮实质迭代。

---

## 0. 取证方法与可复现命令

本次评审不接受文档自述作为能力证据，统一以“可执行 + 可定位”为准：

| 取证项 | 命令/对象 | 结果 |
|---|---|---|
| 平台测试 | `platform/.venv/bin/python -m pytest platform/tests -p no:warnings -q` | 进程退出码 0；`1899 tests collected`；进度行可见 10 个 skip |
| 域/服务覆盖率 | `platform/.venv/bin/coverage report` | TOTAL 16730 行、1214 未覆盖，**93%**；域核心文件多为 95–100% |
| 平台 lint | `platform/.venv/bin/ruff check platform agent-runtime scripts` | `All checks passed!` |
| 部署测试 | `PYTHONPATH=platform platform/.venv/bin/python -m pytest deploy/tests -q` | **112 passed, 2 skipped** |
| 部署 lint | `ruff check deploy` | **29 errors**（I001/F401/PLW1510/ARG002/ANN001 等，集中在 `deploy/tests/`） |
| 控制台测试 | `console: npx vitest run` | 退出码 0；20 个测试文件、116 个 `it/test` 用例声明；生产构建 `console/dist` 存在（时间戳 10:16） |
| 真实集群 | PG 集成、K8s e2e | **未执行**。`tests/integration/test_pg_integration.py` 在无 `TIDAL_TEST_PG_DSN` 时 skip；无 K8s e2e |
| 压测 | `deploy/tests/test_loadgen_sim.py::test_10k_soak`、`scripts/loadgen/` | **fake-first 仿真通过**；仓库内无真实 10k 压测报告文件 |

**反 inflate 声明**：凡依赖真实 PG/K8s/推理集群的行为，本报告一律不按“已实现”计满分；
按 `MATURITY.md` 规则，相关维度上限 80%。文档里“ruff 全绿/1544 通过”等历史陈述已过时或被局部范围限定，
本报告以本次实测为准。测试数量从文档的 1544 增至 1899，说明 Wave5 确有增量，但增量不等于能力闭环。

---

## 1. 十维评分表

| 维度 | 权重 | 得分 | 加权 | 一句话结论 | 关键证据（详见 §2） |
|---|---:|---:|---:|---|---|
| D1 架构与设计 | 12 | 86% | 10.32 | 分层、契约、端口、不可变域模型扎实；市场借鉴吸收不完整，runner 生产装配破坏分层闭环 | `tidal/models.py`、`tidal/ports.py`、七服务拆分；B-18/B-26/B-30 未吸收 |
| D2 核心功能 | 14 | 82% | 11.48 | US-001..028 主链路在 fake-first e2e 中跑通；runner 无生产入口、多仓 changeset/dry-run 缺失 | `tests/e2e/test_main_flow.py`、`test_distribution_flow.py`；`compose` 空 RunnerServices |
| D3 规模与性能 | 10 | 73% | 7.30 | 10k soak 仿真通过；无真实控制面/ K8s p95 报告，PG 真实队列未验 | `test_loadgen_sim.py::test_10k_soak`（20k 提交、p95<10s、恢复≥99%）；`test_pg_integration.py` skip |
| D4 安全与隔离 | 16 | 78% | 12.48 | 凭据三重绑定/JIT/审计链/gVisor fail-closed 很强；ABAC 与真实集群渗透未闭合 | `test_security_invariants.py`、`test_vault_use.py`、`runner/sandbox.py`、`tidal/audit.py` |
| D5 企业集成 | 12 | 65% | 7.80 | OAuth2/MCP/租户存储/Harbor 配置可用；**BU→部→组→人层级租户完全缺失** | `test_oauth2_e2e.py`、`test_services.py::test_mcp...`；`models.py:179` 仅 employee/team |
| D6 数据主权 | 8 | 50% | 4.00 | 两层 egress 默认拒绝已有；模型端点白名单、气隙、DNS/Cilium、WORM、本地 OTel 未落地 | `networkpolicy-platform.yaml`、`renders/tenant.py`；`modelgateway/schemas.py` 无内网校验 |
| D7 可观测与运维 | 10 | 67% | 6.70 | 大盘/告警/runbook/leader/PDB 齐全；DR 仅文档、runner 装配缺失、无备份/演练 | `deploy/grafana`、`prometheus/rules`、`scheduler/leader.py`；无 backup CronJob |
| D8 工程质量 | 10 | 86% | 8.60 | 1899 测试通过、93% 覆盖、e2e 与部署测试齐全；deploy lint 29 错、文档陈述过时 | pytest/coverage/deploy/vitest/ruff 实测 |
| D9 文档与 Spec | 4 | 84% | 3.36 | 体量与结构优秀；关键契约存在 20:00 vs 18:00、θ、密度、Alembic 等互相矛盾 | 见 §2.9 的具体行号 |
| D10 分发与结算 | 4 | 78% | 3.12 | git/文件/webhook/通知/结算状态机真实；单仓单目标、无 changeset、tokens_out 恒 0 | `distributor/*`、`notifier/*`、`settlement_service.py`、`distribution.py` |
| **合计** | **100** |  | **75.2** |  |  |

> 与预期区间（75–88）一致，取**低位**。没有一项超过 90；D6 是最低维，D2/D4/D5/D7 是主要失分来源。

---

## 2. 分维详评（给分依据 + 扣分缺口）

### D1 架构与设计成熟度：86%

**给分依据（为什么不是更低）**

1. **分层真实存在，不是目录装饰**：`platform/tidal/` 为无 I/O 纯域核心，`tidal/models.py` 全部冻结
   Pydantic 模型，`transition()/with_checkpoint()/with_usage()` 返回新对象，符合“不可变”硬规范；
   `tidal/ports.py` 用 `Protocol` 隔离 TaskRepo/QueueRepo/JobLauncher/MetricsSource，服务只依赖抽象。
   这使 93% 覆盖率和 99% 域核心覆盖成为可能。
2. **控制面/数据面/调度底座选型自洽**：Kueue 负责准入、kube-scheduler 放置、Koordinator QoS；
   `scheduler/kueue.py` 只做单一 writer 的 ClusterQueue patch，带 `resourceVersion` test-op 和 409 重试；
   `scheduler/leader.py` + `fence.py` 用 Redis lease + 单调 fence + PG CAS，解决“双 leader 双写”这一真实缺陷。
3. **服务边界清晰**：apiserver / scheduler / runner / watchdog / modelgateway / mcpgateway / distributor /
   notifier 各自有 app、settings、metrics、health；e2e `test_http_job_control.py` 用真实 ASGI HTTP
   验证 scheduler→runner 的 launch/cancel/drain，而不是直接调用函数。
4. **潮汐模型吸收调研结论**：headroom 用 `min(margins)` 而非加权平均（`tidal/headroom.py`）；
   窗口用 Kueue `HoldAndDrain`（`window_state.py`/`kueue.py`）；ETA、回填、老化、DRF/EDF 分在
   `tidal/fairshare.py` 与 `scheduler/eta.py`，均有表驱动测试。

**扣分缺口**

- **生产装配破坏闭环**：`platform/services/runner/` 没有 `main.py`；`deploy/compose/docker-compose.yml:159-170`
  用 `create_app(RunnerServices())` 启动一个**所有依赖为 None** 的 runner，launch/drain 端点必然 502；
  `deploy/compose/Dockerfile` 唯一 CMD 是 apiserver，Helm `deployment-runner.yaml` 未覆写 command。
  架构上“scheduler 通过 JobLauncher 抽象调 runner”是对的，但生产 runner 没有把 KubernetesGateway、
  JobControlService、Informer/Reconciler 接上，导致 D1 的“可扩展/可运维”链条断开。
- **市场最佳实践吸收率不足**：07 报告把 B-18 多仓 changeset、B-21 虚拟密钥、B-26 动态凭据租约列为
  “最高优先三件事”，但代码中 `changeset` 零命中、vault 无 lease、model-gateway 无模型白名单；
  B-30 OPA 准入、B-31/B-32 目录/脚手架、B-05 dry-run 也未落地。见 §3。
- **契约与实际实现漂移**：见 D9，架构基准内部 20:00/18:00 并存，说明 D1 的“契约一致”并非 100%。

### D2 核心功能完整度：82%

**给分依据**

- 主状态机、取消补边（D-012）、抢占→checkpoint→requeue→恢复链路有真实 e2e：
  `test_main_flow.py::test_full_lifecycle_with_preemption_and_resume`；
  分支 `test_branches.py` 覆盖窗口关闭、缺门禁 fail-closed、headroom 不足、硬配额 429、
  取消未派发、deadline 过期、可重试失败 3 次上限、终态取消 409。
- N-001 结果分发链路有 5 条 e2e：`test_distribution_flow.py` 覆盖完成后 push、非快进回退 MR、
  跨用户 fail-closed、平台管理员吊销、通知多渠道；`test_settlement_flow.py` 覆盖
  generate→confirm→settle。
- 控制台 20 个测试文件、116 个用例，覆盖任务向导、动态参数表单、产物、日志、队列位置、大盘、
  凭据、分发时间线、结算、RBAC 守卫；`console/dist` 可构建。
- 五类 handler（code_dev/code_eval/review/doc/data）与 checkpoint/drain/exit code 75 协议在
  `agent-runtime/tidal_runtime` 有实现与单测。

**扣分缺口**

1. **runner 生产入口缺失**（同上），导致“提交→调度→真实 K8s Job”只在 memory fake 中闭环，
   生产部署不可用。这是 D2 最大的功能缺口，不是测试细节。
2. **B-18 多仓批量变更缺失**：`tidal/distribution.py:166` 的 `DistributionTarget` 只有单 host/repo/branch；
   `distributor/executor.py` 按单 target 执行；无 `distribution_plan`/`changeset`/`preview`/`partial` 状态。
   对“一夜改几百个 repo”的核心场景，当前只是单仓执行器。
3. **B-05 准入 dry-run 缺失**：`routers/tasks.py` 只有提交/查询/取消，无“窗口/配额/ETA/成本”预演接口。
4. **B-31/B-32 目录/模板脚手架部分**：模板版本不可变（`template_service.py:35-66`）已做，
   但控制台无模板目录页（`console/src/router.tsx` 只有 tasks/dashboard/credentials/settlements/admin），
   dry-run 也无。
5. **B-26 动态凭据租约缺失**：JIT 有 TTL 上限、scope 防升级、任务结束吊销，但没有 lease_id/续租/
   revoke-prefix/批量吊销/审批流。
6. **成本口径不完整**：`usage_service.py:83-99` 把 `tokens_in=totals.tokens`、`tokens_out=0`，
   无法做 input/output 分离归因（B-25 只完成一半）。

### D3 规模与性能：73%（上限 80%）

**给分依据**

- `deploy/tests/test_loadgen_sim.py::test_10k_soak` 是**可复现的 10k 级仿真**，不是口号：
  `LoadProfile(tasks=20_000, initial_backlog=12_000, rate=1.7/s, burst=5.1/s, max_running=1000,
  admission_interval=5s, batch_max=500, seed=42)`，断言 `submitted==20000`、reconcile balanced、
  `max_queue_depth>=10000`、`queue_above_seconds(10000)>=600`、调度 p95<10s、p99<30s、
  抢占恢复率≥0.99。`scripts/loadgen/scenarios/10k-steady.yaml` 等场景齐全。
- PG 队列实现使用 `FOR UPDATE SKIP LOCKED`（`tidal/adapters/pg.py`、`scheduler/adapters/pg.py`），
  并有 `test_pg_integration.py::test_skip_locked_never_hands_out_the_same_entry` 设计。
- 容量模型与配置（256c/2TiB/96 pod per node）在 `tidal/config.py`、`values.yaml` 中一致。

**扣分缺口**

- **没有真实 10k 压测报告**：`scripts/reports/` 为空，仓库无 `loadgen-*.md|json`；`report.py:147`
  明确写“fake 模式以模拟准入代替：Kueue 未安装”。所以只能证明**调度算法在虚拟时钟下不丢任务**，
  不能证明 PG/K8s/etcd/控制面在真实 10k 下 p95<10s。
- **PG 集成测试默认 skip**：`test_pg_integration.py` 需要 `TIDAL_TEST_PG_DSN`，本次 10 个 skip 主要来自这里；
  真实 `dequeue_batch(500)` 的 p95、连接池、慢查询均未测。
- 无 K8s 控制面承压（100 Pod/s）与 etcd fsync 数据；runbook §7.3 的“容量五问”仍是待办清单。
- 按规则本维上限 80%，扣至 73%：fake-first 设计合理，但**没有任何一份真实压测证据**。

### D4 安全与隔离：78%（上限 80%）

**给分依据（本维证据最硬）**

1. **凭据三重绑定 fail-closed**：`platform/tests/unit/distributor/test_security_invariants.py`
   逐条覆盖 6 条不变量：
   `test_invariant_1_owner_binding_comes_from_task_record`、
   `test_invariant_2_triple_binding_fails_closed`、
   `test_invariant_3_plaintext_not_logged_audited_or_persisted`、
   `test_invariant_4_non_fast_forward_mr_and_never_force`、
   `test_invariant_5_audit_chain_and_outside_window_revoke`、
   `test_invariant_6_host_allowlist_and_webhook_ssrf`。
2. **Vault JIT 细节到位**：`test_vault_use.py` 覆盖跨用户 owner 在解密前拒绝、任务 owner 不匹配、
   缺任务绑定 fail-closed、吊销/过期、窗外自动吊销、use 中异常自动吊销、密文篡改自动吊销、
   审计写失败阻断使用并清零；`test_vault_jit.py` 覆盖 TTL 不超过任务剩余窗口、scope 升级拒绝、
   令牌不进日志/审计。
3. **沙箱 fail-closed**：`runner/sandbox.py` 对不可信类型强制 gVisor，RuntimeClass 不存在或无节点
   直接 `SandboxUnavailable`，绝不回退 runc；`renders/tenant.py` 生成
   `pod-security.kubernetes.io/enforce=restricted`、非 root、只读根、drop ALL、无 SA token。
4. **审计链**：`tidal/audit.py` 用 `sha256(prev_hash|canonical_json)`；PG append 先取
   `pg_advisory_xact_lock('tidal:audit')` 再取链头，避免多副本并发分叉；
   `test_audit_chain.py`/`test_audit_verify.py` 覆盖篡改定位。
5. **认证**：OAuth2 授权码 + introspection/userinfo + client_credentials 有 e2e；
   OIDC RS256/JWKS 已补（`auth/jwks.py`、`test_oidc_jwks.py`），不再是纯 HS256 开发态。
6. **MCP 安全**：registry SSRF 校验、工具哈希钉住、pin 变更需批准、凭据服务端注入、
   `test_pinning.py`/`test_pinning_change.py`/`test_ssrf.py`/`test_credentials.py` 覆盖。

**扣分缺口**

- **ABAC 完全缺失**：全仓 `OPA|ABAC|policy bundle|ProjectGrant|Clearance|DataClass` 零命中。
  当前只有 `employee/tenant-admin/platform-admin/auditor` 四角色 + owner_uid 硬判断。
  对 大型科技制造企业/大型科技制造企业 要求的“员工 × 项目 × 数据域 × 密级”四维授权，无法表达；团队共享、代提交、
  审计员跨 BU 只读等场景会退化为散落 if。
- **真实 K8s 安全面未验证**：gVisor RuntimeClass 是否可用、NetworkPolicy 是否被 CNI 真正执行、
  Pod 逃逸演练、metadata `169.254.169.254` 阻断、跨 BU Service 访问，均只在渲染/单测层。
  按规则 D4 上限 80%。
- **无 WORM/Merkle 锚定**：哈希链可防改单条，但攻击者可重算整条链；08 报告 E06 要求的每日 Merkle root +
  Object Lock 未实现。
- **凭据生命周期不足**：无 lease/续租/revoke-prefix/批量吊销/敏感凭据审批（B-26/B-27）。
- **预算 fail-open**：`modelgateway/quota.py:46-54` Redis 异常时 `return unlimited()`，
  与“失控 Agent 可烧穿月配额”的风险直接冲突。

### D5 企业集成：65%

**给分依据**

- OAuth2 自研 IdP 对接完整：`auth/oauth2.py` 授权码换 token、userinfo 优先、introspection 回退、
  `client_credentials` 服务令牌 + 每 client 限流；`test_oauth2_e2e.py` 两条 e2e 通过。
- MCP 网关是企业级骨架：注册/补丁/删除、租户 grant、工具 allowlist、tool_uid 哈希钉住、
  SSRF/DNS 目标校验、凭据代理、调用审计；`test_services.py::test_mcp_management_api_crud_and_pinning`
  在真实 HTTP 上验证。
- 租户存储：`runner/artifacts.py:53-61` 与 `presign.py:21-55` 把对象键强制在
  `<bucket>/tenants/<tenant>/<task>/` 前缀内，越界即 ValidationError。
- Harbor：`values.yaml:6-8` 配置 `registry.internal/tidal` 与 imagePullSecrets；镜像仓库接入点存在。

**扣分缺口**

1. **层级多租户未实现（本维最大缺口）**：`tidal/models.py:179` 的 `Tenant.kind` 只有
   `employee|team`；`schemas/tenants.py:28` 同样。全仓无 `OrgUnit`、`Membership`、`ProjectGrant`、
   `Clearance`、`org_path`、`bu/division/department`、`cost_center`、`data_domain`。
   08 报告 E08/E09/E10 要求的“治理租户（BU）+ 执行命名空间池 + 员工身份/配额主体”完全未落地；
   大型科技制造企业 用例 L1–L5（集团→BU群→BU→部门→科室）无法映射。
2. **MCP 只是通用框架，不是 41/60 连接器**：代码中没有 GitLab/Jenkins/Jira/Confluence/飞书/企微/
   Harbor 等具体 adapter；`specs/08` 是目录与规范，实际接入仍需按 E12/E13 建设。
3. **Harbor 仅配置占位**：无 project 分 BU、无 push 扫描、无 digest 固定/验签、无未签名镜像拒绝。
4. **SCIM/HR 生命周期缺失**：无入职/调岗/离职 saga、无孤儿账号对账、无 token 主动吊销（E11）。
5. **共享租户/代提交/审计员只读** 没有关系模型（B-29 ReBAC），只能靠零散 owner 判断。

### D6 数据主权与本地化：50%

**给分依据（已落地的部分）**

- **两层 egress 默认拒绝**：
  `deploy/helm/tidal-agent/templates/networkpolicy-platform.yaml` 在 `defaultDeny=true` 时创建
  `tidal-default-deny`（Ingress+Egress），并只放行 DNS/PG/Redis/S3/runner/model/mcp/K8s API/VM；
  `runner/renders/tenant.py` 为每个租户生成 `default-deny` + `allow-platform-egress`
  （仅 DNS、model-gateway、mcp-gateway、runner、对象存储）。
- **模型网关完全内网可部署**：OpenAI 兼容代理、上游端点由配置注入，无硬编码 SaaS；
  `TIDAL_MGW_MOCK` 支持离线开发。
- **审计本地化**：哈希链在 PG，审计查询/验证在本地 apiserver，无外部 SaaS 依赖。

**扣分缺口（对照 08 报告 E01–E20）**

1. **E03 模型端点白名单缺失**：`modelgateway/schemas.py:_validate_base_url` 只校验 scheme/host 存在，
   允许任意 `https://api.openai.com`；`config.py:_validate_http_scheme` 只限制 http/https。
   没有 `.corp.internal` 白名单、没有启动负向解析自检（`api.openai.com/huggingface.co/pypi.org`
   必须失败）。这把“禁外部模型 API”留成了运维约定，而不是运行时硬校验。
2. **E05 五层 egress 只做了两层**：无 CiliumClusterwideNetworkPolicy、无 FQDN/SNI 出口网关、
   无 DNS RPZ/禁 DoH/DoT、无 `169.254.0.0/16` 显式 deny（虽然默认拒绝可覆盖，但缺少显式证据）。
3. **E04 气隙 profile 缺失**：全仓 `airgap|air-gap|气隙` 零命中；无 A/B/C 档 values、无离线安装包、
   无签名清单/双向哈希/单向导入流水线。
4. **E19 本地遥测不完整**：只有 Prometheus/VictoriaMetrics；无 OpenTelemetry Collector、无 Loki/Tempo、
   无“移除 SaaS exporter / 抓包零外部连接”的验收脚本。
5. **E02 数据分级缺失**：无 `DataClass/Zone/ExportControl/SovereigntyProfile`；无 L1–L4 标签、
   无跨域流动矩阵、无出口管制 ABAC 属性。
6. **E06 审计 WORM 缺失**：无 180 天热 + 3 年冷、无 Merkle 锚定、无 WORM/Object Lock、无校验 API 的
   百万条性能证据。
7. **模型供应链**：无 Harbor 离线/内部 PyPI/npm/cosign 验签/SBOM 门禁（E14）。

> 结论：D6 的“网络默认拒绝”是真实资产，但“主权”要求的模型、供应链、遥测、审计、分级五条侧信道
> 只闭合了半条，50% 是诚实分。

### D7 可观测与可运维：67%（上限 80%）

**给分依据**

- **可观测资产齐全**：`deploy/grafana/dashboards/` 三张大屏（cluster-inference / tidal-scheduling /
  tenant）；`deploy/prometheus/rules/` 六组规则（SLO/headroom/queue/preemption/abuse/platform）+
  recording rules + Alertmanager 抑制路由；`deploy/tests/test_grafana.py`、`test_prometheus.py`
  对 JSON/规则做渲染校验；`promtool` 可用时额外跑规则测试。
- **HA 骨架真实**：所有 Deployment 默认 2 副本；`poddisruptionbudget.yaml` 覆盖六个服务；
  `scheduler/leader.py` + `fence.py` 实现 Redis lease、boot_id 防陈旧、PG CAS fence；
  HPA 覆盖 apiserver/model-gateway；`podAntiAffinity: hard`。
- **Runbook 有实质内容**：安装顺序（CRD→Koordinator→Kueue→平台→租户）、灰度 1%→10%→全量、
  回滚步骤、故障预案 A–D、etcd/apiserver/kubelet 调优、真实集群必跑清单、日常命令。

**扣分缺口**

1. **runner 生产装配缺失**（再次出现）：没有 informer/reconciler 的进程入口，compose 只暴露 health；
   Helm 部署的 runner 无法真正执行 Job。可运维性从“监控能看见”退化为“看见但不能工作”。
2. **DR 只有文档，没有实现**：runbook §3 写 RTO≤30min/RPO≤5min、PG 流复制、快照+WAL 恢复，
   但 chart 不安装 PG/Redis/MinIO（`values.yaml` 只给连接默认值），仓库无 backup CronJob、
   无 pg_dump/WAL 归档、无恢复演练脚本、无 DR 演练记录。
3. **无 Loki/Tempo/OTel**：架构简报 §3 写了 Loki + OpenTelemetry + LLM 调用追踪，实际 deploy 只有
   Prometheus/Grafana；日志只到 stdout，无集中查询与 trace 关联。
4. **无真实集群验证**：K8s e2e、Helm 渲染、Kueue/Koordinator 安装、抢占链、NetworkPolicy 执行
   均未在集群跑过；按规则上限 80%。
5. **告警只到 Alertmanager 配置**：无“告警到人/值班表/升级链”的落地证据；runbook 有流程但无演练。

### D8 工程质量：86%

**给分依据**

- 1899 条测试收集、进程退出 0、10 个 skip；域核心覆盖率 99%+，全仓 93%；
  `tidal/statemachine.py` 87% 是少数低于 90 的域文件。
- e2e 不是“假 HTTP”：`test_http_job_control.py` 用 ASGITransport 在 scheduler/runner 两个 app 间
  发真实请求，覆盖 launch 404→UpstreamError→回滚；`test_main_flow.py` 覆盖完整生命周期。
- 部署侧 112 条测试（Helm schema/Chart、Kustomize overlays、compose、Grafana、Prometheus、
  loadgen、bootstrap）通过；`values.schema.json` 拒绝 `latest`、生产关闭 TLS/NP/SM 等危险配置。
- 控制台 vitest 退出 0；`tsc -b && vite build` 产物存在；MSW contract 测试保证前后端契约。
- 代码组织总体遵守小文件/不可变/边界校验；域核心无 I/O，服务内适配器隔离。

**扣分缺口**

- `ruff check deploy` **29 errors**（`deploy/tests/` 的 I001/F401/PLW1510/ARG002/ANN001 等）。
  虽然平台/运行时/脚本 lint 全绿，但“全仓 ruff 全绿”的陈述不成立；部署测试是交付物的一部分。
- 文档/注释存在过时陈述（见 D9），说明“评审闭环”没有把文档一致性纳入门禁。
- 测试数量与文档记录（1544）不一致，说明迭代记录未持续更新；不是代码缺陷，但影响可审计性。
- 无 mutation testing、无性能回归门禁、无安全扫描（bandit/trivy）在 CI 的证据。

### D9 文档与 Spec：84%

**给分依据**

- 体量与结构优秀：11 份 Spec 合计 9,957 行；research 8 章 + 两套超大型企业用例（大型科技制造企业 1,692 行、
  大型科技制造企业 1,447 行）；ADR 63 行覆盖 D-001..011；runbook 362 行；市场扫描 32 条借鉴、数据主权 20 条增强。
- 文档不是营销稿：包含失败模式、反模式、量化估算、验收指标，能直接转成 Spec delta。

**扣分缺口（具体到行）**

1. `plans/specs/00-architecture-brief.md:15` 写“默认 20:00–08:00”，同文件 `:82` 写“18:00–08:00”；
   `ADR-004:24` 仍写 20:00；实际 `tidal/config.py` 与 `01a:177` 是 18:00。三处不一致。
2. `01a-domain-contract.md:129` 的 `Hysteresis` 注释写 θ_start=0.35/θ_stop=0.20，
   同文件 `:175` 与 D-019 写 0.25/0.15；实现按后者。
3. `01a:202` 写“密度上限 48/节点”，同文件 `:176` 与 D-018/架构简报 `:146` 写 96；实现按 96。
4. `deploy/README.md:56,131`、`plans/specs/07-runbook.md:99,358` 仍称“platform 尚无 alembic.ini/
   迁移目录”，但 `platform/alembic/` 与 `alembic/versions/0001_initial_schema.py` 已存在，属过时陈述。
5. `QUESTIONS.md` 技术债 ①“PG 仓储/DDL/Alembic 接线处理中”已被 Wave5 提交部分解决，但未回写；
   迭代记录与代码事实脱节。
6. 市场扫描 07 的 P0 借鉴 B-18/B-21/B-26、数据主权 08 的 E01–E20 没有进入 Spec 的“实现状态表”，
   读者无法区分“已设计/已实现/未实现”。

### D10 结果分发与结算：78%

**给分依据**

- Distributor 不是空壳：`planner.py` 做 host/repo/branch scope 校验；
  `executor.py` 有 git/file/webhook 三条 dispatch、独立重试、幂等锁、审计、通知；
  `gitproxy.py` 非快进回退 MR、绝不 force-push；`filesync.py` 前缀校验；
  `webhook.py` SSRF 校验；`jit.py` 短令牌 minter。
- 通知：`notifier/channels.py` 实现 in-app、IM webhook（SSRF 守卫）、SMTP email 三通道；
  `dispatcher.py` 有 deadletter；e2e 验证 fan-out。
- 结算：`SettlementRecord` 状态机 pending→confirmed→settled/disputed，
  `settlement_service.py` 做 RBAC scope、审计、非法迁移拒绝；e2e 跑通。
- 用量：`usage_service.py` 按日聚合 CPU·h/token，CSV 导出。

**扣分缺口**

- **B-18 多仓 changeset 缺失**：单 `DistributionTarget`，无 plan/changeset/preview/partial；
  批量 PR 风暴、按团队聚合通知、独立 repo 重试都无。
- **B-19 声明式 changeset spec 缺失**：无 `distribution.yaml`、无 preview→execute。
- **token in/out 未分离**：`usage_service.py:83-99` 的 `tokens_out=0`，结算/成本归因无法解释
  “输入/输出各花多少”（B-25 半成品）。
- **B-27 JIT 审批缺失**：敏感 repo 只有注册时同意，无每次任务申请+审批+时限。
- **B-28 会话回放缺失**：MCP 有调用审计，但无按 task_id 的工具调用序列回放/控制台视图。
- 结算定价是静态配置（`cost_cpu_hour`/`cost_per_1k_tokens`），无 BU 分摊、预算闸、争议复核流。

---

## 3. 市场借鉴与超大型企业增强吸收审计

### 3.1 07 报告 P0 借鉴项（节选，按“是否吸收”判定）

| 编号 | 能力 | 代码事实 | 判定 |
|---|---|---|---|
| B-02 | 配额借用上限 | `kueue.py` 有 nominalQuota/lendingLimit，`values.yaml` 有 cohort/borrowingLimit；无租户级保底/借用/回收策略 | 部分 |
| B-03 | 超额/可回收 | watchdog 紧急抢占 + preemption 有；无 over-quota 计费/回收策略 | 部分 |
| B-04 | 队列位置与 ETA | `scheduler/eta.py` + `QueueStatusService` + 控制台 `TaskQueuePosition`；8 条 ETA 单测 | 已实现 |
| B-05 | 准入 dry-run | `routers/tasks.py` 无 dry-run 端点 | **缺失** |
| B-07 | 抢占分级 | 按 priority/checkpoint/newest/large 选victim；无 lower/equal/higher 三档回收语义 | 部分 |
| B-14 | 事件日志与重放 | 有 task 事件与 checkpoint；无步骤级 append-only 事件日志/确定性重放 | 部分 |
| B-16 | 企业 Agent 控制平面 | MCP 注册/白名单/pinning/activity 审计；无 Agent 清单/模型钉住/企业 activity 视图 | 部分 |
| B-18 | 多仓批量变更 | 无 changeset/plan/preview/partial，单 target | **缺失** |
| B-20 | 自托管 AI 网关 | 网关全内网可部署；无“外部端点启动失败”自检 | 部分 |
| B-21 | 虚拟密钥层级 | 无 virtual key 签发；只有 JWT claims + task token_budget；无模型白名单 | 部分（弱） |
| B-22 | 预算防绕过 | `service.py:3` 顺序为“tenant limiter → task budget → daily quota → model resolution”，预算在解析前；但预算是 task 级，非 per-model；Redis 故障 fail-open | 部分（弱） |
| B-23 | 多端点回退/熔断 | `circuit.py` + `routing.py` + `test_failover.py`/`test_circuit.py` | 已实现 |
| B-25 | 请求级成本归因 | `metering.py` 记录 tenant/task/model/tokens；usage 的 tokens_out 恒 0 | 部分 |
| B-26 | 动态凭据租约 | vault 无 lease_id/续租/revoke-prefix/批量吊销 | **缺失** |
| B-30 | OPA 准入 | 全仓无 OPA/Gatekeeper/Rego | **缺失** |
| B-31 | 软件目录 | 模板 API + 版本不可变；控制台无目录页 | 部分 |
| B-32 | 脚手架/dry-run | 向导 + JSON Schema 表单；无 dry-run 预览 | 部分 |

### 3.2 08 报告 20 条增强（E01–E20）

- **完全未落地**：E01 主权 Spec10、E02 数据分级模型、E04 气隙 profile、E07 OPA/ABAC、
  E08 OrgUnit/Membership/ProjectGrant/Clearance、E09 命名空间池/Capsule、E10 ClusterQueue per BU、
  E11 SCIM 生命周期、E12 adapter SDK、E13 60 系统目录落地、E15 KMS/HSM/国密、
  E16 出口管制、E17 跨域共享、E18 BU chargeback、E20 控制台合规视图。
- **部分落地**：E03（网关内网化，缺端点白名单/负向自检）、E05（两层 egress，缺 Cilium/网关/DNS）、
  E06（哈希链，缺 WORM/Merkle）、E14（Harbor 配置，缺离线/验签/SBOM）、
  E19（Prometheus，缺 OTel/Loki/零外联验收）。

> 这与 git 历史一致：`9cab654 docs: data sovereignty + hierarchical tenancy + MCP full integration`
> 是**文档提交**，后续 Wave5 做的是分发/通知/PG 迁移，没有吸收这 20 条增强。因此 D5/D6 的低分不是
> “文档没写”，而是“写了但没实现”。

---

## 4. 排序缺口清单（权重影响 × 可行性）

> 排序原则：先修“高权重 × 低工作量 × 阻断主链路”的项；再修“高权重 × 中工作量”的企业能力；
> 最后是“必须依赖真实环境”的验证项。工作量为人日粗估，含测试不含跨团队协调。

| # | 缺口 | 影响维度 | 影响说明 | 建议方案 | 对应借鉴/增强 | 优先级 | 工作量 |
|---:|---|---|---|---|---|---|---|
| 1 | **runner 生产进程装配缺失**：无 `runner/main.py`；compose 用空 `RunnerServices()`；Dockerfile 默认 apiserver；Helm 未覆写 command | D2 14 / D7 10 | 生产环境 launch/drain 502，主链路实际不可用；这是“可否上线”的一票否决 | 新增 runner 入口：装配 `KubernetesGateway` + `JobControlService` + `Informer/Reconciler` + `HeartbeatService` + `PresignService`；compose/Helm 显式 command；补 `helm test` 冒烟 | 自身架构（01a §6/§11） | **P0** | 2–3 |
| 2 | **层级多租户 + ABAC 缺失**：Tenant 仅 employee/team，无 OrgUnit/Membership/ProjectGrant/Clearance/org_path | D5 12 / D4 16 | 无法服务 大型科技制造企业 类 30 万员工组织；跨 BU 隔离、项目授权、密级、审计员只读全部无法表达 | 按 08 §2.2/§3 增补 frozen 域模型；PG 配额树；Capsule Tenant per BU + namespace pool；OPA PEP-1/3 先行，PEP-2/4 后置；硬拒绝不可覆盖 | E07/E08/E09/E10、B-29、B-30 | **P0** | 20–30 |
| 3 | **数据主权基线缺失**：模型端点无内网白名单/启动负向自检；无 Cilium/DNS RPZ/L3 网关；无气隙 profile | D6 8 / D4 16 | “数据不出域”目前靠网络策略两层，改一个 ConfigMap 即可接外部 API；无法向合规证明 | E03：`base_url` 必须 `*.corp.internal`，启动解析 `api.openai.com/huggingface.co/pypi.org` 必须失败；E05：Cilium 默认拒绝 + 出口网关 + DNS RPZ；E04：A/B/C 三档 values + 离线包 | E03/E04/E05 | **P0** | 10–15 |
| 4 | **模型预算 fail-open + 无模型白名单**：Redis 故障直接放行；Principal 无 allowed_models；预算在 model resolution 前但非 per-model | D1 12 / D2 14 / D4 16 | 失控 Agent 可烧穿月配额；别名/部署切换无白名单约束，重蹈 LiteLLM #24770 | 预算改为 fail-closed（或降级到只读/拒绝）；JWT 增加 `tidal:models`，网关在别名解析后校验；预算 key 含 (tenant, task, model)；变更审计 | B-21/B-22 | **P0** | 3–5 |
| 5 | **多仓 changeset 缺失**：单 DistributionTarget，无 plan/changeset/preview/partial | D2 14 / D10 4 | “一夜改几百 repo”退化为单仓执行器，P0 场景不成立 | 新增 `distribution_plan` + `changeset` 模型；preview→execute；每 repo 独立状态/重试；partial 汇总；draft PR 优先 + 团队聚合通知 | B-18/B-19 | **P0** | 8–12 |
| 6 | **凭据无租约生命周期**：JIT 只有 TTL 上限与任务结束吊销；无 lease_id/续租/revoke-prefix/批量吊销/审批 | D4 16 / D10 4 | 长任务会过期；离职/异常无法批量收敛；敏感 repo 无审批 | 新增 `credential_lease` 表；TTL 过半续租并重新校验 owner/task；任务结束/取消/窗外/跨 owner 自动 revoke；`revoke-prefix` 按 uid；敏感凭据 `requires_approval` + 审批审计 | B-26/B-27 | **P0** | 5–8 |
| 7 | **数据分级 + 审计 WORM 缺失**：无 L1–L4/Zone/ExportControl；审计仅哈希链无 Merkle/WORM | D6 8 / D4 16 | 无法做密级继承、出口管制硬拒绝、等保“审计防篡改”证据 | E02：`DataClass/Zone/ExportControl/SovereigntyProfile` + 单测；E06：每日 Merkle root 签名 + WORM 桶 + 校验 API（100 万条<5s）；L4 独立池/独立 KEK | E02/E06、E15/E16 | **P0/P1** | 8–12 |
| 8 | **真实集群验证门禁未执行**：PG 集成 10 skip、无 K8s e2e、无真实 10k 报告 | D3 10 / D7 10 / D8 10 | 所有“已实现”只到 fake-first；上线风险不可量化 | 按 runbook §7 建预发集群：PG 迁移/SKIP LOCKED/审计链、gVisor RuntimeClass、Kueue HoldAndDrain、抢占恢复≥99%、NetworkPolicy 逃逸演练、loadgen real 10k；报告入库 | runbook §7、B-02/B-03 | **P0（环境依赖）** | 10–15 |
| 9 | **控制台目录/模板/dry-run 缺失** | D2 14 / D1 12 | 用户只能填表单，不能“选模板→预览→提交”；模板治理与配额影响不可见 | 增加 Templates 目录页 + JSON Schema 表单（已有 ParamFormRenderer）+ dry-run 抽屉（窗口/配额/ETA/token 成本）；模板版本历史 | B-31/B-32/B-05 | P1 | 5–8 |
| 10 | **可观测缺口：无 OTel/Loki/Tempo，无集中日志与 trace** | D7 10 | 故障定位靠 kubectl logs；LLM 调用无法按 task 追踪 | OTel Collector DaemonSet 仅域内 OTLP；Loki/Tempo 自建；移除 SaaS exporter；加“零外部连接”抓包验收 | E19、B-25 | P1 | 5–8 |
| 11 | **DR 未实现**：无备份 CronJob/WAL 归档/恢复演练，chart 不装数据服务 | D7 10 | RTO/RPO 只写在 runbook，无法证明 | 引入 PG Operator 或外部 RDS + 每日全备/WAL 归档；MinIO 版本化；季度恢复演练；备份成功/失败告警 | 自身 runbook §3/§4 | P1 | 8–12 |
| 12 | **MCP 连接器未落地**：只有通用 registry，无 41/60 adapter | D5 12 | 员工仍需上传快照，无法自动读上下文 | 按 E12 建 adapter SDK + 私有 registry + 契约测试；W0 9 个 P0 连接器先行 | E12/E13 | P1 | 15+ |

**Top 8 一句话版**：
1) runner 生产装配；2) 层级租户 + ABAC；3) 模型内网白名单/五层 egress/气隙；
4) 预算 fail-closed + 模型白名单；5) 多仓 changeset；6) 凭据租约；
7) 数据分级 + 审计 WORM；8) 真实 PG/K8s/10k 验证。

---

## 5. 反 inflate 与未验证项清单

以下能力**不计满分**，即使文档/测试声称支持：

| 能力 | 现状 | 为何不计满分 |
|---|---|---|
| PG 队列 10k 真实吞吐 | 只有 fake Session 单测 + 10 条 skip 集成 | 未在真实 PG16 跑 `dequeue_batch(500)` p95 |
| K8s Job 下发/抢占/恢复 | fake launcher + ASGI HTTP e2e | 无真实集群、无 gVisor RuntimeClass、无 Kueue/Koordinator |
| gVisor 隔离 | 渲染 + fail-closed 单测 | 无逃逸演练、无 CNI 策略执行验证 |
| 10k 并发 | 虚拟时钟仿真 20k 提交 | 无真实控制面压测报告；report.py 明示 fake 替代 |
| OAuth2/OIDC | 单测 + e2e（mock IdP） | 未接企业真实 IdP，未做 JWKS 轮换/时钟偏移演练 |
| 模型网关 | mock/故障注入测试 | 未接真实 DeepSeek 端点，未做真实限流/预算压测 |
| 审计防篡改 | 哈希链 + advisory lock | 无 WORM/Merkle 锚定，攻击者可重算整链 |
| HA/DR | 2 副本 + PDB + leader + runbook | 无真实主备切换、无备份恢复演练 |
| 数据主权 | 两层 NetworkPolicy | 无模型端点白名单、无气隙、无 DNS/Cilium/OTel/WORM |

---

## 6. 结论与下一轮建议

**整体 75.2 / 100**，处于“骨架真实、主链路 fake-first 闭环、企业能力与生产运维未闭环”的阶段。
它不是“Demo”：域模型、安全不变量、e2e、部署测试、控制台都有真实证据；但它也远未到 95：
D5/D6 的缺失是产品定位级缺口（超大型企业要求），D2/D7 的 runner 装配是上线级缺口，
D3/D4 的真实集群验证是风险级缺口。

**下一轮（Round 1）建议只做三件事，确保边际收益最大**：

1. **先修 runner 生产装配**（2–3 人日）：这是唯一“低工作量 × 阻断主链路”的项，修完后
   `helm install` 才可能真正跑通提交→Job→回写。
2. **写 Spec delta：OrgUnit/ABAC + 数据主权基线**（3–5 人日文档 + 10–15 人日实现）：
   先在域模型与 OPA PEP-1/3 落地，再补 egress/端点白名单；这两块合计权重 28，是 95 目标的必经之路。
3. **建立真实集群验证门禁**（环境依赖）：把 runbook §7 变成 CI/预发必跑清单，产出第一份真实
   `loadgen-10k` 报告与 PG/K8s e2e 记录。没有这份证据，D3/D4/D7 永远卡在 80% 上限。

**Round 1 预期**：若完成 1 + 模型白名单/预算 fail-closed + 凭据租约，整体可到 **80–82**；
若同时完成层级租户/ABAC 与真实集群验证，可到 **86–88**；达到 95 仍需数据主权全闭环
（气隙/供应链/WORM/OTel）与多仓 changeset/连接器落地。

---

## 附录 A：关键证据索引

| 主题 | 文件/测试 |
|---|---|
| 域模型与不可变 | `platform/tidal/models.py`、`tidal/ports.py`、`tidal/statemachine.py` |
| 安全不变量 | `platform/tests/unit/distributor/test_security_invariants.py`（6 条） |
| Vault 三重绑定/JIT | `platform/tests/unit/vault/test_vault_use.py`、`test_vault_jit.py`、`test_vault_admin.py` |
| 沙箱 fail-closed | `platform/services/runner/sandbox.py`、`platform/tests/unit/runner/test_sandbox.py` |
| 租户网络策略 | `platform/services/runner/renders/tenant.py`、`platform/tests/unit/runner/test_tenant_render.py` |
| 平台网络策略 | `deploy/helm/tidal-agent/templates/networkpolicy-platform.yaml` |
| 审计链 | `platform/tidal/audit.py`、`platform/tidal/adapters/pg_aux.py:99-120`、`test_audit_chain.py` |
| 主链路 e2e | `platform/tests/e2e/test_main_flow.py`、`test_branches.py`、`test_http_job_control.py` |
| 分发/结算 e2e | `platform/tests/e2e/test_distribution_flow.py`、`test_settlement_flow.py` |
| 10k soak | `deploy/tests/test_loadgen_sim.py::test_10k_soak`、`scripts/loadgen/scenarios/10k-steady.yaml` |
| 模型网关 | `platform/services/modelgateway/{service,quota,routing,circuit}.py`、`tests/unit/modelgateway/` |
| MCP 网关 | `platform/services/mcpgateway/{registry,pinning,ssrf,credentials,audit}.py`、`tests/unit/mcpgateway/` |
| HA | `platform/services/scheduler/{leader,fence}.py`、`templates/poddisruptionbudget.yaml`、`templates/hpa.yaml` |
| 运维/DR | `plans/specs/07-runbook.md:169-197`、`deploy/prometheus/rules/`、`deploy/grafana/dashboards/` |
| 市场扫描 | `plans/research/07-market-scan.md` §3（B-01..B-32）、§4.1–4.8 |
| 数据主权 | `plans/research/08-data-sovereignty-enterprise.md` §1–§5（E01–E20） |
| 超大型企业需求 | `plans/usecases/mfg-type-manufacturing.md:48-55`、`rnd-type-rnd.md:42-48` |
| 文档矛盾 | `00-architecture-brief.md:15/82`、`ADR-004:24`、`01a:129/175/202`、`deploy/README.md:56/131` |

## 附录 B：本次实测输出摘要

```
platform: 1899 tests collected, exit 0, 10 skipped
coverage: TOTAL 16730 statements, 1214 missed, 93%
ruff platform/agent-runtime/scripts: All checks passed!
deploy tests: 112 passed, 2 skipped in 13.17s
ruff deploy: 29 errors (deploy/tests/*)
console vitest: exit 0, 20 test files / 116 test declarations
console build: dist/ present (tsc -b && vite build)
```