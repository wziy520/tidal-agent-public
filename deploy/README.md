# deploy/ — 部署物料与可观测性资产

本目录实现 Spec 06（US-020/US-021）：Helm chart、Kustomize overlays、本地
docker compose 栈、Grafana 大盘、Prometheus 告警规则，以及压测报告输出位置。
生产上线步骤与故障预案见 `plans/specs/07-runbook.md`。

## HA/DR（E5）

- Helm values `postgresql.ha.enabled`、`backup.enabled`、`redis.ha.enabled` /
  `redis.sentinel.enabled`、`minio.erasure.enabled` 均为 additive，默认关闭；
  生产 overlay 显式开启。
- `backup.enabled` 渲染 CloudNativePG 每日/每月 `ScheduledBackup`、WAL 持续归档与
  WAL 延迟检查 CronJob；PG 使用 `synchronous_commit=remote_apply`，可选 pgBouncer
  `Pooler`。
- `scripts/dr_drill.sh` 编排“快照 → 恢复 → 校验 → smoke → 报告”（默认 dry-run），
  记录 RTO/RPO 证据；`scripts/restore/` 提供 PG/MinIO 独立恢复脚本。
- HA/DR 告警规则在 `deploy/prometheus/rules/tidal-ha.yaml`，由 `promtool test rules`
  驱动单测；HA/DR 大盘为 `sovereignty.json`、`dr.json`、`cost.json`。

## 目录

```text
deploy/
├── helm/tidal-agent/        # 平台唯一 chart：7 Deployment + 调度 CR + RBAC/探针/网络策略
├── kustomize/               # base + addons + overlays/{dev,staging,prod}
├── compose/                 # 12 服务本地栈 + Dockerfile + .env.example
├── grafana/dashboards/      # 集群推理 / 潮汐调度 / 租户 三张大盘 JSON
├── prometheus/              # recording/alert rules、ServiceMonitor、Alertmanager
└── tests/                   # pytest：渲染、schema、compose、大盘、规则、loadgen、bootstrap
```

## 快速校验（无集群）

```bash
# 仓库根目录；使用 platform 虚拟环境
HELM_BIN=/path/to/helm PYTHONPATH=platform platform/.venv/bin/python -m pytest deploy/tests -q

helm lint deploy/helm/tidal-agent
helm template tidal-agent deploy/helm/tidal-agent -n tidal-system >/tmp/rendered.yaml
kubectl kustomize deploy/kustomize/overlays/prod >/tmp/prod.yaml
docker compose -f deploy/compose/docker-compose.yml config --format json >/dev/null
```

`HELM_BIN` 用于指定 helm 可执行文件（CI 必须安装 helm >= 3.14）。
开发机未安装 helm 时，Kustomize 与 compose 校验仍可离线完成；
但 **Helm 渲染/`helm lint` 必须在有 helm 二进制的环境执行**，否则
`deploy/tests/test_helm_*.py` 会显式失败（不是静默跳过）。
`values.schema.json` 由 Helm (gojsonschema) 与 Python jsonschema 双重校验，
拒绝 `latest`、缺失 resources、生产关闭 TLS/NetworkPolicy/ServiceMonitor、
PriorityClass 偏离 01a §10 等危险配置。

## Helm chart 约定

- 镜像由 `global.imageRegistry + images.<svc>.repository:tag` 组成；生产建议
  在 `images.*.digest` 填 `sha256:...` 锁定 digest。
- Secret 默认不渲染：`tidal-platform`（pg-dsn/redis-url/s3-endpoint/
  dev-auth-secret/dev-credential-key/model-api-key）必须由
  ExternalSecret/SealedSecret 预先创建；`secrets.create=true` 仅限一次性 dev 集群。
- Kueue / Koordinator 控制器是**独立 Helm release**；本 chart 只创建
  ClusterQueue `tidal-cq`、LocalQueue `tidal-lq`、ResourceFlavor 与
  `slo-controller-config` ConfigMap，开关见 `kueue.enabled` /
  `koordinator.enabled`。
- `PriorityClass` 四档：training=1000000、inference=500000、
  tidal-agent=100、tidal-agent-spot=50（Never）；训练最高优先级（D-013）。
- `modelGateway.endpoints` 含占位端点 `deepseek-v4.1-flash-1017`
  （以及 weight=0 的 canary），渲染为 `tidal-model-endpoints` ConfigMap。
- `helm test` 的 connection Pod 逐个探测 `/healthz`（console 用 `/`）。
- `migration.enabled` 默认开启（pre-install/pre-upgrade hook，backoffLimit=0）；
  `platform/alembic.ini` 与迁移目录已就绪，`alembic heads` 为单一 head
  `0008_worm_approvals`（迭代 3 实测）。
- runner 主进程（informer + reconciler）已装配为 `services.runner.main`：
  Helm `deployment-runner.yaml` 渲染 `command: [python, -m, services.runner.main]`，
  compose 复用同一入口。

## Kustomize overlays

`base/` 使用纯 YAML（不依赖 helm inflation），因此 `kubectl kustomize` 可完全
离线渲染；`addons/` 放置 staging/prod 共享的 NetworkPolicy/PDB/
ServiceMonitor/Ingress；overlays 仅通过 strategic-merge patch 修改
replicas / env / resources / TLS，禁止复制整份 Deployment。

