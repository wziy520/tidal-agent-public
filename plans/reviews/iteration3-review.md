# TidalAgent 迭代 3 独立复评（Iteration 3 Review）

> 评审角色：独立成熟度评审专家（fresh eyes，未参与实现，与 iter1/iter2 评审相互独立）
> 评审日期：2026-11-22 ｜ 代码基线：`2101ecc feat: iter3 enforcement active + real DR/gVisor/scale evidence + CI`
> 评分基准：`plans/MATURITY.md`（10 维权重合计 100，停止条件 ≥95，反 inflate 规则）
> 对比基准：iter2 `plans/reviews/iteration2-review.md`（86.8）、基线 75.2
> 真实基础设施证据：`plans/reviews/infra-verification.md`、`infra-verification2.md`、`/tmp/tidal-dr-evidence/*`、`/tmp/tidal-load-reports/*`
> **本轮结论：整体 90.9 / 100，未达到 95 停止条件。** 迭代 3 是一次“把 iter2 的接线债真正接上 + 用真实容器/集群补 DR/gVisor/规模证据”的实质性迭代：PEP-3/PEP-4 已进入真实请求路径、ABAC 默认 enforce、QuotaTree 与 NamespacePool 已进入提交/调度/生产装配、WORM/审批仓切换为 PG 持久化、真实 PG failover/PITR 与 runsc 已复现。但真实 10k、多节点/Kueue、出口网关真实转发、默认 HA/备份、KMS 分离、成本口径与控制台计划页仍未闭合，D6/D9/D10 基本原地踏步，构成 95 前的剩余天花板。

---

## 0. 评审方法与反 inflate 声明

本报告不接受“文档自述/提交信息自述”作为能力证据。所有给分必须落到三类之一：**可执行测试名、可定位代码路径、可复现命令输出**。凡只有模板/渲染而无运行时证据的能力，按 `MATURITY.md` 反 inflate 规则处理：未经真实集群验证的维度上限 80%，除非 fake-first 覆盖 + runbook 明确清单 + 降级安全论证齐备。

本轮**亲自复跑**的全部命令与结果（非引用实现方自述）：

```bash
# 1) 全量平台测试
cd platform && .venv/bin/python -m pytest tests -p no:warnings -q
# 2542 collected，2515 passed，27 skipped，0 failed（exit 0）

# 2) 覆盖率
.venv/bin/python -m coverage run --source=tidal,services -m pytest tests -p no:warnings -q
.venv/bin/coverage report
# TOTAL 24961 statements，1864 missed，93%

# 3) 真实 PG/Redis 集成（tidal-pg:55432 / tidal-redis:56379）
TIDAL_TEST_PG_DSN=postgresql+asyncpg://postgres:tidal@localhost:55432/tidal \
TIDAL_TEST_REDIS_URL=redis://localhost:56379/0 \
.venv/bin/python -m pytest tests -m integration -q
# 26 passed，1 skipped（K8s 用例默认门控）

# 4) 真实 kind K8s gateway（kind-tidal-load，TIDAL_TEST_K8S=1 + NO_PROXY）
.venv/bin/python -m pytest tests/integration/test_k8s_gateway_real.py -q
# 1 passed（冷启动读、具名 SSA、幂等、get/list/delete 全走真实 kube-apiserver）

# 5) 静态检查
platform/.venv/bin/ruff check .
# All checks passed!（iter2 的 3 个错误已清零）

# 6) 部署
PYTHONPATH=platform platform/.venv/bin/python -m pytest deploy/tests -q
# 162 passed，4 skipped
/tmp/helm-dl/darwin-amd64/helm lint deploy/helm/tidal-agent      # 0 failed
/tmp/helm-dl/darwin-amd64/helm template tidal deploy/helm/tidal-agent  # exit 0，67 docs
kubectl kustomize deploy/kustomize/overlays/prod                  # exit 0
# promtool 未安装，Prometheus 规则仍只做 YAML 结构校验

# 7) 控制台
cd console && npx vitest run   # 25 files / 136 tests passed
npm run build                  # tsc + vite build 成功
```

**取证限制（必须计入结论）**：
1. 真实 failover/PITR/gVisor/500 Job 的**运行时证据来自 `infra-verification2.md` 及 `/tmp/tidal-dr-evidence`、`/tmp/tidal-load-reports` 的产物**；本轮我复核了 JSON/MD 产物内容与脚本可执行性，未重新拉起 8CPU kind 全量压测（耗时且非必要，产物中的时间戳、指标与脚本逻辑自洽）。
2. 原生 PostgreSQL streaming replication 的 RTO≈3s 是**单宿主 Docker 网络下界**，不等于跨 AZ/CNPG operator 的生产 RTO。
3. `promtool`、GitHub Actions 运行环境不在本机，Prometheus 规则语义与 CI 全流程未在本轮真实执行。
4. 10 服务 + agent-runtime + console 镜像构建结果引用 `infra-verification2.md`（425–430MB / 209MB / 124MB），本轮未重复 `docker build`。

