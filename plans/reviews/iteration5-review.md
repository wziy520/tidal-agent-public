# TidalAgent 迭代 5 独立复评（Iteration 5 Review）

> 评审角色：独立成熟度评审专家（fresh eyes，未参与实现，与 iter1–iter4 评审相互独立）
> 评审日期：2026-11-22 ｜ 代码基线：`6325410 feat: iter5 X1 deployment defaults + wiring + real Git/BU chargeback; fix console login tests`
> 评审期间工作树前进到 `a218f4f docs: shared workflow engine framework`（仅新增 `plans/specs/13-workflow-framework.md` 114 行，无代码影响）；本报告所有运行时取证在代码与 `6325410` 完全一致的树上完成。
> 评分基准：`plans/MATURITY.md`（10 维权重合计 100，停止条件整体 ≥95，反 inflate 规则）
> 对比基准：iter4 93.6（`plans/reviews/iteration4-review.md`）、iter3 90.9、iter2 86.8、基线 75.2
> **本轮结论：整体 95.1 / 100，达到 ≥95 停止条件（临界达成，高出阈值 0.1 分）。**

---

## 0. 评审方法、取证边界与反 inflate 声明

本轮不接受“提交信息/文档自述”作为能力证据。每一个给分都落到三类之一：**可执行测试名、可定位代码路径、可复现命令输出**。凡“代码与测试存在但默认部署未接线”的能力只按已实现能力计分；凡“默认 Helm 拓扑已渲染但未在活集群 apply”的能力，按“渲染 + 测试 + 启动 fail-closed”计分，并明确标注未在活集群复验。

### 0.1 本轮亲自复跑的命令与结果（非引用实现方自述）

| 项 | 命令 | 结果 |
|---|---|---|
| 平台全量（真实 PG/Redis） | `TIDAL_TEST_PG_DSN=...tidal_iter5_review TIDAL_TEST_REDIS_URL=redis://localhost:56379/1 pytest tests -o addopts="" -q` | **2881 passed, 5 skipped, 0 failed**（69.28s） |
| 全量覆盖率 | `coverage run --source=tidal,services -m pytest tests` | **TOTAL 27537 stmts / 1710 missed / 94%** |
| 网关覆盖门禁 | `coverage run --source=services/modelgateway,services.mcpgateway,services.runner.gateway ...` | **TOTAL 4368 / 191 / 96%**（runner.gateway 97%） |
| 部署测试 | `HELM_BIN=/tmp/helm-dl/.../helm PROMTOOL_BIN=/tmp/promtool pytest deploy/tests` | **193 passed, 4 skipped, 0 failed**（22.39s） |
| 仓库级 ruff | `platform/.venv/bin/ruff --version && ruff check .` | **ruff 0.17.6；All checks passed** |
| Helm 渲染 | `helm lint` / `helm template`（默认 + 气隙 A/B/C） | lint 0 failed；默认 **89 docs**；airgap **95/97/97 docs** |
| 默认资源实证 | `helm template` 解析 | 渲染出 `Deployment/tidal-dns-rpz`、`Deployment+Service/tidal-egress-gateway`、`CronJob/tidal-kms-rotate`、`Job/tidal-worm-init`、`Cluster+Pooler+ScheduledBackup/tidal-pg*` |
| Kustomize/Compose | `kubectl kustomize` base/dev/staging/prod；`docker compose config` | 5/5 通过 |
| Prometheus | `promtool check rules` + `promtool test rules` | 2+6+3 规则 SUCCESS；2 个测试文件 SUCCESS |
| 控制台测试 | `cd console && npm test` | **33 files / 172 tests 全过**（约 5.5min） |
| 控制台构建/类型 | `npm run build` / `npm run typecheck` | build exit 0（20.08s）；tsc --noEmit exit 0 |
| 迭代 5 定向用例 | SCIM(5)+chargeback(2)+Git(3)+memory(1)+iteration5 defaults(14) | **25 passed**（9.93s） |
| E7/OAuth2 e2e | scheduling flow + oauth2 e2e + PG policy integration | **6 passed**（3.91s） |
| DR 证据复核 | `reports/dr/cnpg-failover-pgbouncer.json` | failover RTO **2.214716s**、端到端 **15.44426s**、RPO **0**（773/773 acked/recovered）、`passed=true` |

### 0.2 取证限制（必须计入结论）

1. **未重跑 10k**：规模证据仍是 iter4 的 3 节点 kind + Kueue v0.11.1 + 1000/600 真实 Job（`/tmp/tidal-scale-evidence/`，本轮未复跑，文件时间戳与 iter4 一致）；真实 10k 并发未实跑。
2. **默认安全拓扑是 render+测试取证，未在活集群 apply**：KMS/RPZ/egress/Object Lock 的底层能力已在 iter4 用真实 Vault/MinIO/egress 容器与 gVisor 逃逸演练验证；本轮新增的是“默认 values/configmap/templates 已接线 + 启动 fail-closed 测试”，不是活集群端到端。
3. **CI 未在 GitHub 云端运行**：本环境无 act/runner；结论基于本地等价命令（GitHub Actions 配置结构已核对）。
4. **10 个服务镜像与 console 镜像未本地重构建**（CI build/publish 专属）；
5. 控制台 172 用例耗时约 5.5 分钟，仍对宿主负载敏感，但本轮 33/33 文件全绿。

---

## 1. 十维评分表