| 维度 | dev | staging | prod |
|---|---|---|---|
| 副本 | 1 | 2 | 2 |
| 认证 | HMAC mock（TIDAL_DEV_AUTH=true） | OIDC staging | OIDC prod + secure cookie |
| Kueue | 关闭 | 开启 | 开启 |
| watchdog | shadow=true | shadow=true | shadow=false |
| 安全/可观测 | 无 NP/PDB/SM/Ingress | 全部开启 | 全部开启 + TLS |

应用顺序：`kubectl apply -k deploy/kustomize/overlays/prod`（或 GitOps 同步）。
Helm 与 Kustomize 二选一，不要同时管理同一批对象。

## docker compose 本地栈

```bash
scripts/bootstrap.sh --dry-run          # 显示 10 步，无副作用
scripts/bootstrap.sh                    # 预检→.env→infra→bucket→migrate→seed→服务→探活
scripts/bootstrap.sh --only-infra       # 只起 pg/redis/minio/mailpit
scripts/bootstrap.sh --reset            # 唯一会删除 volume 的入口
scripts/bootstrap.sh --memory           # 镜像不可用时的 fake-first 工作流
```

- 12 个服务：pg16、redis7、minio + minio-init、mailpit、6 个控制面服务、console。
- 依赖全部用 `condition: service_healthy`；apiserver 额外等待
  `minio-init: service_completed_successfully`，且**只有 apiserver 执行迁移**。
- 模型网关以 `TIDAL_MGW_MOCK=true` 启动；MCP 网关 dev 关闭 allowlist 强制。
- Docker Hub 拉取受限时：`--memory` 会打印 memory/fake-first 指引；
  bootstrap 检测到 infra 镜像不可用会以非零退出并提示，而不是假装成功。
- `deploy/compose/.env.example` 是唯一 env 模板；bootstrap 用
  `openssl rand -hex 32` 生成 `TIDAL_DEV_AUTH_SECRET`。

## 万级压测 loadgen

```bash
cd scripts
PYTHONPATH=.:../platform ../platform/.venv/bin/python -m loadgen.cli \
  --mode fake --scenario 10k-steady --seed 42 --report-dir reports
```

- fake 模式：虚拟时钟 + FakeJobLauncher（实现 01a §6 JobLauncher 协议），
  不创建 Pod，可复现 10k 排队 + 1k 运行、1.7/s 注入、5.1/s 爆发、抢占恢复。
- real 模式：HTTP 提交到 apiserver，`--context` 含 `prod` 时必须 `--allow-prod`；
  提交后由 collector/Prometheus 对账，清理 `tidal.io/loadgen=true` 资源。
- 报告输出 `reports/loadgen-<scenario>-<timestamp>.md|json`，含 PASS/FAIL、
  调度延迟 p95/p99、丢失/重复任务、抢占恢复率、控制面五问与复现命令。
- 单测（域逻辑 + 加速 soak）在 `deploy/tests/test_loadgen_*.py`；
  10k soak 标记 `slow`。

## 可观测性

- `deploy/grafana/dashboards/*.json`：三张盘可直接导入 Grafana 9+；
  共享变量 cluster/tenant/window，禁止 task_id/pod_name/trace_id 等高基数 label。
- `deploy/prometheus/rules/`：SLO 红线、headroom、队列、抢占、滥用、平台
  六组规则；`rules/tidal-recording.yaml` 先聚合再告警。
- `deploy/prometheus/servicemonitors/`：7 个 ServiceMonitor（6 服务 + console）。
- `deploy/prometheus/alertmanager/alertmanager-config.yaml`：P0/P1/P2 路由与
  HeadroomStale→HeadroomLow、节点→Pod、集群级→下游等抑制规则。
- 应用命令（runbook Phase 5）：
  `kubectl apply -f deploy/prometheus/rules/`、
  `kubectl apply -f deploy/prometheus/servicemonitors/`。
- 若 CI 安装了 `promtool`，`deploy/tests/test_prometheus.py` 会额外执行
  `promtool check rules`；未安装时明确 skip。

## 已知遗留

1. `platform/` 尚无 Alembic 迁移目录，migration Job 与 bootstrap 步骤会跳过/提示。
2. runner 完整进程装配未完成，compose 仅暴露 health/metrics。
3. Helm 二进制未随仓库分发；CI 需安装 helm >= 3.14（`HELM_BIN`）。
4. ServiceMonitor 依赖 Prometheus Operator/VictoriaMetrics CRD；裸装 Prometheus
   需改用 `deploy/prometheus/servicemonitors/` 的等价 scrape config。

## P2 增量物料（生产集群执行）

- **镜像准入 webhook**：`helm ... --set admissionWebhook.enabled=true` 或
  `kubectl apply -k deploy/kustomize/addons/admissionwebhook`；服务代码
  `platform/services/admissionwebhook/`，依赖 Harbor robot secret、cosign 公钥与
  cert-manager。安装/验证/回滚见 runbook §12.1。
- **CNPG operator HA**：`deploy/kustomize/addons/cnpg/`（3 实例同步复制 + Pooler +
  WAL/PITR）与 `operator-values.yaml`；operator 用独立 Helm release 安装，
  failover/PITR 演练见 `scripts/dr/cnpg_operator_drill.sh` 与 runbook §12.2。
- **10k 生产压测**：`deploy/kustomize/loadtest/`（kubeadm 控制面调优 + 专用
  Kueue 队列）与 `scripts/production_10k_loadtest.sh`；本机禁止执行，生产步骤
  与诚实边界见 runbook §12.3 与 `plans/reviews/p2-completion.md`。