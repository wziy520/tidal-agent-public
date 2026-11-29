# TidalAgent 迭代 4 独立复评（Iteration 4 Review）

> 评审角色：独立成熟度评审专家（fresh eyes，未参与实现，与 iter1/iter2/iter3 评审相互独立）
> 评审日期：2026-11-22 ｜ 代码基线：`42d985f feat: iter4 security hardening + metering fix + HA defaults + multi-node Kueue + docs (2629 tests)`
> 评分基准：`plans/MATURITY.md`（10 维权重合计 100，停止条件整体 ≥95，反 inflate 规则）
> 对比基准：iter3 `plans/reviews/iteration3-review.md`（90.9）、iter2 86.8、基线 75.2
> **本轮结论：整体 93.6 / 100，未达到 95 停止条件。** 迭代 4 是一次高密度、以真实容器/集群取证的“精准闭合”迭代：真实 Vault transit KMS、MinIO COMPLIANCE Object Lock、gVisor 9/9 逃逸阻断、出口网关真实转发、tokens_out 全链路、默认 HA/备份、真实 LGTM+Alertmanager 投递、3 节点 Kueue 与 1000+600 真实 Job 全部落地。但真实 10k 仍未实跑、企业连接器仍为目录元数据、RPZ 与 KMS/Object Lock 未进入默认 Helm 拓扑、CI lint 在与 CI 固定版本一致的 ruff 下为红，四条硬缺口把整体压在 95 之下。

---

## 0. 评审方法、取证边界与反 inflate 声明

本报告不接受“文档自述/提交信息自述”作为能力证据。给分必须落到三类之一：**可执行测试名、可定位代码路径、可复现命令输出**。凡只有模板/渲染而无运行时证据的能力，按 `MATURITY.md` 反 inflate 规则处理；凡“代码/测试存在但默认部署拓扑未接线”的能力，只按已实现能力给分，不按“生产已生效”给分。

### 0.1 代码基线固定（重要）

评审开始时工作树是干净的（`git status` 为空）。评审进行中（约 19:05）工作树出现了**另一条未提交的并行工作流**：`platform/services/scheduler/policy.py`、`policy_store.py`、`adapters/pg_policy.py`、`tidal/scheduling_policy.py`、`services/distributor/fairness.py`、`console/src/components/scheduling/**`、`console/src/api/scheduling.ts`、`console/tests/{isolationAudit,schedulingLive,schedulingPolicy,volumeControl}.test.tsx` 等；其中 `platform/services/distributor/routes.py` 当时存在 `IndentationError: unexpected unindent`（line 115）。这不是迭代 4 的交付，也不应在本次评分中计入。

为保证可复现性，本轮所有关键取证均固定到 **commit `42d985f`**：用 `git archive 42d985f` 导出到 `/tmp/iter4-review`，在干净副本上重跑测试、覆盖率、ruff、Helm、Kustomize、promtool 与控制台构建。工作树中后续出现的 iter5 类改动**不计分、不评价**。另需说明：并行工作流已把本地 `tidal-pg` 迁移到 `0010_scheduling_policy`，导致干净副本的 integration 首次运行出现 “Can't locate revision 0010”；本轮改为**新建 `tidal_iter4_review` 数据库**复跑，得到干净结果（见 §0.2）。这是环境污染，不是迭代 4 缺陷。

### 0.2 本轮亲自复跑的命令与结果（非引用实现方自述）

```bash
# 1) 干净提交全量平台测试
cd /tmp/iter4-review/platform && python -m pytest tests -p no:warnings -q
# 2661 collected, 2628 passed, 33 skipped, 0 failed（exit 0）

# 2) 覆盖率（干净提交）
coverage run --source=tidal,services -m pytest tests -p no:warnings -q
coverage report
# TOTAL 26145 statements, 2013 missed, 92%

# 3) 真实 PG/Redis 集成（新建 tidal_iter4_review 库）
TIDAL_TEST_PG_DSN=postgresql+asyncpg://postgres:tidal@localhost:55432/tidal_iter4_review \
TIDAL_TEST_REDIS_URL=redis://localhost:56379/0 \
python -m pytest tests -m integration -q
# 28 tests, 27 passed, 1 skipped, 0 failed

# 4) 真实 Vault transit + MinIO Object Lock + egress 转发 e2e
TIDAL_TEST_VAULT_ADDR=http://127.0.0.1:18200 TIDAL_TEST_VAULT_TOKEN=root \
TIDAL_TEST_MINIO_URL=http://127.0.0.1:19000 ... \
python -m pytest tests/e2e/test_sovereignty_{kms_vault,object_lock,egress_forwarding}.py -q
# 5 passed（真实 hashicorp/vault:1.18 + tidal/minio:RELEASE.2025-09-07）

# 5) 部署/控制台
PYTHONPATH=platform python -m pytest deploy/tests -q       # 182 tests, 174 passed, 8 skipped
helm lint deploy/helm/tidal-agent                          # 0 failed
helm template tidal deploy/helm/tidal-agent                # exit 0, 80 docs
helm template tidal deploy/helm/tidal-agent -f values-airgap-b.yaml  # exit 0, 92 docs
kubectl kustomize deploy/kustomize/{base,overlays/dev,overlays/staging,overlays/prod}  # 4/4 + base pass
docker compose -f deploy/compose/docker-compose.yml config # pass
promtool check rules deploy/prometheus/rules/*.yaml        # 2+6+3 rules, SUCCESS
cd console && npm run build                                # tsc + vite build pass, 43.49s

# 6) 真实 LGTM + Alertmanager 投递（本机容器）
deploy/compose/verify-lgtm.sh --cleanup
# PASS: metric/log/trace visible, grafana 3 datasources + 7 dashboards healthy,
#       vmalert -> Alertmanager -> webhook 告警投递成功
TIDAL_TEST_ALERTING=1 ... pytest deploy/tests/test_alert_delivery.py -q
# 3 passed in 67.96s

# 7) 静态检查（关键反例）
platform/.venv/bin/ruff check .                            # 0.17.6: All checks passed
/tmp/ruff069/bin/ruff check . --exclude <CI 的 exclude>    # 0.6.9（CI 固定版本）: Found 30 errors
```

**取证限制（必须计入结论）**：

1. 10k 是**基于 1000 个真实 Job 的线性外推 + 控制面写放大实测**，不是 1250 节点实跑；单机 8 CPU 无法承载 10k Pod。
2. 真实 failover/PITR 是**原生 PostgreSQL streaming replication + MinIO WAL**，不是 CNPG operator 自动 failover；单宿主 Docker 网络是 RTO 下界。
3. kind 节点无 KVM，runsc 使用 ptrace 平台；逃逸演练覆盖 9 类主机面向量，不含内核 CVE PoC 编译。
4. GitHub Actions 环境不可用，CI 未在 GitHub 真实运行；“CI 绿”只能按本地等价命令判定。
5. 控制台干净提交 `npm run build` 通过（1m59s）。`npx vitest run` 在干净提交上为 **26 files / 139 tests：130 passed / 9 failed**；9 例全部是超时（8 例 60–120s；1 例 `settlements.test.tsx` 20s `findByRole` 未找到）。随后单独复跑 `settlements.test.tsx` → **8 passed（单文件耗时 319s，单例 31–79s）**，证明失败是宿主极端 CPU 争用下的时序超时，不是已确认功能缺陷。本机同时运行 Visual Studio/WorkBuddy/多容器；但“控制台测试对负载敏感且 CI 只 build 不跑 vitest”仍是真实的可复现性缺口。

