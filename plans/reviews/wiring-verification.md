# 迭代 5 X1：能力默认启用与真实接线验证（wiring-verification）

> 日期：2026-11-22 ｜ 范围：闭合 iter4 评审缺口 #2/#4/#6/#7（D4/D6/D5/D10/D7）以及 E7a memory 组合根接线
> 约束：不创建 kind/CNPG operator；复用本机 `tidal-pg:55432`/`tidal-redis:56379`；演练只用一次性
> `postgres:16-alpine` + alpine/pgBouncer 轻量容器，结束后自动删除。

## 1. 结论

| 缺口 | 状态 | 关键证据 |
|---|---|---|
| D4 KMS 默认外部化、拒 dev key、轮换、PG+MinIO 双层 WORM | **闭合（默认拓扑 + 启动拒绝）** | `test_iteration5_defaults.py` 14 例；`kms-rotation.yaml`；渲染出的 KMS env 可构建 Vault transit 且拒 dev key |
| D6 RPZ 真实部署、默认 egress、mgw 自检 ON | **闭合** | 默认 `helm template` 渲染 `tidal-dns-rpz`/`tidal-egress-gateway`/`tidal-agent-dns-only`；气隙 A/B/C 均 `deploy: true` |
| D5 Harbor imagePullSecrets、SCIM 2.0、org_unit API | **闭合（真实请求路径）** | runner `TIDAL_RUNNER_*` 接线（Helm+kustomize）；`/scim/v2/Users` 过滤器/分页/限流/幂等；Tenant API 接受 `org_unit` |
| D10 真实 Git adapter、BU chargeback | **闭合（真实 git 对象 + 账单）** | 本地 bare repo 真 clone/apply/commit/push；`POST /settlements/chargeback` 按 BU 汇总 |
| D7 轻量 PG 主从 + pgBouncer 重连演练 | **闭合（实测 RTO/RPO）** | `scripts/dr/cnpg_drill.sh`：failover RTO 2.215s，端到端 RTO 15.444s，RPO 0 txn（773/773） |
| memory_stack 注入 policy + live store | **闭合** | ASGI 编辑 → scheduler 生效 → `/scheduling/live` 返回 `source=scheduler` |

## 2. D4 安全默认接线

- `values.yaml` 新增 `security.kms`（`provider=vault`、`requireExternal=true`、`allowDevKey=false`、
  `keyRef=kms://tidal/audit-merkle`）与 `security.auditWorm.lockMode=COMPLIANCE`。
- `configmap-platform.yaml` 注入 `TIDAL_KMS_PROVIDER/REQUIRE_EXTERNAL/ALLOW_DEV_KEY/VAULT_ADDR/MOUNT/
  KEY_NAME/STATE_PATH`，apiserver Deployment 从 `tidal-platform` 读取 `vault-token`；MinIO 凭据同样以
  `secretKeyRef` 注入。
- `worm.enabled=true`：PG 热层 + `tidal-worm-init` Job 创建 COMPLIANCE Object Lock 桶（1095 天），
  `TIDAL_AUDIT_WORM_LOCK_MODE=COMPLIANCE`、`TIDAL_AUDIT_WORM_S3_ENDPOINT=http://tidal-minio.<ns>.svc:9000`。
- `templates/kms-rotation.yaml`：`tidal-kms-rotate` CronJob `0 3 1 * *`、`Forbid`，Vault transit
  `keys/tidal-audit-merkle/rotate`；旧签名因版本内嵌仍可验证。
- 启动拒绝：`test_require_external_refuses_dev_key_at_startup` 覆盖 `provider=local` + dev secret 与
  `provider=vault` 缺 token 两种 `KmsConfigError`；新增
  `test_rendered_kms_config_builds_vault_and_rejects_dev_keys` 证明 chart 渲染出的 `TIDAL_KMS_*`
  真能构建 `VaultTransitKMS`，同时同一份 env 改回 `local` 会被 `REQUIRE_EXTERNAL` 拒绝。