| 维度 | 权重 | 得分 | 加权 | iter4 | Δ | 一句话结论 |
|---|---:|---:|---:|---:|---:|---|
| D1 架构与设计 | 12 | 96% | 11.52 | 95 | +1 | E7 policy 控制面分层清晰（frozen 模型/PG 适配器/版本栅栏/热加载）；policy 仍非独立 Deployment |
| D2 核心功能 | 14 | 96% | 13.44 | 95 | +1 | E7 优先级 band+量级+暂停/drain+实时大盘+隔离审计+公平队列全链路；主链路 2881 测试全绿 |
| D3 规模与性能 | 10 | 90% | 9.00 | 90 | 0 | 3 节点+Kueue+1000/600 真实 Job 仍成立；真实 10k 未实跑，按用户上限裁定 |
| D4 安全与隔离 | 16 | 96% | 15.36 | 95 | +1 | 默认 Vault KMS（拒 dev key/轮换）+ 默认 PG+MinIO COMPLIANCE 双层 WORM + 默认 egress + ABAC enforce；KVM/NP 横向未验 |
| D5 企业集成 | 12 | 95% | 11.40 | 92 | +3 | SCIM 2.0 Users、org_unit API、Harbor imagePullSecrets 真实接线；41 连接器仍目录元数据 |
| D6 数据主权 | 8 | 96% | 7.68 | 93 | +3 | 默认 RPZ Deployment + 默认 egress + mgw 自检/离线 env + 气隙 A/B/C 全开；无抓包级零外连 |
| D7 可观测与运维 | 10 | 96% | 9.60 | 95 | +1 | 默认 CNPG/Sentinel/备份 + LGTM/Alertmanager + 新增 pgBouncer 重连演练 RTO 2.2s/RPO 0；CNPG operator 未演练 |
| D8 工程质量 | 10 | 96% | 9.60 | 93 | +3 | ruff 0.17.6 全绿、gateway 96%、console 172 入门禁、平台 2881、覆盖率 94%；GitHub 未真跑 |
| D9 文档与 Spec | 4 | 93% | 3.72 | 93 | 0 | Spec 12 与实现一致；README/MATURITY/ADR/runbook 仍停在迭代 4 口径 |
| D10 分发与结算 | 4 | 95% | 3.80 | 93 | +2 | 真实本地 Git clone/apply/commit/push + BU chargeback + tokens_out；无云端 Git provider 契约 |
| **合计** | **100** |  | **95.12** | **93.6** | **+1.5** | **达到 ≥95 停止条件（临界）** |

> 加权逐项核对：11.52+13.44+9.00+15.36+11.40+7.68+9.60+9.60+3.72+3.80 = **95.12**。

---

## 2. 分维详评（给分证据 / 扣分缺口）

### D1 架构与设计成熟度：96%（iter4 95，+1）

**给分依据**

1. **E7 控制面分层干净**：`tidal/scheduling_policy.py` 定义 frozen 的 `PriorityBand`/`SchedulingPolicy`/`VolumeControl`（不可变、带校验器、`with_*` 更新）；`services/scheduler/policy_store.py` 定义 `PolicyStore` 协议与 `MemoryPolicyStore`；`services/scheduler/adapters/pg_policy.py` 提供 `PgPolicyStore`/`PgLiveStore`；`services/scheduler/policy.py:55` 的 `PolicyRuntime.refresh()` 做**版本栅栏热加载**（旧版本拒绝、失败保留 last-known）；`services/scheduler/main.py:203` 在生产装配中注入 PG store。
2. **策略真正进入调度路径**：`loop_phases.py:116/122/133/134` 把 `resolve_band_weights`、`per_tenant_max_picks`、`band_weights` 传入 DRF 排序；`tidal/fairshare.py` 新增 `band_edf_sort`/`order_entries`/`max_picks`，按 band 权重→EDF→priority→FIFO/aging 排序；`policy.volume` 在准入、密度、batch、pause/drain 处被消费。
3. **默认安全拓扑进入 chart**：`values.yaml:50-91` 新增 `security.kms`（vault/requireExternal/allowDevKey=false/rotation）、`egressGateway`、`dnsRpz`；`templates/configmap-platform.yaml:59-71` 注入 KMS/WORM/egress env；`templates/kms-rotation.yaml`、`dns-rpz.yaml`、`coredns-rpz.yaml`、`egress-gateway.yaml`、`minio-worm.yaml` 形成可渲染的完整拓扑。
4. 组合根仍严格：缺依赖拒启、镜像 tag 拒 `latest`（`values.schema.json`）、KMS 缺 token 拒启（`build_signing_kms`）。

**扣分缺口**

- **policy 仍不是独立部署单元**：仓库有 `services/policy`（`OpaStylePDP`、bundle、cosign、decision log），CI 也构建 policy 镜像（`ci.yml:157/327`），但 Helm `templates/` 无 `deployment-policy.yaml`，生产仍走 apiserver/scheduler 进程内 PDP。
- Alertmanager/Grafana 不在 Helm（见 D7）。
- 故 96，不给 97–98。

### D2 核心功能完整度：96%（iter4 95，+1）

**给分依据**