---

## 1. 十维评分表

| 维度 | 权重 | 得分 | 加权 | iter2 | Δ | 一句话结论 |
|---|---:|---:|---:|---:|---:|---|
| D1 架构与设计 | 12 | 94% | 11.28 | 91 | +3 | 四处“实现了未接线”已接上，CI/镜像补齐；policy 仍非独立 Deployment，出口网关仍决策服务 |
| D2 核心功能 | 14 | 93% | 13.02 | 92 | +1 | PEP-3 进入工具主路径、Helm runner command 闭合；控制台计划页与 tokens_out 仍缺 |
| D3 规模与性能 | 10 | 86% | 8.60 | 80 | +6 | 真实 500 Job/抢占恢复 1.0/真实 PG 已证；真实 10k、多节点/Kueue 仍缺，仅部分解除上限 |
| D4 安全与隔离 | 16 | 92% | 14.72 | 84 | +8 | gVisor 真实运行、WORM/审批 PG 持久化、ABAC enforce、PEP-3/4 入路径全部闭合；逃逸演练/KMS 仍缺 |
| D5 企业集成 | 12 | 92% | 11.04 | 88 | +4 | 配额树/命名空间池进入提交/调度/生产；真实 MCP adapter、Harbor 自动化、真实 IdP SCIM 仍缺 |
| D6 数据主权 | 8 | 86% | 6.88 | 85 | +1 | WORM 落 PG 提升合规审计耐久性；出口网关仍无转发、启动自检默认关、RPZ 未挂载 |
| D7 可观测与运维 | 10 | 89% | 8.90 | 80 | +9 | 真实 failover RTO≈3s/RPO0、PITR RPO0 闭合上限理由；默认 HA/备份仍关、CNPG/告警/LGTM 未验 |
| D8 工程质量 | 10 | 94% | 9.40 | 91 | +3 | 2542 测试/93% 覆盖/ruff 全绿/CI 9 job/10 镜像；CI 未真跑、gateway 覆盖 53% |
| D9 文档与 Spec | 4 | 88% | 3.52 | 88 | 0 | Spec10/11 仍充实；iter2 指出的时间/θ/密度/alembic 矛盾**未修**，且 Spec10 仍写默认 shadow |
| D10 分发与结算 | 4 | 89% | 3.56 | 89 | 0 | changeset 状态机仍真实；tokens_out 恒 0、无计划控制台、静态计价未改 |
| **合计** | **100** |  | **90.9** | **86.8** | **+4.1** | **未达 95；距停止条件 4.1 分（按四舍五入 90.92）** |

> 逐项加权核对：11.28+13.02+8.60+14.72+11.04+6.88+8.90+9.40+3.52+3.56 = **90.92**。

---

## 2. 分维详评（给分证据 / 扣分缺口）

### D1 架构与设计成熟度：94%（iter2 91，+3）

**给分依据**

1. **iter2 指出的四处“实现但未接线”全部闭合**：
   - `services/mcpgateway/pipeline.py:198` 在 `_prepare` 中先调 `_authorize_policy`，再 `_credential_or_deny`，即 **PEP-3 工具/凭据决策发生在任何凭据获取之前**；`bootstrap.py:125` 在仅有 `policy_client` 时自动构造 `ToolPolicyGate`，不再依赖单测手工注入。
   - `services/apiserver/routers/usage.py:44-111` 的 `_authorize_export` 对 CSV 导出调用 `DataReadGateway.read`，**PEP-4 已进入真实导出路径**，拒绝返回 403、审计故障 503（fail-closed）。
   - `services/policy/quota_gate.py` 新增 `OrgQuotaGate`，被 `services/apiserver/app.py:187` 的 `_org_quota_gate` 构造并注入 `TaskService(org_quota=...)`，以及 `services/scheduler/main.py:181` 的调度准入；`loop_phases.py:80-82` 用其 `exclusions` 排除超额租户。
   - `services/wiring/production.py:330` 生产默认 `PooledNamespacePool(NamespacePool(...))`，`StaticNamespacePool` 仅保留在 `runner/main.py:90` 的**显式 memory 开发路径**。
2. **持久化适配器落地**：`tidal/adapters/pg_worm.py`（append-only + DB trigger）、`pg_approval.py`、`pg_lease.py`、`pg_org.py`、`pg_changeset.py` 均在 `wiring/enterprise.py:110-160` 按 `session_factory` 注入，取代内存实现。
3. **交付工程补齐**：`.github/workflows/ci.yml` 含 9 个 job（lint/test/helm/build/build-agent-runtime/build-console/loadgen-smoke/security/publish），`deploy/docker/Dockerfile` 多 target 覆盖 10 个服务，`agent-runtime/Dockerfile`、`Dockerfile.console` 齐备。
4. **组合根仍严格**：`build_production_runtime` 缺 PG/Redis/K8s/S3 即失败，镜像 tag 拒绝 `latest`（`values.schema.json`）。