---

## 1. 十维评分表

| 维度 | 权重 | 得分 | 加权 | iter3 | Δ | 一句话结论 |
|---|---:|---:|---:|---:|---:|---|
| D1 架构与设计 | 12 | 95% | 11.40 | 94 | +1 | 出口网关从“决策 API”变真实转发、KMS/Object Lock 适配器分层清晰；policy 仍非独立 Deployment，安全能力默认拓扑未全开 |
| D2 核心功能 | 14 | 95% | 13.30 | 93 | +2 | tokens_out 全链路修复、用量/计划页与预算告警闭合；主链路与 2661 测试全绿 |
| D3 规模与性能 | 10 | 90% | 9.00 | 86 | +4 | 3 节点 kind + Kueue v0.11.1、1000+600 真实 Job 零丢失；真实 10k 仍是外推，按 rubric 不给满 |
| D4 安全与隔离 | 16 | 95% | 15.20 | 92 | +3 | 真实 Vault KMS、MinIO COMPLIANCE Object Lock、gVisor 逃逸 9/9、ABAC enforce+egress；KMS/Object Lock 未进默认 Helm 拓扑 |
| D5 企业集成 | 12 | 92% | 11.04 | 92 | 0 | 配额树/命名空间池保持；41 个 MCP 连接器仍目录元数据、Harbor 仅配置、SCIM 仅内部、Tenant API 未开放 org_unit |
| D6 数据主权 | 8 | 93% | 7.44 | 86 | +7 | 出口网关真实转发+自检默认 ON；RPZ Deployment 未被任何 values 打开、默认 chart 不开 egress、mgw 自检仍关 |
| D7 可观测与运维 | 10 | 95% | 9.50 | 89 | +6 | 默认 CNPG 3 副本/Redis Sentinel/备份、真实 LGTM+Alertmanager 投递、真实 failover/PITR；CNPG operator 级 failover 未验 |
| D8 工程质量 | 10 | 93% | 9.30 | 94 | −1 | 2661 测试/92% 覆盖/新增 e2e 强；CI 固定 ruff 0.6.9 下 30 错、本地根目录 8 错、CI 未真跑、gateway 53% |
| D9 文档与 Spec | 4 | 93% | 3.72 | 88 | +5 | 20+ 处契约矛盾已修、状态表/ADR-012-015 补齐；README 仍停在迭代 3 末（2515/500/0008/90.9） |
| D10 分发与结算 | 4 | 93% | 3.72 | 89 | +4 | tokens_out 拆分、完成价、用量计划页闭合；计价仍静态、无 BU chargeback、无真实 Git provider 契约测试 |
| **合计** | **100** |  | **93.62** | **90.9** | **+2.7** | **未达 95；距停止条件 1.4 分（四舍五入 93.6）** |

> 加权逐项核对：11.40+13.30+9.00+15.20+11.04+7.44+9.50+9.30+3.72+3.72 = **93.62**。

---

## 2. 分维详评（给分证据 / 扣分缺口）

### D1 架构与设计成熟度：95%（iter3 94，+1）

**给分依据**

1. **iter3 的“出口网关是决策 API 而非转发”已闭合**：`platform/services/egressgateway/proxy.py`（498 行新增）实现 CONNECT 透明隧道与明文 HTTP 转发——按已解析 IP 建连避免 DNS TOCTOU、双向 relay、hop-by-hop/身份头剥离、请求走私防护（重复 Content-Length、TE、obs-fold、超长头）、DLP/大小/方法/端口/FQDN/SNI/路径校验、哈希链+fsync 审计。`tests/e2e/test_sovereignty_egress_forwarding.py` 在真实 asyncio 监听上验证“允许 FQDN 转发成功、外部 FQDN 拒绝、启动自检通过”。
2. **安全适配器分层清晰**：`tidal/adapters/kms.py` 576 行，`SigningKMS` 协议 + `LocalEnvelopeKMS`（AES-GCM 包 DEK、HMAC 签名、版本化轮换、状态 0600/原子写）+ `VaultTransitKMS`（Ed25519、fail-closed、key/mount 白名单）；`tidal/adapters/s3.py` 新增 `S3ObjectLockStore` 与 `LayeredWormStore`，把 PG 主层与对象锁镜像解耦。`services/wiring/enterprise.py:67-94` 组合根统一注入，契约边界清楚。
3. **规模/观测物料进入架构**：`deploy/kueue/{install.sh,queues.yaml}`、`scripts/kind/kind-3node.yaml`、`scripts/kind/run-scale-suite.sh`、`deploy/compose/observability/*` 与 `verify-lgtm.sh`，把“调度准入/可观测”从单测语义推进到可复现拓扑。
4. 组合根仍严格：缺 PG/Redis/K8s/S3 失败、镜像 tag 拒绝 `latest`（`values.schema.json`）未退化。

**扣分缺口**

- **policy 仍不是独立部署单元**：Helm `templates/` 无 `deployment-policy.yaml`，生产走 apiserver/runner 进程内 `OpaStylePDP`；CI 虽构建 policy 镜像，但未编排独立 OPA/HTTP 扩展。
- **安全能力未进入默认拓扑**：默认 `helm template` 不渲染 egress gateway（见 D6），KMS/Object Lock 也未在 chart 注入环境变量（见 D4）。架构上“唯一出域路径/密钥分离”成立，但默认部署形态尚未成立。
- 故 95 而非 97。

### D2 核心功能完整度：95%（iter3 93，+2）

**给分依据**

1. **`tokens_out` 全链路修复（iter3 最大功能缺口之一）**：
   - 计量端 `services/modelgateway/metering.py:165` 写入 `tokens_out=usage.completion_tokens`，流式/非流式均经 `UsageMeter.finish()` 的真实 usage 或估算；
   - 域模型 `tidal/models.py:217-234` 增加 `tokens_in/out` 与 `attributed_*`；
   - 迁移 `alembic/versions/0009_usage_token_split.py` 加列/约束/legacy 回填（单一 head `0009_usage_token_split`）；
   - 持久层 `tidal/adapters/pg_aux.py:182-227` 写入与 `daily_totals` 聚合（legacy 全 0 时回退总 token 到 input）；
   - 展示/结算 `services/apiserver/services/usage_service.py:86-106` 分开计价（`cost_per_1k_completion_tokens`，None 回退单价），CSV 增加 `tokens_out`。
2. **控制台用量/计划页闭合**：`console/src/pages/UsagePage.tsx` + `components/usage/{UsageKpis,UsageTrendChart,UsageDailyTable,QuotaPlanCard,BudgetAlert}.tsx`；`QuotaPlanCard` 展示每日 token/CPU·h/并发配额 vs 实际消耗，`BudgetAlert` 在 80%/100% 给出预警/拒绝提示；`console/tests/usagePage.test.tsx` 覆盖输入/输出 token、趋势、计划条、预算告警三态。
3. 主链路与新增功能测试全绿：干净提交 **2661 collected / 2628 passed / 33 skipped / 0 failed**；deploy **182 / 174 / 8**；e2e KMS/Object Lock/egress **5 passed**。
4. PEP-3/PEP-4、QuotaTree、NamespacePool 等 iter3 闭合项仍保持（`pipeline.py:198` 先策略后凭据、`usage.py` 导出 PEP-4、`app.py:187` OrgQuotaGate、`production.py:330` PooledNamespacePool）。