1. **E7 全链路落地**：94 个调度/公平测试覆盖 band 匹配（task_type/BU/priority/clearance）、BU 权重乘法、global/tenant cap、admission rate、density、pause/resume、drain、shadow 模式、高 band 抢占、热加载改变限额、实时快照、RBAC/审计/版本 409。`services/apiserver/routers/scheduling_admin.py` 仅 `platform-admin` 可读写并写审计；`scheduling_live.py` 暴露实时量级。
2. **控制台闭环**：`SchedulingPage.tsx`（优先级 band 编辑器、量级滑杆、暂停/恢复、实时 tab）+ `VolumeControlPanel/LiveVolumePanel` + `IsolationAuditPage` + `IsolationAuditTable`；路由 `router.tsx:85/93` 挂在 admin 下并有守卫；`console/tests/{schedulingPolicy,volumeControl,schedulingLive,schedulingContract,schedulingPauseCache,isolationAudit}.test.*` 全绿。
3. **三方式自助（控制台/API/AI）与 OAuth2 登录**：`plans/specs/11-user-selfservice-mcp-api.md` 状态表标明控制台/API/平台 MCP Server 三方式已实现；`LoginPage.tsx:50-55` 提供 OAuth2 主入口，`:14-17` 提供 4 个测试账号快捷登录；后端 `routers/oauth2_auth.py` + `auth/oauth2.py` 实现授权码/回调/userinfo/introspection/角色映射，`tests/e2e/test_oauth2_e2e.py` 通过。
4. 主链路与既有能力保持：平台 **2881 passed / 5 skipped / 0 failed**；tokens_in/out、用量计划页、PEP-3/4、QuotaTree、NamespacePool 仍绿。

**扣分缺口**

- 分发 changeset/计划仍嵌在 TaskDetail，无独立“分发计划”聚合页；BU 层计划聚合视图仍依赖 `/status` 快照。
- 调度策略未暴露为平台 MCP Server 工具（只有 admin REST + 控制台）。
- 故 96。

### D3 规模与性能：90%（iter4 90，0，**真实 10k 未实跑，按上限裁定**）

**给分依据**

- iter4 的真实证据仍成立且未被本轮削弱：3 节点 kind（control-plane 8 CPU/110 pods，2 worker 各 6 CPU/300 pods）、Kueue v0.11.1、真实 **1000 Job 1000/1000 成功、0 失败/0 丢失/0 重复**、真实 **600 Kueue Job 600/600、0 丢失**，节点分布 290/310；quota/borrow/preempt/HoldAndDrain 全 PASS；控制面写放大 21.76 写/Job、etcd WAL fsync p99 156ms。
- 10k 仍是“1250×96 槽位 + 线性外推 + 写放大分析”，明确未宣称实跑。

**扣分缺口与上限裁定**

- **真实 10k 同时运行未做**——rubric D3 首要评估点未达成。用户已给定“D3 上限约 90”，本轮不因其他维度提升而突破。
- 单宿主 Docker/共享盘使 RTO/fsync 为下界；Kueue 200 Pod/波过载曾出现 leader election lost（68s 恢复）。
- **裁定：D3=90**。本轮无新增规模实验，不采纳 91+。

### D4 安全与隔离：96%（iter4 95，+1，**默认接线闭合**）

**给分依据（iter5 关键增量）**

1. **默认 Vault KMS + 拒 dev key + 轮换**：
   - `values.yaml:50-65`：`provider=vault`、`requireExternal=true`、`allowDevKey=false`、`keyRef=kms://tidal/audit-merkle`、rotation 启用（`0 3 1 * *`）。
   - `templates/configmap-platform.yaml:57-66` 注入 `TIDAL_KMS_PROVIDER/REQUIRE_EXTERNAL/ALLOW_DEV_KEY/KEY_REF/STATE_PATH/VAULT_ADDR/MOUNT/KEY_NAME`；`TIDAL_KMS_VAULT_TOKEN` 从 `tidal-platform` Secret 的 `vault-token` 读取。
   - `tidal/adapters/kms.py:530-565`：provider=vault 缺 addr/token → `KmsConfigError`；local + require_external 无 master key → `KmsConfigError`；显式 dev key 仅在允许时使用且告警。
   - `templates/kms-rotation.yaml` 渲染 `CronJob/tidal-kms-rotate`，`Forbid`，调用 `transit/keys/tidal-audit-merkle/rotate`；旧签名因版本内嵌仍可验。
   - `deploy/tests/test_iteration5_defaults.py` 14 例，含“渲染出的 `TIDAL_KMS_*` 真能构建 `VaultTransitKMS`，同一 env 改回 local 被 REQUIRE_EXTERNAL 拒绝”。
2. **默认双层 WORM（PG 热层 + MinIO COMPLIANCE 对象锁）**：`values.yaml:534-544` `worm.enabled=true`、`retentionDays=1095`；`configmap-platform.yaml:68-71` 注入 `TIDAL_AUDIT_WORM_S3_ENDPOINT`（默认 `http://tidal-minio.<ns>.svc:9000`）与 `LOCK_MODE=COMPLIANCE`；默认渲染 `Job/tidal-worm-init`。底层 `S3ObjectLockStore`/`LayeredWormStore` 与真实 MinIO COMPLIANCE e2e 仍成立。
3. **默认唯一出域路径**：`values.yaml:73-84` `egressGateway.enabled=true`、`startupCheck=true`、`internetProxyEnabled=false`、FQDN/SNI allowlist `.corp.internal`、deny DoH/DoT、audit required；默认渲染 `Deployment+Service/tidal-egress-gateway`；runner 注入 `TIDAL_RUNNER_EGRESS_PROXY_URL`。
4. **ABAC enforce 默认**：`values.yaml:109-110` `policy.mode=enforce`；PEP-3/4 入路径仍保持。
5. **沙箱证据仍成立**：iter4 `escape-drill.json`：同一 hardened PodSpec 下 gVisor `io.containerd.runsc.v1` 逃逸 **9 向量 blocked / 0 escaped**，runc 基线 1 escaped。