测试：`deploy/tests/test_iteration5_defaults.py`（14 passed，含 Harbor/KMS 用例）。

## 3. D6 数据主权默认拓扑

- 默认 values：`dnsRpz.enabled=true, deploy=true`；`egressGateway.enabled=true`；三个气隙 profile 均
  显式 `dnsRpz.deploy: true`，`endpointSuffixes` 增加 `.svc.cluster.local`（集群内模型端点）。
- 修正 Helm `default` 对 `false` 的误判：RPZ 条件改用 `dig "enabled" true`/`dig "deploy" false`，
  `dnsRpz.enabled=false` 时不再渲染 ConfigMap/Deployment/NetworkPolicy。
- 默认渲染包含 `tidal-dns-rpz` Deployment、`tidal-coredns-rpz`/`tidal-dns-rpz` ConfigMap、
  `tidal-agent-dns-only`（仅 53/UDP+TCP）与 `tidal-egress-gateway`（Service+Deployment）。
- mgw：`TIDAL_MGW_SOVEREIGNTY_STARTUP_CHECK=true`、`HF_HUB_OFFLINE=1`、`TRANSFORMERS_OFFLINE=1`、
  `DO_NOT_TRACK=1`、`ANONYMIZED_TELEMETRY=false`；模型端点 baseUrl 在渲染期即按后缀白名单 fail-closed。

## 4. D5 企业集成接线

- **Harbor imagePullSecrets**：Helm `deployment-runner.yaml` 通过 helper `extraEnv` 注入
  `TIDAL_RUNNER_HARBOR_REGISTRY`、`TIDAL_RUNNER_IMAGE_PULL_SECRETS`（此前只有无前缀的 configmap key，
  `RunnerSettings(env_prefix="TIDAL_RUNNER_")` 读不到）；kustomize base 同步注入。tenant Job 渲染器将
  其写入 `PodSpec.imagePullSecrets`（既有 `test_render_job.py`）。
- **SCIM 2.0**：新增 `services/apiserver/routers/scim.py` 并挂载到真实 app；`/scim` 绕过平台信封。
  - `GET /scim/v2/Users`：`userName eq "..."` 过滤、`startIndex/count` 分页、SCIM ListResponse；
  - `POST` 映射 onboard、`PATCH active=false` 映射 offboard、`DELETE` 幂等 offboard，均复用 lifecycle saga；
  - 固定窗口限流（`TIDAL_SCIM_RATE_LIMIT_RPM`，默认 600）→ 429；`Idempotency-Key` 同载荷重放返回
    `meta.tidalStatus=replayed`，同 key 不同载荷 → 409 `IDEMPOTENCY_CONFLICT`。
- **org_unit API**：`TenantCreate.kind` 增加 `org_unit`，可直接携带 `org_unit_id/bu/data_domain/
  sovereignty_profile`；命名空间为 `tidal-ou-<owner>-<id8>`；`TenantRead` 返回治理字段。

测试：`test_scim_v2.py`（5 passed）、`test_kustomize.py::test_runner_harbor_registry_and_pull_secrets_are_wired`。

## 5. D10 真实 Git 与 BU chargeback

### 5.1 真实 Git adapter

`services/distributor/gitlocal.py`（`LocalGitHost`）使用 git CLI 对本地 bare repo 执行真实
`clone → apply --index → commit → push`；分支名经 `git check-ref-format --branch` 校验，repo 路径被
限制在 root 内（拒绝 `..`/绝对路径/逃逸），base SHA 不一致返回 conflict，MR 回退写入
`refs/tidal/merge-requests/<branch>`。`DistributorSettings.git_local_root` 非空时 `build_dependencies`
切换到该 adapter（默认仍是 HTTP host）。

集成测试 `tests/integration/test_git_local_adapter.py`（3 passed）：真实 bare repo 中 push 后从新 clone
读回 `results/report.txt`；并发推进后 stale base 返回 conflict 且 MR ref 可解析；路径逃逸被拒。

### 5.2 BU chargeback