**扣分缺口**

- **policy 仍不是独立部署单元**：Helm `templates/` 无 `deployment-policy.yaml`，生产走 apiserver/runner 进程内 `OpaStylePDP`；虽然 CI 构建了 `policy` 镜像，但独立 OPA sidecar/HTTP 扩展路径未编排。
- **出口网关仍是“决策 API”而非转发**：`services/egressgateway/routes.py` 只有 `/check`，`config.py` 的 `egress_internet_proxy_enabled` 无消费方；架构上“唯一出域路径”的闭环仍缺。
- 这两点属于架构完整性的最后一段，故 94 而非 95。

### D2 核心功能完整度：93%（iter2 92，+1）

**给分依据**

1. **PEP-3 成为工具调用功能的一部分**：`pipeline.py` 的 `_prepare` 现在对 `server:tool` 做工具级与凭据级双重 ABAC 判定，拒绝即 `FORBIDDEN` 且不注入凭据；`tests/unit/mcpgateway/test_pipeline_policy_gate.py`（94 行新增）与 `test_bootstrap_policy_wiring.py` 验证装配。
2. **集群 runner 入口闭合**：`deployment-runner.yaml` 渲染出 `command: [python, -m, services.runner.main]`；`deploy/tests/test_helm_chart.py:194` 断言 command 与 `TIDAL_POLICY_MODE=enforce`、namespace pool 20/5000 默认值。
3. E6 三方式自助、500 repo changeset、主链路 e2e 保持全绿（`test_main_flow`、`test_multi_repo_changeset`、`test_selfservice_*`）。

**扣分缺口**

- **控制台仍无 changeset/plan 视图**：`console/src` grep `distribution-plans|changeset|DistributionPlan` 零命中；500 repo 能力仍只能经 API 使用。
- **`tokens_out` 仍恒 0**：`services/apiserver/services/usage_service.py:98` 仍 `tokens_out=0`，成本归因未闭环。

### D3 规模与性能：86%（iter2 80，+6，**上限部分解除**）

**给分依据（真实集群）**

- **真实 500 Job**（`/tmp/tidal-load-reports/loadgen-k8s-real-...t064903z.json`）：`jobs_submitted=500`、`jobs_succeeded=500`、`lost=0`、`duplicates=0`；5 波×100，提交 p95 0.732s，完成 p95 79s，wall 423s。
- **真实抢占恢复**（`...t070625z.json`）：35 低优 / 15 高优，`disrupted_low_pods=16`，高优 15/15 成功，低优 35/35 最终成功，`recovery_rate=1.0`，`preemption_triggered=True`。
- **真实 PG/Redis**：本轮复跑 26 passed（SKIP LOCKED 50 任务/10 并发零重复、两阶段队列表、审计链篡改检测、锁/fence/令牌桶）。
- fake-first 20k soak（`deploy/tests/test_loadgen_sim.py::test_10k_soak`）仍在，作为语义层互证。

**扣分缺口与上限裁定**

- **真实 10k 同时运行仍未做**：报告明确“500 是真实 Job 总数，峰值并发约 100（受单节点 8CPU/CRI 限制），不宣称 500 并 发”；rubric D3 的首要评估点是“10k 同时运行验证”，该项未达成。
- **多节点/Kueue/Koordinator 未验**：kind 单节点 all-in-one，未装 Kueue，配额借用/抢占恢复 ≥99% 仍只有仿真。
- **裁定**：iter2 的 80% 上限理由（无真实集群证据）已被真实 500 Job/抢占/真实 PG/Redis 消除，故**解除 80% 上限**；但 10k/多节点缺失使本维**不能给到 88–90**（88 意味着接近生产规模验收）。本轮给 **86%**，与 `infra-verification2.md` 自评的 84–86 一致；坚持不按提示区间上浮，是反 inflate 的直接体现。

### D4 安全与隔离：92%（iter2 84，+8，**上限解除**）

**给分依据（本维本轮跃迁最大）**

1. **ABAC 默认 enforce 已落地**：`tidal/config.py:109` 默认 `enforce`；`configmap-platform.yaml:19` 渲染 `TIDAL_POLICY_MODE: "enforce"`（我实测 `helm template` 第 491 行为 `"enforce"`）；`TIDAL_POLICY_FAIL_MODE: "closed"`。
2. **PEP-3 真实入路径**：见 D1/D2，`_authorize_policy` 在凭据获取之前；`test_pipeline_policy_gate.py` 覆盖工具拒绝、凭据拒绝、允许三态。
3. **PEP-4 真实入路径**：`test_data_export_pep4.py` 在 ASGI HTTP 上验证“离职成员导出 CSV 返回 403 + `subject_inactive` + 审计 `data.export` deny”。
4. **WORM 从内存变 PG 持久化**：`tidal/adapters/pg_worm.py` + `alembic/versions/0008_worm_approvals.py` 的 `worm_object` 表由 **DB trigger 拒绝 UPDATE/DELETE**，内容寻址、幂等、覆盖即 `WormViolation`；`test_pg_worm_approvals.py`（integration，真实 PG）验证跨会话/重启可读与不可删改。
5. **审批仓 PG 持久化**：`PgApprovalRepo` + `credential_approval` 表；`test_pg_worm_approvals.py` 验证双副本可见、过期 sweep、重启后状态不丢。
6. **gVisor 真实运行**：`/tmp/tidal-dr-evidence/gvisor-kind.md` 显示 runsc `release-20250820.0`、RuntimeClass `gvisor`、`crictl` 运行时 `io.containerd.runsc.v1`、`/proc/version` 为 gVisor 4.4.0 伪内核、dmesg “Starting gVisor...”；生产 `SandboxPreflight` 正向 PASS（`untrusted` 需 gvisor RuntimeClass + sandbox 节点）。
7. 既有 lease PG CAS、预算 fail-closed、Merkle/锚定仍绿。