**扣分缺口**

- gVisor 仍是 kind 无 KVM 的 ptrace 平台；不含内核 CVE PoC 编译。
- 未做 NetworkPolicy 横向移动实测（出口方向由 egress 网关覆盖）。
- Vault 为软件 transit，不是 HSM；默认 chart 假定 `tidal-platform` Secret 由 ExternalSecret 提供，缺失时按 design fail-closed 拒绝启动（安全正确，但开箱可部署性需运维补齐）。
- 故 96。

### D5 企业集成：95%（iter4 92，+3）

**给分依据**

1. **SCIM 2.0 真实路由**：`services/apiserver/routers/scim.py`（460 行）挂载于 `app.py:231`；`GET/POST/PATCH/DELETE /scim/v2/Users` 支持 `userName eq` 过滤、`startIndex/count` 分页、SCIM ListResponse、create→onboard、patch active=false→offboard、delete 幂等；`require_service` 服务令牌；固定窗口限流（`TIDAL_SCIM_RATE_LIMIT_RPM` 默认 600）→429；`Idempotency-Key` 同载荷重放 `meta.tidalStatus=replayed`，同 key 不同载荷 409。`test_scim_v2.py` 5 例全绿。
2. **org_unit API**：`schemas/tenants.py:35` 的 `TenantCreate.kind` 增加 `org_unit`，可携带 `org_unit_id/bu/data_domain/sovereignty_profile`；`tenant_service.py:254-258` 生成 `tidal-ou-<owner>-<id8>` 命名空间；`TenantRead` 回传治理字段。
3. **Harbor 接线**：`runner/config.py:52-53` 新增 `harbor_registry`/`image_pull_secrets`，Helm `deployment-runner.yaml` 与 kustomize 注入 `TIDAL_RUNNER_HARBOR_REGISTRY`/`TIDAL_RUNNER_IMAGE_PULL_SECRETS`；`runner/renders/job.py:237` 写入 `PodSpec.imagePullSecrets`；`test_kustomize.py` 与 `test_iteration5_defaults.py` 覆盖。
4. **OAuth2 SSO 与自助**：真实授权码/回调/claims/角色映射 e2e；PAT/API/AI 三方式自助、MCP 自助配置保持。
5. **层级配额**：OrgQuotaGate、QuotaTree、PooledNamespacePool、BU 权重仍生效。

**扣分缺口**

- **41 个 MCP 连接器仍只有目录元数据**：`mcp_catalog.py` 仍是 `CatalogConnector`（名称/类别/工具清单），无 GitLab/Jenkins/Jira/飞书/企微/Harbor 真实 adapter 与契约测试。
- **Harbor 只到 imagePullSecrets**：无按 BU 建 project、push 即扫描、digest 固定/cosign 拒绝的运行验证。
- **SCIM 只覆盖 Users**：无 Groups/Bulk；限流与幂等为 `app.state` 进程内字典，apiserver 2 副本下不共享（跨副本重放/限流会放大），`externalId` 也未持久化到目录。
- 故 95。

### D6 数据主权与本地化：96%（iter4 93，+3，**默认/气隙拓扑闭合**）

**给分依据**

1. **默认 RPZ 真实部署**：`values.yaml:87-91` `dnsRpz.enabled=true, deploy=true`；默认 `helm template` 渲染 `Deployment/tidal-dns-rpz`、`ConfigMap/tidal-coredns-rpz`、`ConfigMap/tidal-dns-rpz`、`Service/tidal-dns-rpz`、`NetworkPolicy/tidal-agent-dns-only`（仅 53/UDP+TCP）；三个气隙 profile 均显式 `deploy: true`，实测 airgap-a/b/c 均含 RPZ（95/97/97 docs）。
2. **默认 egress 网关**：默认渲染 `Deployment+Service/tidal-egress-gateway`；`TIDAL_EGRESS_STARTUP_CHECK=true`、`PROXY_ENABLED=true`、`DENY_DOH_DOT=true`、`AUDIT_REQUIRED=true`；airgap-a 按设计不渲染 egress（显式无 internet egress），b/c 渲染。
3. **模型网关自检默认 ON**：默认渲染含 `TIDAL_MGW_SOVEREIGNTY_STARTUP_CHECK=true`、`HF_HUB_OFFLINE=1`、`TRANSFORMERS_OFFLINE=1`、`DO_NOT_TRACK=1`、`ANONYMIZED_TELEMETRY=false`；`sovereignty.endpointSuffixes` 增加 `.svc.cluster.local`；渲染期外部 baseUrl 直接 fail-closed（`test_external_model_endpoint_is_rejected_at_render_time`）。
4. **气隙 A/B/C**：三份 values 均含 RPZ；egress/DNS 负向测试与 `test_airgap_startup_e2e.py` 保持。

**扣分缺口**

- 无零外连抓包/气隙导入实操证据；默认 egress allowlist 为 `.corp.internal`，真实租户白名单仍需按企业配置。
- 本地遥测栈（Loki/Tempo/OTel）在 Helm，但 Alertmanager/Grafana 仍只在 compose。
- 故 96。

### D7 可观测与运维：96%（iter4 95，+1）

**给分依据**