**扣分缺口**

- 分发 changeset 已有 `DistributionPanel/DistributionTimeline` 与 TaskDetail 集成，但仍无独立的“计划/变更集”聚合页；对 D2 属体验完整性小缺口。
- 预算/计划页依赖 `/status` 的 quota 快照，未展示 BU 层聚合视图。
- 故 95。

### D3 规模与性能：90%（iter3 86，+4，**上限解除但 10k 未实跑**）

**给分依据（真实集群，非仿真）**

- **3 节点 kind**：control-plane 8 CPU/110 pods（NoSchedule）+ 2 worker 各 6 CPU/300 pods（`idle-gpu` 池、预留 2 CPU 头寸）；拓扑与 `scripts/kind/kind-3node.yaml` 一致，`kubectl get nodes` 实查 3/3 Ready。
- **Kueue v0.11.1 真实运行**：`kube-system` 外 `kueue-system` controller-manager Running，`ClusterQueue tidal-cq/tidal-borrow-cq` 与 `LocalQueue` 实际存在。
- **真实 1000 Job**（`/tmp/tidal-scale-evidence/reports/loadgen-k8s-real-20261122t084617z.json`）：提交/观察/成功 1000/1000/1000，失败 0、丢失 0、重复 0，Pod 重试 0；提交 p95 2.233s、调度 p95 1.0s、开始 p95 2.0s、完成 p95 96s；节点分布 179/821（偏斜已如实记录）。
- **真实 600 Kueue Job**（`...t090107z.json`）：600/600/0 丢失；准入峰值 80、pending 峰值 511、准入 CPU 峰值 4.0，准入 p50/p95/p99 118/240/250s（含排队与单机 CRI 启动）。
- **Kueue 语义验证全 PASS**：quota_admission（需求 6 CPU/配额 4 CPU，准入 40/pending 20，最终 60/60）、cohort_borrowing（nominal 1/borrowing 3，借调峰值 2，30/30）、preemption（10 低优被驱逐，高优 10/10、低优 40/40 恢复，恢复率 1.0）、HoldAndDrain（20 个 3.75s 驱逐、1.13s 重新准入，20/20）。见 `scale-verification.md` §3 与 `scale-suite.log` 的 6 项 PASS。
- **控制面实测**：raw 阶段 21760 写/887s=24.53 QPS、21.76 写/Job；Kueue 阶段 30004 写/509s=58.95 QPS；POST p99 1096/757ms；etcd WAL fsync p99 156/80ms（共享笔记本盘，超生产 NVMe 目标一个数量级）；etcd leader changes 1。报告据此给出“10k/2h 平均约 30 写 QPS，风险在瞬时 burst，需准入限速 ≤45 Pod/s 或降写放大”的可执行结论。
- **10k 外推**：1250×96=120k Pod 槽位、10k 并发占 8.3%、CPU 请求 16%；按慢节点 0.202 Job/s 线性外推约 253 Job/s、容量时间约 39.5s。论证包含容量、写放大、生产参数三段，且明确“不宣称真实 10k 已跑”。

**扣分缺口与上限裁定**

- **真实 10k 同时运行仍未做**：rubric D3 首要评估点未达成；1000+600 是真实总量，准入峰值 80、pending 511，并非 10k 并发。
- **单机/共享盘边界**：3 节点仍是同一 Docker Desktop，etcd fsync p99 156ms 直接放大了完成/准入延迟；Kueue 在 200 Pod/波过载时出现一次 leader election lost（68s 恢复），说明生产必须独立 APF 与 NVMe。
- 节点分布 179/821 偏斜未被 Kueue 阶段复现（290/310），但说明快速波浪 churn 会放大调度差异，生产需 `PodTopologySpread`。
- **裁定：解除 iter2/iter3 的 80% 上限**（多节点/Kueue 缺口已用真实对象闭合）；但真实 10k 未跑，**D3=90，不给 91–95**。这与用户“上限约 90”的判定一致；若外推论证被接受也不应超过 91。

### D4 安全与隔离：95%（iter3 92，+3，**上限解除**）

**给分依据（本轮最强证据）**

1. **真实 KMS/HSM 路径**：
   - `tidal/adapters/kms.py`：`LocalEnvelopeKMS` 用 32B master key + AES-GCM 包每版本 32B DEK，签名嵌入 `local:vN:<hex>`；轮换后旧签名仍可验；篡改 wrapped DEK/状态文件 → `KmsIntegrityError`（fail-closed）；状态文件 0600、原子写。
   - `VaultTransitKMS`：真实 `hashicorp/vault:1.18` dev 容器，transit Ed25519 建 key、真实签名、篡改拒绝、轮换后新旧签名均可验——本轮 `test_sovereignty_kms_vault.py` **1 passed**。
   - 单测 `tests/unit/kms` 覆盖篡改 payload/签名/key_ref/master key、轮换、重启、`REQUIRE_EXTERNAL` 缺配置拒启、未知 provider 拒绝；本轮 kms+egress 单测 **108 passed**。
2. **真实 S3 Object Lock COMPLIANCE WORM**：
   - `S3ObjectLockStore` 建桶带 `x-amz-bucket-object-lock-enabled: true`，写入 `x-amz-object-lock-mode: COMPLIANCE`、`retain-until-date`、`x-amz-meta-sha256`、`If-None-Match: *`；读取校验 SHA256；删除先 HEAD versionId 再 `DELETE ?versionId`，2xx 视为锁失效并 fail-closed，403 → `WormViolation`。
   - 真实 `tidal/minio:RELEASE.2025-09-07` + 真实 PG：桶 COMPLIANCE 配置校验、相同写入幂等、不同内容覆盖拒绝、删除被 MinIO 拒绝且对象仍可读、仅凭对象锁镜像可恢复锚点、双层任一层删除被拒——本轮 **3 passed**（含 LayeredWormStore + PgWormStore）。
3. **gVisor 逃逸演练 9/9 阻断**：`scripts/dr/escape_drill.sh` 在同一 hardened PodSpec（nonroot 65534、drop ALL、只读根、seccomp RuntimeDefault）下分别跑 gVisor/runc；`/tmp/tidal-dr-evidence/escape-drill.json`：gVisor Pod Succeeded、runtimeType `io.containerd.runsc.v1`、`/proc/version` 4.4.0、dmesg “Starting gVisor...”、**blocked 9 / escaped 0**；runc 基线 escaped 1（`/proc/kcore` 可读）。向量覆盖 /dev/mem、/dev/kmsg、/proc/kcore、core_pattern、uevent_helper、CVE-2022-0492 cgroup release_agent、debugfs mount、yama ptrace_scope、docker/containerd socket。这是“同一 PodSpec 下运行时差异”的直接证据。
4. **ABAC enforce + PEP 入路径保持**：`tidal/config.py:109` 默认 `enforce`、`:113` fail closed；`mcpgateway/pipeline.py:198-199` 先策略后凭据；`apiserver/routers/usage.py` 导出 PEP-4；Helm 渲染 enforce。
5. **出口网关成为安全边界**：真实 CONNECT/HTTP 转发 + 身份（`X-Tidal-Uid/Tenant-Id` 或 `Proxy-Authorization` userinfo）+ 审计哈希链 + 请求走私防护；runner Job 注入带任务身份的 `HTTP(S)_PROXY`（`test_runner_proxy_env.py`）。