**扣分缺口**

- **未做逃逸/syscall 模糊/NetworkPolicy 出口与横向演练**；gVisor 为 ptrace 平台（kind 无 KVM），性能与生产不完全等价。
- **签名器仍是 HMAC**：`wiring/enterprise.py:67` 的 `_signer` 用 `TIDAL_MERKLE_SIGNING_SECRET`/`dev_auth_secret`，`key_ref="kms://..."` 只是标签，无 KMS/HSM，密钥与审计管理员分离论证不足。
- **WORM 是 PG 表级不可变，非 S3 Object Lock**：DBA/超级用户仍可 `DROP TRIGGER`；`minio-worm.yaml` 桶模板未被 `WormStore` 消费。
- 故 92 而非 95：核心运行时隔离与持久化已真，但“渗透面闭合 + 密钥分离”未完成。

### D5 企业集成：92%（iter2 88，+4）

**给分依据**

1. **配额树进入生产提交/调度**：`OrgQuotaGate` 被 `TaskSubmitter`（提交时 `check_tenant`，拒绝以 `QuotaExceeded` 在写任务行之前抛出）与 scheduler（`exclusions`）共同使用；`test_org_quota_submit.py` 在 ASGI HTTP 上验证“叶子/父层配额第二次提交 429、任务表零新增、错误信息含限制祖先”；`test_quota_gate.py`（159 行）与 `test_loop.py` 覆盖调度排除。
2. **命名空间池进入生产装配**：见 D1；`test_production_namespace_pool.py` 验证 acquire 创建 Namespace+SA+NetworkPolicy、上限 5000 拒绝、同部门两任务共享一个 namespace、release 回收。
3. 层级 org/SCIM/PAT/MCP 自助能力保持（iter2 已验），`pg_org.py` 持久化。

**扣分缺口**

- **41 个 MCP 连接器仍只有目录元数据**：`mcp_catalog.py` 提供名称/类别/工具清单，无 GitLab/Jenkins/Jira/飞书/企微/Harbor 真实 adapter 与契约测试（E12/E13）。
- **Harbor 仍停留在配置层**：`values.yaml`/configmap 有 registry 与 `TIDAL_REGISTRY_MODE=harbor`，无按 BU 建 project、push 即扫描、digest 固定/未签名拒绝的运行验证。
- **SCIM 仅内部 saga**：未接真实企业 IdP 的 SCIM 2.0 schema/分页/限流/重放演练。
- **Tenant API schema 未开放 `org_unit`**：`schemas/tenants.py:35` 仍是 `Literal["employee","team"]`，模型层 additive 但 API 创建仍不能选组织单元。
- 故 92：执行面两大 P0 已闭合，但“真实连接器/真实 registry/真实 IdP”仍缺。

### D6 数据主权与本地化：86%（iter2 85，+1）

**给分依据**

- WORM 落 PG（见 D4）使“合规审计不可删改/多副本可见”从内存态提升为持久证据；`sovereignty.py` 的 L1–L4/跨域矩阵、五层 egress 生成器、气隙 A/B/C values、本地 OTel/Loki/Tempo 模板、域内供应链 Kyverno 校验保持。
- `test_airgap_startup_e2e.py`、`test_sovereignty_negative.py`、`test_airgap.py` 仍绿。

**扣分缺口（与 iter2 基本相同，均未闭合）**

- **出口网关无转发**：仍只有 `/check` 决策，无 CONNECT/SNI 转发或 mTLS relay；runner/agent 未注入 `HTTP(S)_PROXY`，“网关外 egress 连接数为 0”的运行时不变量不成立。
- **模型端点启动自检默认关**：`services/modelgateway/config.py:66` `sovereignty_startup_check=False`，Helm/configmap 无 `TIDAL_MGW_SOVEREIGNTY_STARTUP_CHECK`。
- **DNS RPZ 未挂载**：`dns-rpz.yaml` 只生成 ConfigMap，无 Deployment/DaemonSet 消费，CoreDNS 未替换。
- **气隙导入/零外连抓包/ZLM 观测均未实操**；本地遥测仍只有模板。
- 故 86：WORM 有 +1，但“唯一出域路径”这一 D6 核心运行时不变量仍未成立，不给 90+。