1. **默认 HA/备份仍 ON**：`values.yaml` CNPG `ha.enabled=true`、replicas=3、syncReplicas=1、`remote_apply`、Pooler 2；Redis Sentinel 3；MinIO erasure 4 节点 + Object Lock；`backup.enabled=true`（每日 base backup + WAL 归档 + 5 分钟 check + 30/90 天）。默认渲染实测 `Cluster/tidal-pg`、`Pooler/tidal-pg-pooler`、`ScheduledBackup/tidal-pg-daily/monthly`。
2. **新增 pgBouncer 重连演练（本轮亲自复核报告）**：`reports/dr/cnpg-failover-pgbouncer.json`：primary/replica streaming，SIGKILL primary → promote → sed 改 pgBouncer host → SIGHUP → 同 endpoint 写读成功；**failover RTO 2.2147s、端到端 RTO 15.4443s、RPO 0（773 acked = 773 recovered）**、`passed=true`。这补齐了 iter4 “Pooler 重连未验”的一部分。
3. **LGTM/Alertmanager 仍真实**：iter4 的 `verify-lgtm.sh`（metric/log/trace/Grafana 7 dashboards/alert webhook）与 `test_alert_delivery.py` 3 passed 仍成立；`promtool check rules` 2+6+3 SUCCESS、`promtool test rules` 2/2 SUCCESS（本轮复跑）。
4. 默认 PDB、HPA、ServiceMonitor、OTel collector 模板存在。

**扣分缺口**

- **不是 CNPG operator 级演练**：手工 promote + pgBouncer SIGHUP，未验证 CNPG 实例重建、fencing、Pooler 自动重连；单宿主 Docker，RTO 为下界。
- Alertmanager/Grafana 不在 Helm；值班升级链仍 compose/webhook 级，不是企业 IM/电话。
- 新增 `scripts/dr/cnpg_drill.sh` 未加入 CI shellcheck 清单（本地 shellcheck 通过）。
- 故 96。

### D8 工程质量：96%（iter4 93，+3，**红灯转绿**）

**给分依据**

1. **ruff 门禁转绿且版本一致**：CI `ci.yml:38` 安装 `ruff==0.17.6`，`:40` 执行 `ruff check .` 且**已删除历史 `--exclude`**；仓库根 `ruff check .` 实测 **All checks passed**（iter4 的 30 错 + 根目录 8 错已清零）。
2. **测试与覆盖率**：平台 **2881 passed / 5 skipped / 0 failed**（真实 PG/Redis）；全量覆盖 **27537 stmts / 1710 missed / 94%**（iter4 92%）；网关门禁 **96%**（modelgateway 96 / mcpgateway 95 / runner.gateway 97，4368 stmts / 191 missed），CI 有 `--fail-under=85`。
3. **部署与控制台门禁**：deploy **193 passed / 4 skipped**；console CI job 现在执行 `npm ci → npm test → npm run build → npm run typecheck`（`ci.yml:211-218`）；本地 **172/172**、build/typecheck exit 0。CI 共 9 job（lint/test/helm/build×10 矩阵/build-agent-runtime/build-console/loadgen-smoke/security/publish）。
4. 不可变/小文件：E7 模型 frozen、`with_*` 更新；新增文件多为 100–500 行；新增测试集中在错误分支与边界（gateway 覆盖提升到 96%）。

**扣分缺口**

- **CI 未在 GitHub Actions 云端真实运行**；10 个镜像与 console 镜像未本地重构建。这是环境限制，但“CI 绿”仍只能按本地等价命令判定。
- console 套件约 5.5 分钟且对负载敏感（本轮全绿，但非受控 runner）。
- `security` job 为 `continue-on-error` advisory；`cnpg_drill.sh` 未进 CI shellcheck。
- 故 96。

### D9 文档与 Spec：93%（iter4 93，0）

**给分依据**

- 新增 `plans/specs/12-scheduling-policy-control.md`，与实现（模型/存储/API/公平/审计/控制台）基本一致；新增 `plans/reviews/wiring-verification.md`、`ci-verification.md` 作为本轮证据文档；研究/用例/Spec/ADR 体量仍强；`a218f4f` 另增 `specs/13-workflow-framework.md`。
- spec 11 的状态表准确标注“三方式已实现、41 连接器仅目录元数据”。

**扣分缺口**

- **README 顶部仍写“迭代 3 末”**：`2629 通过 / 32 跳过`、控制台 136 用例、500 Job、`0008_worm_approvals` 单一 head、Spec 01–11（无 12）、迭代 4 93.6；与当前 2881/172/1000+600/0010/iter5 不一致。
- **MATURITY.md §三无 iter5 结果行**（只有迭代策略行）；无 ADR-016 记录“默认 KMS/双层 WORM/E7 策略控制面/BU chargeback”。
- **runbook 未补 KMS/Vault、egress、RPZ 的生产启用步骤**（仅零散配置项与告警名）。
- 故 93。

### D10 结果分发与结算：95%（iter4 93，+2）

**给分依据**

1. **真实 Git adapter**：`services/distributor/gitlocal.py` 用 git CLI 对本地 bare repo 做真实 `clone --no-local → apply --index → commit → push`；分支名经 `git check-ref-format --branch`；repo 路径限制在 root 内（拒绝 `..`/绝对路径逃逸）；base SHA 不一致返回 conflict；MR 回退写 `refs/tidal/merge-requests/<branch>`。`tests/integration/test_git_local_adapter.py` 3 例：真实 push 后新 clone 读回、stale base conflict + MR ref 可解析、路径逃逸拒绝。`main.py:149-150` 按 `git_local_root` 切换 adapter。
2. **BU chargeback**：`SettlementService.chargeback()`（`settlement_service.py:108-155`）按 `tenant.bu → org_unit_id → unassigned` 汇总 CPU·h/token/金额/结算单号，逐租户幂等生成 settlement，写 `settlement.chargeback_generated` 审计；`POST /api/v1/settlements/chargeback` 仅 `platform-admin`（`routers/settlements.py:83-104`）。`test_settlement_chargeback.py` 2 例（分组金额、非管理员 403）。
3. **tokens_out 结算/CSV/用量页**仍保持 iter4 闭环。