**扣分缺口（关键）**

- **KMS 未进入默认 Helm 拓扑**：`deploy/helm/tidal-agent/templates/configmap-platform.yaml:53-54` 只设 `TIDAL_AUDIT_WORM_BUCKET` 与 `TIDAL_MERKLE_SIGNING_KEY_REF`；chart 全量 grep 无 `TIDAL_KMS_PROVIDER`、`TIDAL_KMS_MASTER_KEY_B64`、`TIDAL_KMS_STATE_PATH`、`TIDAL_KMS_REQUIRE_EXTERNAL`、`TIDAL_AUDIT_WORM_S3_ENDPOINT`。`_signer` 会拿到 `TIDAL_DEV_AUTH_SECRET` 作为 `dev_secret`，于是默认走 **dev 派生的本地信封密钥**，而非 Vault；若未设 dev secret 则退化为**进程随机 key**（重启/多副本不可互验）。这与“密钥与审计管理员分离”的生产目标仍有距离。
- **Object Lock 镜像未进入默认部署**：`build_layered_worm_store` 仅当 `TIDAL_AUDIT_WORM_S3_ENDPOINT` 存在时启用镜像（`s3.py:650-652`），chart 未注入该变量；`minio-worm.yaml` 仅在 `worm.enabled` 时创建 COMPLIANCE 桶/初始化 Job，默认 values 无 `worm` 键，仅 airgap profiles 打开。故默认安装的 WORM 仍是 PG 表级不可变 + 可选对象锁，而非默认双层。
- 逃逸演练是 ptrace 平台（kind 无 KVM），不含内核 CVE PoC 编译；未做 NetworkPolicy 横向移动实测（出口方向由 egress 网关覆盖）。
- 故 95：能力真实且证据强，但“默认生产接线”未闭环，不给 97–98。

### D5 企业集成：92%（iter3 92，0）

**给分依据**

- 层级配额 `OrgQuotaGate` 仍在提交/调度路径（`app.py:187`、`scheduler/main.py:206`）；`PooledNamespacePool` 仍是生产默认（`production.py:330`）；`pg_org.py`/SCIM 内部 saga/PAT/MCP 自助保持；iter3 的 `test_org_quota_submit.py`、`test_production_namespace_pool.py` 仍绿。
- Kueue cohort 借调/抢占在真实集群 PASS（D3），对“多租户配额让路”有加分，但不是 BU→部→组→人 的层级 CQ 映射。

**扣分缺口（与 iter3 相同，未推进）**

- **41 个 MCP 连接器仍只有目录元数据**：`services/apiserver/mcp_catalog.py` 仅名称/类别/工具清单，无 GitLab/Jenkins/Jira/飞书/企微/Harbor 真实 adapter 与契约测试；`mcpgateway` 只有通用 proxy/pipeline/registry。
- **Harbor 仍是配置/目录**：`runner/config.py` 的 `harbor_registry`、`mcp_catalog.py` 的 A06 条目，无按 BU 建 project、push 即扫描、digest 固定/cosign 拒绝的运行验证。
- **SCIM 仅内部路由**：`identity_sync/routes.py` 为内部事件入口，未接真实企业 IdP 的 SCIM 2.0 schema/分页/限流/重放。
- **Tenant API 未开放 `org_unit`**：`schemas/tenants.py` 的 `TenantCreate.kind` 仍是 `Literal["employee","team"]`，组织单元只能经模型/内部路径。
- 故 92：执行面配额/隔离仍强，但“真实连接器/真实 registry/真实 IdP”未动。

### D6 数据主权与本地化：93%（iter3 86，+7）

**给分依据**

1. **出口网关真实转发**（D4 已述）：CONNECT/HTTP relay、DLP、审计哈希链、任务身份、请求走私防护；`tests/e2e/test_sovereignty_egress_forwarding.py` 真实转发成功 + 外部 FQDN 拒绝 + startup report PASS。
2. **启动自检默认 ON**：`egressgateway/config.py:45-46` `egress_startup_check=True`、`egress_proxy_enabled=True`；`selfcheck.py` 在 lifespan 校验 airgap A/B/C 白名单、外部 DNS 负向探测、deny/audit 标志、RPZ 地址；失败拒绝启动。
3. **runner 唯一出域路径**：`runner/renders/job.py` 注入 `HTTP(S)_PROXY`（userinfo 带 uid/tenant/task）与 `NO_PROXY`，默认指向 egress gateway；MCP/distributor 的 httpx 显式 `proxy=` + `trust_env=False`。
4. **RPZ/DNS 策略有真实实现**：`templates/coredns-rpz.yaml` 渲染 CoreDNS Deployment（非 root、只读根、仅 NET_BIND_SERVICE）、RPZ ConfigMap（`rpz.db` 显式挂载）+ `blocked.hosts`；`networkpolicy-dns.yaml` 仅允许 kube-dns/RPZ 的 53/UDP+TCP，隐含拒绝外部 53/DoT；租户 Cilium 生成器在 `dns_rpz_namespace` 下改指 RPZ，DoT 853 显式 deny。
5. 气隙 A/B/C values、本地 OTel/Loki/Tempo、Object Lock/KMS、S3 气隙供应链校验保持；`test_airgap_startup_e2e.py`、`test_sovereignty_negative.py` 绿。

**扣分缺口（本轮关键反 inflate 发现）**

- **RPZ Deployment 未被任何随附 values 打开**：`coredns-rpz.yaml:2` 与 `networkpolicy-dns.yaml:2` 的渲染条件是 `and ($rpz.deploy | default false) ($rpz.enabled | default true)`；三个 `values-airgap-{a,b,c}.yaml` 均只写 `dnsRpz.enabled: true`，**没有任何文件写 `deploy: true`**。本轮实测：
  - `helm template` 默认：`tidal-coredns-rpz` / `tidal-agent-dns-only` **0 个**；
  - `helm template -f values-airgap-b.yaml`：同样 **0 个**（egress gateway 有 7 处命中）；
  - 只有 `--set dnsRpz.deploy=true` 才渲染（`test_rpz_templates.py:30` 正是这样测的）。
  因此 iter3 的“RPZ 未挂载”只从“模板缺失”推进到“模板存在但默认/气隙 profile 不启用”，**运行时仍未成立**。