### D7 可观测与可运维：89%（iter2 80，+9，**上限解除**）

**给分依据（真实演练产物）**

- **真实 PG streaming failover（async）**：`/tmp/tidal-dr-evidence/pg-failover.json`：RTO 2.997166s，RPO 0 txns/0s，284 acked → 284 recovered，`passed=true`。
- **真实 sync/remote_apply failover**：`pg-failover-sync.json`：RTO 2.920701s，RPO 0，322 acked → 323 recovered。
- **真实 PITR（WAL→MinIO）**：`pg-pitr.json`：恢复 RTO 2.133s、端到端 7.625s、RPO 0 rows / 0.141s，101/101 目标前、0 目标后，WAL 5 对象，`passed=true`。
- 脚本 `scripts/dr/pg_failover_drill.sh`、`pg_pitr_drill.sh`、`gvisor_kind_drill.sh`、`lib/common.sh` 均通过 `bash -n`，被 CI lint/shellcheck 覆盖；runbook §10 与真实命令一致。
- CNPG 3 副本模板、Sentinel、备份 CronJob、12 条告警、三张大盘仍在。

**扣分缺口**

- **默认 values 仍未开 HA/备份**：`values.yaml:390 ha.enabled=false`、`:418` Redis HA false、`:453 backup.enabled=false`；默认 `helm install` 仍是单点 PG/Redis 无备份，HA/DR 属 opt-in。
- **CNPG operator 级自动 failover/Pooler 重连未验**：本轮是原生 PostgreSQL 语义下界。
- **告警未到人、LGTM 未运行**：Alertmanager 配置有，但无真实值班系统投递/升级链；OTel/Loki/Tempo 只有模板。
- 故 89：cap 理由（无真实 failover/PITR）已被消除，故解除 80% 上限；但运维默认态与投递链未闭环，不给 92+。

### D8 工程质量：94%（iter2 91，+3）

**给分依据**

- 全量 **2542 collected / 2515 passed / 27 skipped / 0 failed**；skip 均为基础设施门控（PG/Redis/K8s/promtool/slow）。
- 覆盖率 **24961 statements / 1864 missed / 93%**；新增关键模块：`pg_worm.py` 100%、`pg_approval.py` 100%、`policy/client.py` 100%、`namespace_pool.py` 97%、`data_read_gateway.py` 97%、`quota_gate.py` 90%、`pipeline.py` 88%。
- `ruff check .` **All checks passed!**（iter2 的 `scripts/sdk_example.py` 3 错已清）。
- CI 9 job（lint/test/helm/build×3/loadgen-smoke/security/publish），test job 用真实 PG/Redis 服务容器 + `alembic heads/upgrade heads`；10 服务 + agent-runtime + console 镜像构建与 import smoke 通过（引自 infra2）。
- 控制台 25 文件/136 用例 + tsc/vite build 成功；deploy 162 passed/4 skipped。
- 不可变小文件：域模型 frozen、`with_*` 返回新对象，新增文件多 100–500 行。

**扣分缺口**

- **CI 未在 GitHub Actions 真实运行**；lint job 仍 `--exclude platform/tests/unit/runner_assembly/test_production_wiring.py`（同一文件本地已绿，exclude 属陈旧/TODO）。
- **`services/runner/gateway.py` 默认覆盖仍 53%**（187 行、87 未覆盖），真实 K8s 用例默认 gated，生产最关键网关仍是覆盖洼地。
- **MATURITY.md 迭代记录未回写 iter3**（仍标“迭代3 进行中”），评审闭环记录一致性不足。
- 故 94：测试/覆盖/lint/CI/镜像均强，但 CI 未真跑与覆盖洼地阻止 95+。

### D9 文档与 Spec：88%（iter2 88，0）

**给分依据**

- `specs/10-enterprise-enhancements.md`（1185 行）、`specs/11-user-selfservice-mcp-api.md`、runbook §10 内容仍充实，E1–E6 与 45 张 TDD 卡结构完整；07/08 调研与用例仍在。

**扣分缺口（iter2 明确列出，本轮逐一复核，**全部未修**）**

1. `plans/specs/00-architecture-brief.md:15` 仍写“默认 20:00–08:00”，同文件 `:82` 写 18:00。
2. `01a-domain-contract.md:102/110` 仍写 `(20:00,08:00)`；`:129` 仍写 θ_start=0.35/θ_stop=0.20，而同文件 `:175` 写 0.25/0.15。
3. `01a:202` 仍写“密度上限 48/节点”，同文件 `:176` 与 `00-architecture-brief.md:146` 写 96。
4. `deploy/README.md:69` 仍称“当前 platform 尚无 alembic.ini”；实际 `alembic heads` = `0008_worm_approvals`（单一 head）。
5. **新增矛盾**：`specs/10-enterprise-enhancements.md:307` 仍写“`TIDAL_POLICY_MODE` 默认 shadow”，与实现/Helm 的 enforce 默认冲突。
6. MATURITY.md §三未记录 iter3（2542/90.9）。
7. Spec10/11 仍无“已设计/已实现/未接线”状态表。