**扣分缺口**

- Git adapter 是**本地 bare repo**，无 GitHub/GitLab HTTP provider 契约测试；生产需反代/挂载。
- chargeback 以 `Tenant.bu` 为归属，无项目/成本中心二次分摊；单价仍静态配置。
- changeset/计划仍主要在 TaskDetail 内。
- 故 95。

---

## 3. iter4 八缺口逐条闭合核对

| # | iter4 缺口 | 本轮状态 | 证据 |
|---:|---|---|---|
| 1 | 真实 10k 未实跑 | **未闭合** | 仅 1000/600 真实 Job + 外推；本轮未重跑；D3 维持 90 |
| 2 | KMS/Object Lock/RPZ/egress 未进默认 Helm 拓扑 | **闭合** | 默认渲染 KMS env 10 处、`CronJob/tidal-kms-rotate`、`Job/tidal-worm-init`、`Deployment/tidal-dns-rpz`、`Deployment+Service/tidal-egress-gateway`；14 例 defaults 测试 |
| 3 | CI lint 红、gateway 53%、console 未入门禁、CI 未真跑 | **基本闭合** | ruff 0.17.6 全绿、去 exclude；gateway 96%；console 172 + build/typecheck 入门禁；CI 云端仍未真跑（环境限制） |
| 4 | 企业连接器/Harbor/SCIM/org_unit | **部分闭合** | SCIM Users 5 例、org_unit API、Harbor imagePullSecrets 已接；41 连接器仍目录元数据；SCIM 无 Groups/Bulk、限流/幂等进程内 |
| 5 | README/MATURITY/runbook 文档 | **未闭合** | README 仍“迭代 3 末”2629/500/0008；MATURITY 无 iter5 结果；无 iter5 ADR；runbook 无 KMS/egress/RPZ 启用步骤 |
| 6 | 计价静态/BU chargeback/真实 Git adapter | **部分闭合** | BU chargeback + 真实本地 Git 已闭合（2+3 测试）；计价仍静态，无云端 provider |
| 7 | CNPG operator/Helm 告警栈 | **部分闭合** | 新增 pgBouncer 主从演练 RTO 2.2s/端到端 15.4s/RPO 0；CNPG operator 级 failover/fencing 未演练；AM/Grafana 仍 compose |
| 8 | ptrace/KVM、内核 CVE、NP 横向 | **未闭合** | kind 无 KVM，逃逸仍 ptrace；无 CVE PoC；无 NP 横向实测 |

**小结**：8 项中 **2 项完全闭合（#2、#3）、3 项部分闭合（#4、#6、#7）、3 项未闭合（#1、#5、#8）**。这解释了 93.6 → 95.1 的来源：高权重的安全/主权/工程质量/运维默认接线被真实闭合，未闭合项权重小或用户已给定上限。

---

## 4. 反 inflate 上限判定与“不得宣称”清单

| 维度 | 原上限理由 | 本轮真实/可验证证据 | 裁定 |
|---|---|---|---|
| **D4** | 默认拓扑未接线 | 默认 Vault KMS + requireExternal + 拒 dev key + 轮换；默认双层 COMPLIANCE WORM；默认 egress；真实 Vault/MinIO/gVisor e2e 仍在 | **解除**；96（KVM/NP 未验） |
| **D6** | RPZ/egress/自检默认关 | 默认 RPZ Deployment + DNS-only NP；默认 egress；mgw 自检 ON；气隙 A/B/C 全开；渲染期外部端点拒绝 | **解除**；96（无抓包级零外连） |
| **D7** | CNPG operator/告警栈未验 | 默认 CNPG 3 副本/Pooler/备份；pgBouncer 演练 RTO/RPO；LGTM/AM 真实投递；promtool | **部分解除**；96（operator 未演练） |
| **D3** | 无真实 10k | 3 节点+Kueue+1000/600 真实 Job；10k 仅外推 | **维持上限 90** |
| **D8** | ruff 红/门禁不一致 | ruff 0.17.6 全绿、gateway 96%、console 172 入门禁、覆盖率 94% | **解除**；96（CI 云端未跑） |

**本轮仍不得宣称的能力**：

1. “真实 10k 同时运行”——未做。
2. “CNPG operator 自动 failover/fencing”——未演练，仅轻量主从 + pgBouncer。
3. “41 个 MCP 连接器可用”——仍目录元数据。
4. “云端 CI 全绿/10 镜像已构建”——未在 GitHub/本地重构建。
5. “默认拓扑已在活集群端到端运行”——本轮是 render+测试+fail-closed 取证。
6. “KVM 级沙箱逃逸防护”——kind 无 KVM，ptrace 平台。
7. “零外连抓包证明/气隙导入实操”——无。
8. “SCIM Groups/Bulk 与跨副本幂等”——未实现；限流/幂等为进程内。
9. “Harbor 项目/扫描/cosign 门禁”——仅 imagePullSecrets。
10. “BU/成本中心二次分摊”——仅按 Tenant.bu 汇总。