`SettlementService.chargeback()` 对账期逐租户幂等生成 settlement，再按
`tenant.bu → org_unit_id → unassigned` 汇总 CPU·h/token/金额/结算单号；`POST /api/v1/settlements/chargeback`
仅 platform-admin，写 `settlement.chargeback_generated` 审计。测试 `test_settlement_chargeback.py`
（2 passed）：auto=2 租户计 5.25 CNY、bu-power 0、unassigned 0.50、总额 5.75；非管理员 403。

## 6. D7 轻量 PG 主从 + pgBouncer 演练

`scripts/dr/cnpg_drill.sh`：primary/replica（`postgres:16-alpine` streaming）+ 本地构建的
`tidal/pgbouncer:1.22-alpine`（alpine + apk pgbouncer，非 operator、非 kind）。writer 经 pgBouncer 写入；
SIGKILL primary → `pg_ctl promote` → sed 改写 pgBouncer `[databases] host` → SIGHUP 重载 → 通过同一
endpoint 新连接写读验证。容器用后自动 `docker rm -f`（失败时加 `--keep` 才保留）。

实测（`reports/dr/cnpg-failover-pgbouncer.json`，`passed=true`）：

| 指标 | 实测 | 预算 |
|---|---:|---:|
| 端到端 RTO（SIGKILL → pgBouncer 新连接写成功） | **15.444s** | 1800s |
| Failover RTO（SIGKILL → replica promoted） | **2.215s** | - |
| RPO | **0 txn / 0s**（773 acked = 773 recovered） | 300s |

限制：单宿主 Docker 网络，RTO 为下界；pgBouncer 不做会话迁移（旧连接随 primary 断开），重连由
SIGHUP + 新连接验证；未使用 CNPG operator（按资源约束）。

## 7. memory_stack 注入

`build_memory_stack` 现在创建**同一组** `MemoryPolicyStore`/`MemoryLiveStore`，同时传给
`build_api_app(scheduling_*_store=...)` 和 `SchedulerLoop(policy_store=..., live_store=...)`，并暴露为
`MemoryStack.policy_store/live_store`。测试 `test_memory_stack_scheduling_wiring.py`：ASGI PUT
`global_paused=true` → scheduler cycle → live API `source=scheduler`、`paused=true`、`policy_version=1`。

## 8. 门禁复跑

| 项 | 结果 |
|---|---|
| 平台全量（真实 PG 55432/Redis 56379） | **2881 passed, 5 skipped, 0 failed**（2886 collected） |
| deploy tests | **189 passed, 8 skipped** |
| 新增定向 | SCIM 5、chargeback 2、git 3、memory 1、iteration5 14、kustomize 8 |
| ruff 0.17.6（仓库根） | All checks passed |
| `helm lint` | 1 chart linted, 0 failed |
| `helm template` 默认/气隙 A/B/C | exit 0；默认含 RPZ/egress；A 显式无 internet egress；B/C 含 egress |
| `kubectl kustomize` base/dev/staging/prod | 4/4 通过 |
| `promtool check rules` | 2+6+3 rules SUCCESS |
| `bash -n` + shellcheck | `scripts/dr/cnpg_drill.sh` 通过 |

## 9. 遗留

1. 演练为单宿主 Docker，RTO 下界；未验证 CNPG operator/Pooler 的实例重建与 fencing（按约束不引入）。
2. SCIM 覆盖 `Users`（filter/pagination/patch/delete/rate-limit/replay），未实现 `Groups`/`Bulk`；
   `externalId` 仅作幂等键，未持久化到目录。
3. `LocalGitHost` 是本地 bare repo 实现，生产 HTTP 前置（git http-backend/gitea）需按部署挂载/反代。
4. BU chargeback 以 `Tenant.bu` 为归属，未按项目/成本中心做二次分摊；金额依赖配置单价。
5. 默认 chart 假定 `tidal-platform` Secret（含 `vault-token`、MinIO 凭据）由 ExternalSecret 提供；
   `secrets.create=true` 的纯开发集群需自行补齐这些 key。