> 故 D9 保持 88：文档体量与结构仍好，但“记录与实现一致”这一成熟度要求未推进，反而新增一处 eager/enforce 表述冲突。

### D10 结果分发与结算：89%（iter2 89，0）

**给分依据**

- 多仓 changeset 状态机、preview 零写入/partial/retry/reconcile、500 repo e2e、`authz_gate` 分发前 PEP、通知三通道 + deadletter、`SettlementRecord` 状态机保持全绿。

**扣分缺口（未变）**

- **`tokens_out` 仍恒 0**：`usage_service.py:98`，成本无法区分输入/输出。
- **结算定价静态**：`cost_cpu_hour`/`cost_per_1k_tokens` 常量，无 BU 分摊/预算闸/争议复核。
- **控制台无 plan/changeset 视图**（同 D2）。
- **无真实 GitLab/GitHub adapter 契约测试**（pusher 为抽象 + fake）。

---

## 3. 反 inflate 上限 lifting 判定

| 维度 | iter2 上限理由 | 本轮真实证据 | 本轮裁定 |
|---|---|---|---|
| **D7** | 无真实 failover/PITR | async RTO 2.997s、sync RTO 2.921s、RPO 0；PITR RTO 2.133s、RPO 0 rows | **解除**（cap 理由已消除）；89 |
| **D4** | gVisor 仅 fail-closed；WORM/审批内存 | runsc 真实运行 + preflight 正向；PgWormStore(trigger)/PgApprovalRepo；enforce 默认 + PEP-3/4 入路径 | **解除**（核心缺口已补）；92 |
| **D3** | 无真实集群验证 | 真实 500 Job/0 丢失/0 重复；抢占恢复 1.0；真实 PG/Redis | **部分解除**（cap 理由消除，但 10k/多节点/Kueue 未验）→ **86**，**不采纳 88–90** |
| **D6** | 出口网关无转发、WORM 未对象锁 | WORM 落 PG；网关仍决策 API | 仍受“运行时未闭环”限制；86 |
| **D8** | 无 CI/镜像/ruff 未绿 | CI 9 job、10 镜像、ruff 全绿、覆盖 93% | 接近解除；CI 未真跑、gateway 53%；94 |

**不计满分/不应宣称的能力清单（本轮复核）**：
1. “真实 10k 同时运行”——未做；500 总数、并发约 100。
2. “网关外 egress 连接为 0”——出口网关无转发，不成立。
3. “WORM 是 S3 合规对象锁”——是 PG 表级不可变，非对象锁。
4. “KMS/HSM 密钥分离”——仍是 HMAC + 标签。
5. “气隙 A/B/C 已实操”——仅 values/模板/负向测试。
6. “41 个 MCP 连接器可用”——仅目录元数据。
7. “DR RTO/RPO 达生产”——本地单宿主下界，非跨 AZ/CNPG。
8. “CI 全流程可审计”——未在 GitHub 真实运行。

---

## 4. iter2 Top6 缺口逐条闭合核对

| # | iter2 Top6 缺口 | 本轮状态 | 证据 |
|---:|---|---|---|
| 1 | ABAC 默认 shadow + PEP-3/4 未接线 | **完全闭合** | `config.py:109` enforce；`configmap-platform.yaml:19` enforce（渲染实测）；`pipeline.py:198` 先策略后凭据；`usage.py` PEP-4；`test_pipeline_policy_gate.py`、`test_data_export_pep4.py`、`test_enterprise_persistence_wiring.py` |
| 2 | QuotaTree + NamespacePool 未进生产 | **完全闭合** | `quota_gate.py` + `app.py:187` + `task_submit.py:160` + `scheduler/main.py:206`；`production.py:330` PooledNamespacePool；`test_org_quota_submit.py`、`test_production_namespace_pool.py` |
| 3 | WORM 与审批仓内存化 | **基本闭合（KMS 例外）** | `pg_worm.py` + migration 0008 trigger；`pg_approval.py`；`enterprise.py:120-160`；真实 PG `test_pg_worm_approvals.py`；HMAC 签名器仍未 KMS |
| 4 | 真实 10k + gVisor 运行时 | **部分闭合**：gVisor 闭合，10k 未做 | gVisor 真实 runsc；真实 500 Job/抢占；无 10k/多节点/Kueue |
| 5 | DR/HA 真实演练 + 默认 HA | **部分闭合**：演练闭合，默认 HA/投递未开 | failover/PITR 产物；`values.yaml:390/418/453` 仍 false；CNPG/告警/LGTM 未验 |
| 6 | runner Helm command + 镜像 + CI + ruff | **闭合（CI 实跑例外）** | `deployment-runner.yaml` command；`deploy/docker/Dockerfile`；CI 9 job；`ruff` 全绿；CI 未在 GH 跑、1 处 exclude TODO |