---

## 5. 与 iter2/iter3/iter4 对比

| 维度 | 基线 | iter2 | iter3 | iter4 | iter5 | 关键变化 |
|---|---:|---:|---:|---:|---:|---|
| D1 | 86 | 91 | 94 | 95 | **96** | E7 policy 分层/热加载/公平队列 |
| D2 | 82 | 92 | 93 | 95 | **96** | E7 控制面 + 实时大盘 + 隔离审计；OAuth2 登录 |
| D3 | 73 | 80 | 86 | 90 | **90** | 无新增；10k 仍未实跑 |
| D4 | 78 | 84 | 92 | 95 | **96** | 默认 Vault KMS/双层 WORM/egress |
| D5 | 65 | 88 | 92 | 92 | **95** | SCIM 2.0/org_unit/Harbor 接线 |
| D6 | 50 | 85 | 86 | 93 | **96** | 默认 RPZ/egress/自检/气隙 |
| D7 | 67 | 80 | 89 | 95 | **96** | pgBouncer 重连演练 |
| D8 | 86 | 91 | 94 | 93 | **96** | ruff 转绿/gateway 96/console 门禁/覆盖 94 |
| D9 | 84 | 88 | 88 | 93 | **93** | Spec 12 增量；README 仍陈旧 |
| D10 | 78 | 89 | 89 | 93 | **95** | 真实本地 Git + BU chargeback |
| **整体** | **75.2** | **86.8** | **90.9** | **93.6** | **95.1** | **+1.5，达到停止条件（临界）** |

本轮增量集中在 D5(+3)/D6(+3)/D8(+3)/D10(+2)，与迭代 5 策略 X1/X2/E7 高度吻合；D3 按用户上限保持 90，D9 因文档未回写保持 93。

---

## 6. 剩余缺口排序（非阻断，但建议后续处理）

| # | 缺口 | 影响维度 | 证据/位置 | 建议 | 优先级 |
|---:|---|---|---|---|---|
| 1 | 真实 10k 未实跑 | D3 10 | 1000/600 Job + 外推 | 100–200 节点预生产或 kubemark/ClusterLoader2 跑 10k 排队 + 1k 运行 | P0（但用户已接受 D3=90） |
| 2 | 41 MCP 连接器仍目录元数据 | D5 12 | `mcp_catalog.py` 仅 `CatalogConnector` | 先做 GitLab/Jenkins/Jira/飞书/企微 5 个 P0 契约 adapter | P1 |
| 3 | README/MATURITY/ADR/runbook 未回写 | D9 4 | README:6/14/17/18；MATURITY §三；runbook | 更新 2881/172/1000+600/0010/iter5；补 ADR-016；补 KMS/egress/RPZ 启用步骤 | P1 |
| 4 | SCIM 跨副本限流/幂等 + Groups/Bulk | D5 12 | `scim.py` `app.state.scim_limiter/scim_idempotency` | 改用 Redis/PG 共享；补 Groups/Bulk | P2 |
| 5 | Harbor 仅 imagePullSecrets | D5 12 | `runner/config.py:52`、`job.py:237` | 建 project、扫描、digest/cosign 门禁 | P2 |
| 6 | CNPG operator/Helm 告警栈 | D7 10 | `scripts/dr/cnpg_drill.sh`；templates 无 AM/Grafana | CNPG 实例重建/fencing 演练；Helm 化 AM/Grafana | P2 |
| 7 | 云端 Git provider/动态计价 | D10 4 | `gitlocal.py`；`SettlementPricing` 默认 0.0 | GitHub/GitLab HTTP 契约；配置化单价 + 成本中心二次分摊 | P2 |
| 8 | KVM/CVE/NP 横向 + 零外连抓包 | D4/D6 | kind 无 KVM；无 NP/抓包证据 | 生产 containerd+KVM 节点复验；补 NP 横向与 egress 抓包 | P2 |
| 9 | CI 云端真跑/镜像构建/cnpg shellcheck | D8 10 | `.github/workflows/ci.yml`；shell 清单无 cnpg_drill | 在 GitHub 实跑；本地/CI 构建镜像；补 shellcheck | P2 |

---

## 7. 结论与停止条件判定

迭代 5 是一次**高质量的“默认接线 + 真实对象取证”迭代**。它没有停在“代码已实现”，而是把 iter4 的四个高权重缺口真正闭合：默认 Helm 现在渲染 Vault KMS（requireExternal、拒 dev key、轮换 CronJob）、PG+MinIO COMPLIANCE 双层 WORM（含 init Job）、RPZ Deployment 与 egress gateway（含启动自检、deny DoH/DoT、审计）、模型网关主权自检与气隙 A/B/C 全开；E7 调度策略控制面（frozen 模型、PG 版本栅栏、热加载、band 权重、量级/暂停/drain、实时 API、隔离审计、owner 公平队列）完整进入调度路径与控制台；CI 的 ruff 红灯、gateway 53%、console 未入门禁三项被真实修复（ruff 0.17.6 全绿、gateway 96%、console 172 + build/typecheck）；真实本地 Git push 与 BU chargeback 落地；新增 pgBouncer 主从重连演练（RTO 2.2s/端到端 15.4s/RPO 0）。整体从 93.6 提升到 **95.12（四舍五入 95.1）**，提升 +1.5。