- **默认 chart 不启用出口网关**：`values.yaml` 无 `egressGateway` 键，`egress-gateway.yaml:2` 默认 false；默认 `helm template` 0 个 `tidal-egress-gateway`，只有 airgap-b/c 渲染。默认 profile 在 configmap 是 `airgap_b`，但拓扑并未配套 egress，语义不一致。
- **模型端点启动自检仍默认关**：`services/modelgateway/config.py:66` `sovereignty_startup_check=False`，Helm 无 `TIDAL_MGW_SOVEREIGNTY_STARTUP_CHECK`；iter3 指出的该项未修。
- **Object Lock 镜像默认未接线**（见 D4）；无零外连抓包/气隙导入实操证据；本地遥测在 compose 已验证，但 Helm 只含 Loki/Tempo，无 Alertmanager/Grafana。
- 故 93：转发/自检/审计代码与 e2e 真实，但“唯一出域路径”在默认/气隙部署形态仍未闭环，不能给 96+。

### D7 可观测与运维：95%（iter3 89，+6，**上限解除**）

**给分依据**

1. **默认 HA/备份已 ON**：`values.yaml:390-391` CNPG `ha.enabled=true`、`replicas=3`、`syncReplicas=1`、`synchronousCommit=remote_apply`、Pooler 2 实例；`:418-419` Redis Sentinel HA 3 副本；`:442-447` MinIO erasure 4 节点 + object lock；`:453-454` `backup.enabled=true`（每日 base backup + WAL 归档 + 5 分钟 WAL check + 保留 30/90 天）。默认 `helm template` 实测：`postgresql.cnpg.io/v1 Cluster` `instances: 3`、`minSyncReplicas/maxSyncReplicas: 1`、`archive_mode: on`、barman `s3://tidal-backup/pg`、Redis Sentinel 3、`CronJob tidal-wal-archive-check`。iter3 的“默认安装仍是单点”扣分已消除。
2. **真实 LGTM 栈端到端 PASS（本轮亲自运行）**：`deploy/compose/verify-lgtm.sh --cleanup`：
   - VictoriaMetrics 指标 import + PromQL 查询可见；
   - Loki 日志 push + LogQL 查询可见；
   - Tempo OTLP/HTTP trace 可见（trace id `d654436d...`）；
   - Grafana 3 datasource（prometheus/loki/tempo）healthy、7 张 dashboard 加载；
   - vmalert rule → Alertmanager → webhook 告警 `TidalLgtmSmoke` 真实投递。
3. **Alertmanager 真实投递（独立复跑）**：`TIDAL_TEST_ALERTING=1 ... test_alert_delivery.py` → **3 passed in 67.96s**，覆盖 rule→evaluator→Alertmanager→HTTP sink 全链路、repo 配置 amtool 校验、规则 promtool 校验。
4. **真实 DR 证据仍在且自洽**（`/tmp/tidal-dr-evidence/*.json`）：async failover RTO 2.997s/RPO 0（284/284）、sync failover RTO 2.921s/RPO 0（322→323）、PITR RTO 2.133s/端到端 7.625s/RPO 0 rows（101/101 目标前、0 目标后、5 个 WAL 对象），均 `passed=true`。
5. **promtool 真实校验**：`deploy/prometheus/rules/{tidal-queue,tidal-recording,tidal-slo}.yaml` 共 11 条规则 SUCCESS。

**扣分缺口**

- **CNPG operator 级自动 failover/Pooler 重连未验**：本轮 DR 是原生 PostgreSQL streaming，不是 CloudNativePG 的实例重建、 fencing、Pooler 重连；默认 chart 已是 CNPG 3 副本，但“模板默认”不等于“operator 实跑”。
- **Alertmanager/Grafana 不在 Helm**：真实投递与大盘在 compose 验证，生产 chart 只渲染 Loki/Tempo；值班升级链仍是 compose/webhook 级，不是企业 IM/电话。
- RTO 是单宿主下界，跨 AZ/跨机架会显著增加；无季度演练的自动归档。
- 故 95，不给 97+。

### D8 工程质量：93%（iter3 94，−1）

**给分依据**

- **测试规模与覆盖**：干净提交 **2661 collected / 2628 passed / 33 skipped / 0 failed**；覆盖率 **26145 statements / 2013 missed / 92%**；新增关键模块：`egressgateway/proxy.py` 87%、`selfcheck.py` 92%、`kms.py` 86%、`s3.py` 89%、`modelgateway/metering.py` 95%、`usage_service.py` 97%、`settlements.py` 93%、`runner/gateway.py` 仍 53%。
- **真实集成/e2e**：真实 PG/Redis integration 27 passed/1 skipped；Vault KMS + MinIO Object Lock + egress 5 passed；deploy 174 passed/8 skipped；控制器 build 通过。
- **不可变/小文件**：域模型 frozen、`with_*` 新对象；新增文件多为 100–500 行；评审闭环（ADR/status table）改善。
- **CI 结构**：9 job（lint/test/helm/build×10 矩阵/build-agent-runtime/build-console/loadgen-smoke/security/publish），test job 用真实 PG/Redis 服务容器 + alembic；镜像矩阵与 import smoke 保留。

**扣分缺口（本轮明确回归）**

- **CI lint 在与 CI 固定版本一致的 ruff 下为红**：`.github/workflows/ci.yml:36` 安装 `ruff==0.6.9`，`:40` 执行 `ruff check . --exclude platform/tests/unit/runner_assembly/test_production_wiring.py`。本机用同一 0.6.9 在干净提交上运行 → **30 errors**（29 个 `UP038` + `scripts/sdk_example.py:33 E402`），其中包含本轮新增的 `platform/tidal/adapters/kms.py:117/151`。本地 `platform/.venv` 的 ruff 0.17.6 显示全绿，是因为新版本已不产生 UP038；这说明“本地 ruff 全绿”与 CI 固定版本不一致，CI 并未真正可复现。
- **本地根目录 ruff 也非全绿**：ruff 0.17.6 从仓库根运行 → **8 errors**，集中在 `deploy/compose/observability/webhook_receiver.py`（RUF100）、`deploy/tests/test_alert_delivery.py`（I001/RUF100/PYI034/UP037/FURB162）、`deploy/tests/test_observability_stack.py`（I001）。即 iter4 新增的部署/测试文件未过根级 lint。
- **CI 未在 GitHub Actions 真实运行**；lint job 是 `build` 矩阵的 `needs`，一旦 lint 红，10 个镜像构建全部被跳过——这是“CI 9 job”与实际可发布性之间的关键差异。
- 旧的 `--exclude platform/tests/unit/runner_assembly/test_production_wiring.py` 仍在；`runner/gateway.py` 覆盖 53%；`test_alert_delivery`/LGTM 均为 opt-in，不在 CI 默认执行。
- **控制台测试未入门禁且时序脆弱**：CI `build-console` 只执行镜像 build，不执行 `npm test`/vitest；本轮干净提交 vitest 为 130/139，9 例均为负载敏感超时（`settlements.test.tsx` 单独复跑 8/8 通过，但单文件耗时 319s、单例 31–79s）。这说明功能未坏，但测试未在 CI 受控环境运行且对负载极其敏感。
- 故 93：测试/覆盖/集成显著增强，但质量门禁出现可复现的红灯，不能维持 94。

### D9 文档与 Spec：93%（iter3 88，+5）

**给分依据**