**小结**：6 项中 **3 项完全闭合、2 项实质推进但核心子项未达、1 项基本闭合**。这正是 86.8 → 90.9 的来源，也是未到 95 的原因。

---

## 5. 与 iter2 / 基线对比

| 维度 | 基线 | iter2 | iter3 | 关键变化 |
|---|---:|---:|---:|---|
| D1 | 86 | 91 | 94 | 四处接线闭合、CI/镜像 |
| D2 | 82 | 92 | 93 | PEP-3 主路径、runner command |
| D3 | 73 | 80 | 86 | 真实 500 Job/抢占、真实 PG/Redis |
| D4 | 78 | 84 | 92 | gVisor、WORM/审批 PG、enforce、PEP-3/4 |
| D5 | 65 | 88 | 92 | 配额树/namespace 池入生产 |
| D6 | 50 | 85 | 86 | WORM 落 PG（其余未动） |
| D7 | 67 | 80 | 89 | 真实 failover/PITR |
| D8 | 86 | 91 | 94 | ruff 全绿、CI、镜像、93% 覆盖 |
| D9 | 84 | 88 | 88 | 未改（矛盾仍在） |
| D10 | 78 | 89 | 89 | 未改 |
| **整体** | **75.2** | **86.8** | **90.9** | **+4.1** |

本轮增量集中在 D4(+8)/D7(+9)/D3(+6)，与迭代策略（强制生效 + 真实集群演练）完全吻合；D9/D10 停滞是 95 的主要拖累之一。

---

## 6. 剩余缺口排序（按权重影响 × 可行性 × 阻断性）

| # | 缺口 | 影响维度 | 具体证据/位置 | 建议修复 | 优先级 |
|---:|---|---|---|---|---|
| 1 | **真实 10k / 多节点 / Kueue 准入** | D3 10 | 单节点 8CPU、峰值并发 ~100；`test_loadgen_sim` 仅 fake 20k | 多节点 kind/GKE + Kueue，跑 10k 排队 + 1k 运行，产出 p95/p99/恢复率 | **P0** |
| 2 | **出口网关真实转发 + 启动自检默认开 + RPZ 挂载** | D6 8 | `egressgateway/routes.py` 仅 `/check`；`modelgateway/config.py:66` False；`dns-rpz.yaml` 仅 ConfigMap | 实现 CONNECT/SNI relay 或 mTLS 代理，注入 `HTTP(S)_PROXY`；chart 设 startup check=true；CoreDNS 挂载 RPZ | **P0/P1** |
| 3 | **默认 HA/备份 + CNPG operator 演练 + 告警投递/LGTM** | D7 10 | `values.yaml:390/418/453` 仍 false；无值班投递、无 LGTM 运行 | 生产 overlay 开 CNPG 3 副本/Sentinel/备份；CNPG 自动 failover + Pooler 重连；Alertmanager 真实投递；kind 起 OTel/Loki/Tempo | **P0/P1** |
| 4 | **KMS/HSM 签名 + S3 Object Lock WORM + gVisor 逃逸/NetworkPolicy 演练** | D4 16 | `enterprise.py:67` HMAC；`minio-worm.yaml` 未被消费；无逃逸/网络策略实测 | 接 Vault/KMS 签名器；S3 Object-Lock WormStore 适配；runsc 逃逸 + NP 出口横向演练 | **P1** |
| 5 | **成本口径 tokens_out + BU chargeback + 控制台计划页** | D10 4 / D2 14 | `usage_service.py:98`；`console/src` 无 plans 页面 | metering 拆 input/output 全链路；分摊算法；计划列表/详情/重试 UI + MSW | **P1** |
| 6 | **真实 MCP adapter / Harbor 自动化 / 真实 IdP SCIM** | D5 12 | `mcp_catalog.py` 仅元数据；Harbor 仅 values；SCIM 仅内部 saga | 9 个 P0 连接器契约测试；Harbor project/扫描/digest 门禁；SCIM 2.0 兼容与重放 | **P2** |
| 7 | **文档一致性 + Spec10 enforce 表述 + MATURITY iter3 + Tenant API org_unit** | D9 4 / D5 12 | `00-architecture-brief.md:15`、`01a:102/110/129/202`、`deploy/README.md:69`、`specs/10:307`、`schemas/tenants.py:35` | 统一 18:00/0.25-0.15/96；补 alembic 事实；shadow→enforce；补实现状态表；开放 org_unit | **P1** |
| 8 | **CI 真实运行 + 移除 ruff exclude + gateway 覆盖** | D8 10 | `.github/workflows/ci.yml:40` exclude；`runner/gateway.py` 53% | 在 GH Actions 实跑；清 exclude；将 K8s 用例纳入可选 job 提覆盖 | **P1** |