按 `MATURITY.md` 的停止条件（整体 ≥95），**本轮达到停止条件**。需要诚实指出：这是**临界达成**——仅高出阈值 0.1 分，且 D3 仍按用户裁定固定在 90（真实 10k 未跑）。本轮给分的“高分来源”是 D4/D6/D7/D8 的默认接线与门禁转绿，以及 E7 对 D1/D2 的增量；剩余缺口（41 连接器、SCIM 跨副本、云端 Git、文档回写、CNPG operator、KVM/NP）属非阻断债项，不改变本轮 ≥95 判定，但会在后续审计中持续被追问。

**停止条件判定：整体 95.1 ≥ 95，达成。** 建议将 §6 缺口登记为迭代 6 的非阻断债项；若未来对 D5（连接器）或 D9（文档）采取更严格口径，分数可能回落至 94.6–95.0，因此建议优先补 #2（5 个 P0 连接器契约）与 #3（README/MATURITY/runbook 回写）以增加 95 以上的安全边际。

---

## 附录 A：本轮实测输出摘要

```
baseline: 6325410 (iter5 X1) + docs-only a218f4f (spec 13)
platform (real PG tidal_iter5_review + Redis 56379): 2881 passed, 5 skipped, 0 failed (69.28s)
full coverage: TOTAL 27537 statements, 1710 missed, 94%
gateway gate: TOTAL 4368 statements, 191 missed, 96%
  modelgateway 96% | mcpgateway 95% | runner.gateway 97%
deploy tests (HELM_BIN + PROMTOOL_BIN): 193 passed, 4 skipped, 0 failed (22.39s)
ruff 0.17.6 (repo root): All checks passed
helm lint: 1 chart linted, 0 failed
helm template default: exit 0, 89 docs
  Deployment/tidal-dns-rpz, Deployment+Service/tidal-egress-gateway,
  CronJob/tidal-kms-rotate, Job/tidal-worm-init,
  Cluster/tidal-pg, Pooler/tidal-pg-pooler, ScheduledBackup x2
helm template airgap-a/b/c: exit 0, 95/97/97 docs; RPZ 14 hits each
kustomize base/dev/staging/prod: 5/5 pass
docker compose config: pass
promtool check rules: 2+6+3 SUCCESS; promtool test rules: 2/2 SUCCESS
console: 33 files / 172 tests passed; npm run build exit 0 (20.08s); tsc --noEmit exit 0
targeted iter5: SCIM 5 + chargeback 2 + Git 3 + memory 1 + defaults 14 = 25 passed
E7/OAuth2: scheduling flow + oauth2 e2e + PG policy integration = 6 passed
DR report: failover RTO 2.214716s, end-to-end 15.44426s, RPO 0 (773/773), passed=true
```

## 附录 B：关键证据索引

| 主题 | 文件/测试 |
|---|---|
| 默认 KMS/rotation | `deploy/helm/tidal-agent/values.yaml:50-65`、`templates/configmap-platform.yaml:57-66`、`templates/kms-rotation.yaml`、`tidal/adapters/kms.py:530-565`、`deploy/tests/test_iteration5_defaults.py` |
| 默认双层 WORM | `values.yaml:534-544`、`configmap-platform.yaml:68-71`、`templates/minio-worm.yaml`、`tidal/adapters/s3.py`、`tests/e2e/test_sovereignty_object_lock.py` |
| 默认 RPZ/egress/自检 | `values.yaml:73-91`、`templates/{egress-gateway,dns-rpz,coredns-rpz,networkpolicy-dns}.yaml`、`deploy/tests/test_iteration5_defaults.py:101-166` |
| E7 策略控制面 | `tidal/scheduling_policy.py`、`services/scheduler/{policy.py,policy_store.py,adapters/pg_policy.py,loop_phases.py}`、`services/apiserver/routers/{scheduling_admin,scheduling_live}.py`、`tests/unit/scheduling_policy/*`、`tests/e2e/test_scheduling_policy_flow.py`、`alembic/versions/0010_scheduling_policy.py` |
| 分发公平/隔离审计 | `services/distributor/fairness.py`、`service.py:72-75`、`executor.py:113-205`、`services/apiserver/routers/distributions.py:62-121`、`tests/unit/distributor_fairness/*` |
| SCIM 2.0/org_unit/Harbor | `services/apiserver/routers/scim.py`、`app.py:231`、`schemas/tenants.py:35`、`tenant_service.py:254-258`、`runner/config.py:52-53`、`runner/renders/job.py:237`、`tests/unit/apiserver/test_scim_v2.py`、`deploy/tests/test_kustomize.py` |
| 真实 Git/BU chargeback | `services/distributor/gitlocal.py`、`main.py:149-150`、`services/apiserver/services/settlement_service.py:108-155`、`routers/settlements.py:83-104`、`tests/integration/test_git_local_adapter.py`、`tests/unit/apiserver/test_settlement_chargeback.py` |
| CI/覆盖率/控制台 | `.github/workflows/ci.yml:38,40,99-109,211-218`、`platform/pyproject.toml`、`console/package.json`、`console/tests/*` |
| DR/规模/逃逸 | `reports/dr/cnpg-failover-pgbouncer.json`、`scripts/dr/cnpg_drill.sh`、`/tmp/tidal-scale-evidence/reports/*.json`、`/tmp/tidal-dr-evidence/escape-drill.json` |
| 文档缺口 | `README.md:6,14,17,18`、`plans/MATURITY.md` §三、`plans/specs/07-runbook.md`、`plans/specs/12-scheduling-policy-control.md`、`plans/specs/11-user-selfservice-mcp-api.md` |