1. **iter3 列出的矛盾已逐条修复**（干净提交实测）：
   - `plans/specs/00-architecture-brief.md:15/:82` 统一为 18:00–次日 08:00；
   - `01a-domain-contract.md:102/110` 统一 `(18:00,08:00)`；`:129/:175` 统一 θ_start=0.25/θ_stop=0.15（tp8 0.35 区分）；
   - `01a:176/:202` 与 `00-architecture-brief.md:146` 统一 density=96；
   - `deploy/README.md:69` 改为“`alembic heads` 为单一 head”（当前 0009）；
   - `specs/10-enterprise-enhancements.md:320` 改为“生产默认 enforce”；`:32-41` 增加“已设计/已实现/未接线”状态表与口径；
   - `specs/11` 增加三方式/PAT/API 文档/平台 MCP 工具状态表；
   - `plans/specs/06`、`07-runbook` 的优先级（training 最高）、密度 96、θ 0.25/0.15、kubelet max-pods 110 已统一；
   - 新增 `plans/adr/ADR-012-015-iter3-4.md`（ABAC enforce/KMS/多节点 Kueue/默认 HA）。
2. 文档体量与结构仍强：9 章研究、276 条 US、Spec 01–11、runbook、ADR 完整。

**扣分缺口**

- **README 顶部交付表仍停留在“迭代 3 末”**：`2515 通过 / 27 跳过`、`500 Job`、`alembic 单一 head 0008_worm_approvals`、`迭代 3 90.9（迭代 4 进行中）`；与当前 2661/1000+600/0009/iter4 状态不一致。提交信息称“stats updated”，但主 README 未更新。
- **MATURITY.md §三尚无 iter4 行**（本轮评审报告即为输入，下一轮应回写 93.6 及证据）。
- **runbook 未补 KMS/Vault、egress 代理、RPZ、Object Lock 的生产启用步骤**；这些只散落在 `security-hardening.md` 与代码注释，运维可执行性不足。
- research 文档仍有 20:00/0.35/0.20 等历史参数，但 `plans/research/README.md` 已加“调研阶段假设”注记，可接受。
- 故 93。

### D10 结果分发与结算：93%（iter3 89，+4）

**给分依据**

- **tokens_out 计费闭环**：计量/持久化/聚合/结算/CSV/控制台全链路（见 D2）；`SettlementPricing` 增加 `per_1k_completion_tokens`（`settlement_service.py:28-36`），None 回退单价；`settlements.py` 按 `tokens_in/out` 聚合，coverage 93%。
- **用量/计划控制台**：UsagePage 展示 tokens_in/out、CPU·h、任务数、趋势、每日明细、配额计划条、80%/100% 预算告警；MSW 测试覆盖。
- 多仓 changeset 状态机、preview 零写入/partial/retry/reconcile、500 repo e2e、authz_gate、通知三通道 + deadletter、SettlementRecord 状态机保持绿；DistributionPanel/DistributionTimeline 已接 TaskDetail。
- 迁移 0009 对 legacy 行回填 input token，保证旧日报/结算稳定。

**扣分缺口**

- **计价仍静态**：`cost_cpu_hour`/`cost_per_1k_tokens`/completion 价默认 0.0，靠配置；无 BU/部门分摊、预算闸、争议复核（Q-014 明确当前仅 showback，chargeback 为 P1）。
- **无真实 GitLab/GitHub adapter 契约测试**：pusher 仍抽象 + fake。
- changeset/计划仍主要在 TaskDetail 内，无独立“分发计划”聚合页。
- 故 93。

---

## 3. 反 inflate 上限 lifting 判定

| 维度 | 原上限理由 | 本轮真实证据 | 裁定 |
|---|---|---|---|
| **D7** | 无真实 failover/PITR；HA/备份默认关；无告警投递/LGTM | async/sync failover RTO 2.997/2.921s、RPO 0；PITR RTO 2.133s/RPO 0 rows；默认 CNPG 3 副本/Redis Sentinel/备份 ON；真实 LGTM+Alertmanager 投递 PASS | **解除**；95（CNPG operator 未验） |
| **D4** | gVisor 仅 fail-closed；WORM/审批内存；KMS HMAC | runsc 真实运行 + 逃逸 9/9；真实 Vault transit KMS；真实 MinIO COMPLIANCE Object Lock；ABAC enforce + PEP-3/4；egress 真实转发 | **解除**；95（生产接线未闭环） |
| **D3** | 无真实集群验证 | 3 节点 kind + Kueue v0.11.1；1000+600 真实 Job、0 丢失/0 重复；配额/借调/抢占/HoldAndDrain PASS；控制面写放大实测 | **解除 80% 上限，但真实 10k 未跑 → 90**（不采纳 91+） |
| **D6** | 出口网关无转发、自检关、RPZ 未挂载 | 真实 CONNECT/HTTP 转发 + 自检默认 ON + 审计；RPZ 模板/NP 存在；但 `dnsRpz.deploy` 未被任何 values 打开、默认 chart 不开 egress、mgw 自检仍关 | **部分解除**；93（运行时默认不变量未成立） |
| **D8** | 无 CI/镜像/ruff 未绿 | 2661 测试、92% 覆盖、10 镜像、CI 9 job；但 CI 固定 ruff 0.6.9 下 30 错、CI 未真跑、gateway 53% | **不解除**；93（门禁红） |

**本轮不应宣称的能力清单（复核后仍成立）**：

1. “真实 10k 同时运行”——未做；1000+600 是真实 Job 总量，准入峰值 80。
2. “默认部署唯一出域路径”——默认 chart 无 egress gateway；airgap-b/c 有，但 RPZ Deployment 仍未渲染。
3. “默认 WORM 是 S3 合规对象锁”——默认 chart 未注入 `TIDAL_AUDIT_WORM_S3_ENDPOINT`，WORM 仍以 PG 为主层。
4. “生产 KMS/HSM 密钥分离”——Vault 路径真实存在且 e2e 通过，但默认 chart 走 dev 派生本地信封密钥，未接 Vault。
5. “CI 全流程可审计”——未在 GitHub 运行；本地等价 lint 为红。
6. “41 个 MCP 连接器可用”——仍仅目录元数据。
7. “CNPG operator 自动 failover”——未演练，仍是原生 PG 语义。
8. “气隙 A/B/C 已实操零外连”——有 values/模板/负向测试，无抓包/导入实操。

---

## 4. iter3 剩余缺口逐条闭合核对