> 若完成 #1–#4，预计整体到 **94–95**；若只完成 #5–#8（低成本），预计 92–93。冲 95 的关键是 #1（10k）与 #2/#3（运行时网络/HA 默认态），而非再做域模型。

---

## 7. 结论

迭代 3 是一次**高质量的“兑现式”迭代**，不是补文档：iter2 的四大接线债（PEP-3/4、QuotaTree、NamespacePool、WORM/审批持久化）被真实接上，并由新增的 HTTP/集成测试锚定；ABAC 默认 enforce 进入 Helm；真实 PG failover/PITR 与 runsc 提供了 D7/D4 上限解除所需的关键证据；ruff 清零、CI 与 10 镜像补齐。整体从 86.8 提升到 **90.9**，+4.1。

但**未达到 95**，原因是四类仍未闭合的“最后一段”：

1. **真实规模**：10k/多节点/Kueue 未做，D3 停在 86；这是 rubric 的硬指标，不能用 fake 20k 或 500 Job 替代。
2. **运行时网络不变量**：出口网关仍无转发、启动自检默认关、RPZ 未挂载，D6 仅 86；“唯一出域路径”尚不可宣称。
3. **运维默认态与投递链**：HA/备份默认关、CNPG operator/告警投递/LGTM 未验，D7 89。
4. **合规细节与数据一致性**：KMS 分离、S3 Object Lock、逃逸演练；tokens_out、控制台计划页；文档矛盾与 Spec10 shadow 表述、MATURITY 未回写。D9/D10 原地踏步。

按 `MATURITY.md` 标准，**当前不具备宣称“95 已达成/生产可宣称”的条件**。剩余缺口排序见 §6；优先做 #1–#4 可到 94–95，#7/#8 是低成本提分项。

---

## 附录 A：本轮实测输出摘要

```
platform: 2542 collected, 2515 passed, 27 skipped, 0 failed (exit 0)
coverage: TOTAL 24961 statements, 1864 missed, 93%
integration (PG+Redis): 26 passed, 1 skipped
k8s real (NO_PROXY + TIDAL_TEST_K8S=1): 1 passed
ruff: All checks passed!
deploy tests: 162 passed, 4 skipped
helm lint: 0 failed; helm template: exit 0, 67 docs; kustomize prod: exit 0
console: 25 files / 136 tests passed; tsc + vite build pass
alembic heads: 0008_worm_approvals (single head)
DR: failover async RTO 2.997s RPO0; sync RTO 2.921s RPO0; PITR RTO 2.133s RPO0 rows
scale: 500 Job 500/500/0 lost/0 dup; preemption 35 low/15 high, recovery 1.0
gVisor: runsc release-20250820.0, io.containerd.runsc.v1, /proc/version 4.4.0
CI: 9 jobs parsed (lint/test/helm/build×3/loadgen-smoke/security/publish)
```

## 附录 B：关键证据索引

| 主题 | 文件/测试 |
|---|---|
| ABAC enforce + PEP-3 | `tidal/config.py:109`、`deploy/helm/.../configmap-platform.yaml:19`、`services/mcpgateway/pipeline.py:198`、`tests/unit/mcpgateway/test_pipeline_policy_gate.py` |
| PEP-4 | `services/apiserver/routers/usage.py:44`、`tests/unit/apiserver/test_data_export_pep4.py` |
| 层级配额 | `services/policy/quota_gate.py`、`services/apiserver/services/task_submit.py:160`、`services/scheduler/main.py:206`、`tests/unit/apiserver/test_org_quota_submit.py` |
| Namespace 池生产 | `services/wiring/production.py:330`、`services/runner/namespace_pool.py`、`tests/unit/runner/test_production_namespace_pool.py` |
| WORM/审批 PG | `tidal/adapters/pg_worm.py`、`pg_approval.py`、`alembic/versions/0008_worm_approvals.py`、`tests/integration/test_pg_worm_approvals.py` |
| gVisor | `scripts/dr/gvisor_kind_drill.sh`、`/tmp/tidal-dr-evidence/gvisor-kind.md` |
| DR | `scripts/dr/pg_failover_drill.sh`、`pg_pitr_drill.sh`、`/tmp/tidal-dr-evidence/*.json` |
| 规模 | `scripts/loadgen/k8s_real.py`、`/tmp/tidal-load-reports/loadgen-k8s-real-*.json` |
| CI/镜像 | `.github/workflows/ci.yml`、`deploy/docker/Dockerfile`、`agent-runtime/Dockerfile` |
| 未闭合 D6 | `services/egressgateway/routes.py`、`services/modelgateway/config.py:66`、`deploy/helm/.../dns-rpz.yaml` |
| 未闭合 D9 | `00-architecture-brief.md:15`、`01a-domain-contract.md:102/110/129/202`、`deploy/README.md:69`、`specs/10:307` |
| 未闭合 D10 | `services/apiserver/services/usage_service.py:98`、`console/src`（无 plans 页面） |