| # | iter3 缺口 | 本轮状态 | 证据 |
|---:|---|---|---|
| 1 | `tokens_out` 恒 0 | **闭合** | `metering.py:165`、迁移 0009、`pg_aux.py:182-227`、`usage_service.py:86-106`、CSV/控制台；测试全绿 |
| 2 | 控制台无计划页 | **闭合** | `UsagePage.tsx` + `QuotaPlanCard/BudgetAlert/UsageDailyTable` + `usagePage.test.tsx`；build 通过 |
| 3 | 默认 HA/备份关 | **闭合** | `values.yaml:390/418/453` 全 true；默认 template 渲染 CNPG 3 副本、Sentinel 3、备份 CronJob |
| 4 | 告警投递未验 | **闭合** | `test_alert_delivery.py` 3 passed；LGTM verify 告警 webhook 投递 PASS |
| 5 | LGTM 未运行 | **闭合** | `verify-lgtm.sh --cleanup` 真实跑通 metric/log/trace/Grafana 7 dashboards/alert |
| 6 | KMS/HSM 未实现 | **代码+e2e 闭合，生产接线未闭合** | Vault transit e2e 1 passed；但 chart 无 `TIDAL_KMS_*`，默认 dev 派生 key |
| 7 | S3 Object Lock 未实现 | **代码+e2e 闭合，默认接线未闭合** | MinIO e2e 3 passed；chart 无 `TIDAL_AUDIT_WORM_S3_ENDPOINT` |
| 8 | gVisor 逃逸/网络策略未演练 | **逃逸闭合，NP 横向未做** | `escape-drill.json` 9/9 blocked；runc 1 escaped |
| 9 | 出口网关无转发、自检关、RPZ 未挂载 | **转发/自检闭合；RPZ 部署未闭合；mgw 自检仍关** | proxy/selfcheck/e2e；`dnsRpz.deploy` 无 values 设置；`modelgateway/config.py:66` False |
| 10 | 真实 10k、多节点、Kueue | **多节点/Kueue 闭合；10k 未闭合** | 3 节点 + Kueue v0.11.1；1000+600；10k 外推 |
| 11 | 文档矛盾 | **大部分闭合；README 仍陈旧** | specs 18:00/0.25/96/enforce/0009/状态表；README 2515/500/0008/90.9 |
| 12 | CI 未真跑/ruff exclude | **未闭合，且 lint 变红** | CI 固定 ruff 0.6.9 30 错；exclude 仍在；CI 未在 GitHub 运行 |

**小结**：12 项中 **5 项完全闭合（tokens_out、计划页、默认 HA/备份、告警投递、LGTM）、6 项部分闭合（KMS/Object Lock 代码与 e2e 已证但默认接线未闭环；逃逸已证但 NP 横向未做；egress 转发已证但 RPZ/mgw 自检未闭环；多节点/Kueue 已证但 10k 未跑；文档大部分修复但 README 陈旧）、1 项未闭合（CI lint 红且未真跑）**。这正是 90.9 → 93.6 的来源，也是未到 95 的原因。

---

## 5. 与 iter2 / iter3 对比

| 维度 | 基线 | iter2 | iter3 | iter4 | 关键变化 |
|---|---:|---:|---:|---:|---|
| D1 | 86 | 91 | 94 | 95 | egress 真实转发、KMS/Object Lock 分层 |
| D2 | 82 | 92 | 93 | 95 | tokens_out 全链路、用量/计划页 |
| D3 | 73 | 80 | 86 | 90 | 3 节点+Kueue、1000+600 真实 Job |
| D4 | 78 | 84 | 92 | 95 | Vault KMS、Object Lock、逃逸 9/9 |
| D5 | 65 | 88 | 92 | 92 | 无变化（连接器/Harbor/SCIM 仍缺） |
| D6 | 50 | 85 | 86 | 93 | egress 转发/自检；RPZ 仍未部署 |
| D7 | 67 | 80 | 89 | 95 | 默认 HA/备份、LGTM、告警投递 |
| D8 | 86 | 91 | 94 | 93 | 测试/覆盖增强，但 CI lint 红 |
| D9 | 84 | 88 | 88 | 93 | 契约矛盾修复、ADR/状态表 |
| D10 | 78 | 89 | 89 | 93 | tokens_out/完成价/计划页 |
| **整体** | **75.2** | **86.8** | **90.9** | **93.6** | **+2.7** |

本轮增量集中在 D6(+7)/D7(+6)/D9(+5)/D3(+4)/D10(+4)/D4(+3)，与迭代策略 A1–A4 高度吻合；D5 停滞与 D8 回退是 95 的主要拖累。

---

## 6. 剩余缺口排序（按权重影响 × 可行性 × 阻断性）

| # | 缺口 | 影响维度 | 具体证据/位置 | 修复建议 | 优先级 |
|---:|---|---|---|---|---|
| 1 | **真实 10k 未实跑** | D3 10 | 1000+600 真实 Job，准入峰值 80；10k 仅线性外推；etcd fsync p99 156ms | 100–200 节点预生产或 kubemark/ClusterLoader2 跑 10k 排队 + 1k 运行，产出 p95/p99/恢复率/etcd fsync | **P0** |
| 2 | **KMS/Object Lock/RPZ 未进默认 Helm 拓扑** | D4 16 / D6 8 | chart 无 `TIDAL_KMS_*`、`TIDAL_AUDIT_WORM_S3_ENDPOINT`；`dnsRpz.deploy` 无 values 设置；默认 chart 无 egress | 在 prod values 注入 Vault/KMS 与状态卷、`REQUIRE_EXTERNAL=true`、Object Lock endpoint；airgap profiles 设 `dnsRpz.deploy=true`；默认/生产开 egress；mgw startup check ON | **P0** |
| 3 | **CI lint 红 + 未真跑 + gateway 覆盖** | D8 10 | ci.yml:36/40 固定 ruff 0.6.9 → 30 错；根目录 ruff 0.17 8 错；exclude 仍在；gateway 53% | 统一 ruff 版本/规则并清零；移除 exclude；在 GitHub 真跑；K8s 用例纳入可选 job | **P1** |
| 4 | **企业连接器/Harbor/SCIM/org_unit** | D5 12 | `mcp_catalog.py` 仅元数据；Harbor 仅 config；`identity_sync` 内部；`schemas/tenants.py` kind 仅 employee/team | 9 个 P0 连接器契约测试；Harbor project/扫描/digest 门禁；SCIM 2.0 兼容/重放；开放 org_unit | **P1** |
| 5 | **README/MATURITY/runbook 文档** | D9 4 | README 2515/500/0008/90.9；MATURITY 无 iter4；runbook 无 KMS/egress/RPZ | 更新 README 交付表；回写 MATURITY iter4；补 KMS/egress/RPZ 运维步骤 | **P1** |
| 6 | **计价静态/BU chargeback/真实 Git adapter** | D10 4 | `cost_*` 默认 0.0；无分摊；pusher 抽象 | 配置化计价 + BU 分摊 + 预算闸；Git provider 契约测试 | **P2** |
| 7 | **CNPG operator/Helm 告警栈** | D7 10 | DR 为原生 PG；Alertmanager/Grafana 只在 compose | CNPG 自动 failover/Pooler 重连演练；Helm 部署 AM/Grafana 或接企业值班 | **P2** |
| 8 | **ptrace/KVM、内核 CVE、NP 横向** | D4 16 | kind 无 KVM；逃逸向量不含 CVE PoC | 生产 containerd+KVM 节点复验；补充 NP 横向/出口演练 | **P2** |

> 若完成 #1+#2+#3，预计整体到 **95–96**；仅完成 #2+#3 约 **94.3**；仅 #4（企业集成）约 **94.2**。冲 95 的关键是 #1（真实 10k）与 #2（安全能力默认接线），而非再做域模型。

---

## 7. 结论与停止条件判定

迭代 4 是一次**高质量的“能力兑现 + 真实取证”迭代**：它没有停留在文档，而是把 iter3 的四类最后一段真正推进——真实 Vault transit KMS 与 MinIO COMPLIANCE Object Lock 有容器级 e2e，gVisor 逃逸演练用同一 PodSpec 给出 9/9 阻断与 runc 基线差异，出口网关从 `/check` 变成真实 CONNECT/HTTP 转发并有 e2e，tokens_out 从恒 0 修到计量→迁移→聚合→结算→CSV→控制台全链路，默认 HA/备份 ON，LGTM 与 Alertmanager 投递在本轮被亲自跑通，3 节点 kind + Kueue v0.11.1 + 1000/600 真实 Job 把规模证据从单节点 500 提升到多节点零丢失。整体从 90.9 提升到 **93.6**，+2.7。

但按 `MATURITY.md` 的反 inflate 标准，**未达到 95，不能宣布停止条件达成**。四条硬缺口是：

1. **真实 10k 仍未实跑**（D3=90）：这是 rubric 的硬指标，1000+600 真实 Job 与线性外推不能替代 10k 排队 + 1k 并发。
2. **安全能力默认拓扑未闭环**（D4=95、D6=93）：KMS/Object Lock 的代码与 e2e 真实，但 Helm chart 未注入；RPZ Deployment 因 `dnsRpz.deploy` 从未被 values 打开而在默认/气隙 profile 中 0 对象；默认 chart 不启用 egress；模型网关自检仍默认关。“唯一出域路径/密钥分离/默认对象锁”尚不能按默认部署宣称。
3. **CI 质量门禁红且未真跑**（D8=93）：CI 固定 ruff 0.6.9 下 30 错（含新 kms.py），本地根目录 ruff 0.17 下 8 错，CI 未在 GitHub 运行；这使“2661 测试/92% 覆盖”的强证据无法转化为可发布门禁。
4. **企业集成原地踏步**（D5=92）：41 个 MCP 连接器仍目录元数据、Harbor 仅配置、SCIM 仅内部、Tenant API 未开放 org_unit；D10 计价仍静态、无真实 Git provider 契约测试；D9 README 仍停在迭代 3 末。

**停止条件判定：整体 93.6 < 95，未达成。** 下一轮（迭代 5）只要完成 #1（真实 10k）与 #2（KMS/Object Lock/RPZ/egress 默认接线）即可到 95 附近；若再清 #3（CI lint/真跑）可稳定 ≥95。#4/#5/#6 是低成本但权重较小的补充。

---

## 附录 A：本轮实测输出摘要

```
commit pinned: 42d985f (git archive /tmp/iter4-review)
platform: 2661 collected, 2628 passed, 33 skipped, 0 failed (exit 0)
coverage: TOTAL 26145 statements, 2013 missed, 92%
  egress proxy 87% | selfcheck 92% | kms 86% | s3 89%
  metering 95% | usage_service 97% | settlements 93% | runner/gateway 53%
integration (fresh DB tidal_iter4_review, real PG+Redis): 28 tests, 27 passed, 1 skipped
e2e (real Vault 1.18 + MinIO 2025-09-07 + real PG): 5 passed
  - Vault transit sign/verify/tamper/rotate
  - Object Lock COMPLIANCE idempotent/overwrite-refused/delete-refused/recoverable
  - LayeredWormStore PG+Object Lock
  - egress CONNECT/HTTP forwarding + external deny + startup self-check
kms+egress unit: 108 passed
deploy tests: 182 tests, 174 passed, 8 skipped
helm lint: 0 failed; default template 80 docs; airgap-b 92 docs
kustomize: base + dev/staging/prod all pass; compose config pass
promtool: tidal-queue 2 + tidal-recording 6 + tidal-slo 3 rules SUCCESS
console: npm run build pass (clean commit, 1m59s)
console vitest (clean commit): 26 files / 139 tests, 130 passed / 9 failed
  (all timeouts; settlements.test.tsx isolated rerun: 8/8 passed, 319s total)
alert delivery (native AM+Prom): 3 passed in 67.96s
LGTM live verify: PASS (metric/log/trace/grafana 7 dashboards/alert webhook)
DR: failover async RTO 2.997s RPO0; sync RTO 2.921s RPO0; PITR RTO 2.133s RPO0 rows
scale: 1000 real Jobs 1000/1000, 0 lost/0 dup; Kueue 600/600, 0 lost
  Kueue quota/borrow/preempt/hold-drain all PASS; 21.76 writes/Job
gVisor: runsc release-20250820.0, io.containerd.runsc.v1, escape 9/9 blocked (runc 1 escaped)
ruff (CI-pinned 0.6.9, root): 30 errors (29 UP038 + 1 E402)
ruff (local 0.17.6, root): 8 errors in deploy/compose + deploy/tests
```

## 附录 B：关键证据索引

| 主题 | 文件/测试 |
|---|---|
| tokens_out 全链路 | `platform/services/modelgateway/metering.py:165`、`alembic/versions/0009_usage_token_split.py`、`tidal/adapters/pg_aux.py:182-227`、`services/apiserver/services/usage_service.py:86-106`、`console/src/pages/UsagePage.tsx`、`console/tests/usagePage.test.tsx` |
| KMS | `platform/tidal/adapters/kms.py`、`platform/tests/unit/kms/*`、`platform/tests/e2e/test_sovereignty_kms_vault.py`、`services/wiring/enterprise.py:67-83` |
| Object Lock WORM | `platform/tidal/adapters/s3.py`、`platform/tests/unit/egress/test_object_lock.py`、`platform/tests/e2e/test_sovereignty_object_lock.py`、`deploy/helm/.../minio-worm.yaml` |
| gVisor 逃逸 | `scripts/dr/escape_drill.sh`、`/tmp/tidal-dr-evidence/escape-drill.{json,md}`、`gvisor-kind.json` |
| egress 转发/自检/RPZ | `services/egressgateway/proxy.py`、`selfcheck.py`、`config.py:45-46`、`tests/e2e/test_sovereignty_egress_forwarding.py`、`templates/coredns-rpz.yaml:2`、`templates/networkpolicy-dns.yaml:2`、`values-airgap-b.yaml:21-22` |
| 默认 HA/备份 | `deploy/helm/tidal-agent/values.yaml:390-454`、`templates/pg-cluster.yaml`、`templates/wal-archive.yaml` |
| LGTM/告警 | `deploy/compose/observability/*`、`deploy/compose/verify-lgtm.sh`、`deploy/tests/test_observability_stack.py`、`deploy/tests/test_alert_delivery.py` |
| DR | `scripts/dr/pg_failover_drill.sh`、`pg_pitr_drill.sh`、`/tmp/tidal-dr-evidence/pg-*.json` |
| 规模/Kueue | `scripts/kind/kind-3node.yaml`、`run-scale-suite.sh`、`deploy/kueue/{install.sh,queues.yaml}`、`/tmp/tidal-scale-evidence/reports/*.json`、`control-plane-*.json` |
| CI/ruff | `.github/workflows/ci.yml:36,40`、`deploy/compose/observability/webhook_receiver.py`、`deploy/tests/test_alert_delivery.py`、`deploy/tests/test_observability_stack.py` |
| 文档 | `plans/specs/00-architecture-brief.md`、`01a-domain-contract.md`、`06-deployment-observability.md`、`10-enterprise-enhancements.md:32-41,320`、`ADR-012-015-iter3-4.md`、`README.md:14-18` |
| 未闭合企业集成 | `platform/services/apiserver/mcp_catalog.py`、`schemas/tenants.py`、`services/identity_sync/routes.py`、`services/runner/config.py` |