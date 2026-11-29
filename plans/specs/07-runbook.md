# TidalAgent 上线 Runbook（Spec 06 §7）

> 版本：v1.0 ｜ 日期：2026-11-22 ｜ 绑定：`06-deployment-observability.md`、`01a-domain-contract.md`
> 适用：US-021 部署物料 / US-020 万级压测。所有命令默认在仓库根目录执行。

## 0. 工具与前置条件

```bash
kubectl version --client      # >= 1.29
helm version --short          # >= 3.14；本仓库不内置二进制
kubectl auth can-i create clusterrole
kubectl get storageclass      # local-nvme 必须存在
kubectl get nodes -l tidal.io/agent-allowed=true
```

**Helm 渲染需二进制。** 开发机若未安装 helm，可使用临时下载验证：

```bash
curl -fsSL --max-time 60 -o /tmp/helm.tar.gz \
  https://get.helm.sh/helm-v3.16.0-$(uname -s | tr '[:upper:]' '[:lower:]')-amd64.tar.gz
tar -C /tmp -xzf /tmp/helm.tar.gz
export HELM_BIN=/tmp/linux-amd64/helm   # macOS 为 /tmp/darwin-amd64/helm
```

无 helm 时仍可离线校验 overlay：

```bash
kubectl kustomize deploy/kustomize/overlays/prod >/tmp/prod.yaml
docker compose -f deploy/compose/docker-compose.yml config --format json >/dev/null
PYTHONPATH=platform platform/.venv/bin/python -m pytest deploy/tests -q
```

CI 必须安装 helm；`deploy/tests/test_helm_*.py` 在缺少 helm 时会显式失败而不是跳过。
`promtool` 若可用，会额外执行 `promtool check rules deploy/prometheus/rules/*.yaml`。

---

## 1. 安装顺序（CRD → Koordinator → Kueue → 平台 → 租户 provisioning）

### Phase 0 预检

- 集群版本 ≥1.29；etcd 使用本地 NVMe；GPU 节点已装 `runsc`（gVisor）、DCGM、koordlet 前置依赖。
- 核对节点标签：`tidal.io/agent-allowed=true`、`tidal.io/gpu-pool=inference`、机架拓扑标签。
- 网络：控制面节点可访问 PG/Redis/MinIO 与 kube-apiserver；GPU 节点可访问 model/mcp gateway。
- 确认 `values.yaml` 中 `global.environment=prod`、TLS/NetworkPolicy/ServiceMonitor 开启；
  `values.schema.json` 会在 helm 阶段强制校验。

### Phase 1 平台基础对象

```bash
helm template tidal-agent deploy/helm/tidal-agent -n tidal-system \
  --show-only templates/priorityclass.yaml | kubectl apply -f -
helm template tidal-agent deploy/helm/tidal-agent -n tidal-system \
  --show-only templates/runtimeclass-gvisor.yaml | kubectl apply -f -
kubectl get runtimeclass gvisor
kubectl get priorityclass inference training tidal-agent tidal-agent-spot
```

契约值必须为 `training=1000000`、`inference=500000`、`tidal-agent=100`、
`tidal-agent-spot=50`（Never）；任何偏离视为阻断发布（D-013 训练最高）。

### Phase 2 Koordinator（先于 Kueue，确保 BE 压制就绪）

```bash
helm repo add koordinator https://koordinator-sh.github.io/charts
helm upgrade --install koordinator koordinator/koordinator \
  -n koordinator-system --create-namespace \
  -f deploy/helm/values-koordinator.yaml --wait --timeout 10m
kubectl -n koordinator-system get pods
kubectl get daemonset -n koordinator-system koordlet -o wide   # 每个 GPU 节点 Ready
helm template tidal-agent deploy/helm/tidal-agent -n tidal-system \
  --show-only templates/koordinator-slo-config.yaml | kubectl apply -f -
# 验证 cpuSuppressThresholdPercent（建议 78，区间 75-80）
kubectl -n koordinator-system get configmap slo-controller-config -o yaml
```

压制方式是 **cpuset 减核**而非 cpu.max 限流；若推理 TPOT p99 劣化 >10%，
优先降 `density_cap_per_node`（48→40）或下调 `cpuSuppressThresholdPercent`，
不要加节点。

### Phase 3 Kueue（控制器 + CRD + 队列）

```bash
helm upgrade --install kueue oci://registry.k8s.io/kueue/charts/kueue \
  -n kueue-system --create-namespace --wait --timeout 10m
kubectl get crd | grep kueue.x-k8s.io
helm template tidal-agent deploy/helm/tidal-agent -n tidal-system \
  --show-only templates/clusterqueue.yaml | kubectl apply -f -
helm template tidal-agent deploy/helm/tidal-agent -n tidal-system \
  --show-only templates/localqueue-system.yaml | kubectl apply -f -
kubectl get clusterqueue tidal-cq -o yaml   # stopPolicy=HoldAndDrain（初始关闭）
```

### Phase 4 平台（Secret → 迁移 → Helm）

```bash
# 4.1 密钥必须由 ExternalSecret/SealedSecret 创建，禁止明文入库
kubectl -n tidal-system get secret tidal-platform
# 4.2 数据库迁移（失败即停；当前 platform 需先补齐 alembic.ini）
helm template tidal-agent deploy/helm/tidal-agent -n tidal-system \
  -f deploy/kustomize/overlays/prod/values.yaml \
  --show-only templates/migration-job.yaml | kubectl apply -f -
kubectl -n tidal-system wait job/tidal-migrate --for=condition=complete --timeout=10m
# 4.3 平台安装（release 名固定 tidal-agent，禁止 --force）
helm upgrade --install tidal-agent deploy/helm/tidal-agent \
  -n tidal-system --create-namespace \
  -f deploy/kustomize/overlays/prod/values.yaml \
  --wait --timeout 15m
helm test tidal-agent -n tidal-system
```

Kustomize 路径等价（二选一）：`kubectl apply -k deploy/kustomize/overlays/prod`。

### Phase 5 可观测

```bash
kubectl apply -f deploy/prometheus/servicemonitors/
kubectl apply -f deploy/prometheus/rules/
kubectl apply -f deploy/prometheus/recording-rules.yaml
kubectl apply -f deploy/prometheus/alertmanager/alertmanager-config.yaml
# Grafana 导入 deploy/grafana/dashboards/*.json（或 ConfigMap 挂载）
```

验证：三张大盘有数据；Alertmanager 无 firing 噪声；窗口关闭时 QueueBacklog
被抑制；`tidal_headroom_stale=1` 时只报数据源故障，不报 HeadroomLow。

### Phase 6 租户 provisioning

```bash
scripts/provision-tenants.sh --all --dry-run     # 先看 diff
scripts/provision-tenants.sh --all --concurrency 20
kubectl get ns -l tidal.io/tenant=true | wc -l
kubectl get localqueue -A | grep tidal-lq
```

每个租户：Namespace → ResourceQuota（pods ≤ max_concurrent×2）→ LimitRange
（默认 2c/4Gi，requests=limits）→ NetworkPolicy（default-deny + gateway/S3/DNS/
runner 心跳白名单）→ SA/Role → LocalQueue 指向 `tidal-cq`。失败回滚该租户全部对象。

### Phase 7 冒烟

```bash
curl -X POST https://tidal.example.internal/api/v1/tasks \
  -H "Authorization: Bearer $DEV_TOKEN" -H "Idempotency-Key: smoke-$(date +%s)" \
  -H "Content-Type: application/json" \
  -d '{"task_type":"code_eval","title":"smoke","params":{}}'
```

验证：QUEUED→ADMITTED→RUNNING→SUCCEEDED；产物在 MinIO；事件流完整；
计费/用量有记录；`tidal_scheduler_leader` 恰有一个副本为 1。

---

## 2. 灰度策略（1% → 10% → 全量）

| 阶段 | 范围 | 时长 | 准入门槛 | 观察指标 | 回滚触发 |
|---|---|---|---|---|---|
| 内部 dogfood | 平台团队 20 人 | 1 周 | 手动邀请 | 任务成功率、P0 告警 | 任一 P0 |
| 1% 员工 | 约 100 人（uid 哈希） | 1 周 | 成功率 ≥95%、调度 p95 <10s | SLO、抢占恢复率、工单 | SLO 击穿或恢复率 <99% |
| 10% 员工 | 约 1,000 人 | 2 周 | 同上 + 推理 TPOT 劣化 <10% | 租户配额、公平性、成本 | 连续 2 天不达标 |
| 全量 | 全体 | 持续 | 前两阶段稳定 + 容量报告 PASS | 全部 | 按预案 |

灰度开关：`TIDAL_ROLLOUT_PERCENT`（apiserver 按租户白名单/百分比放量）；
watchdog 在 1%/10% 阶段 `TIDAL_WATCHDOG_SHADOW_MODE=true`（只记录不 patch CQ），
全量前 shadow 至少 7 天；Kueue `nominalQuota` 按 10% → 30% → 100% 分阶段放大。

---

## 3. 回滚步骤

1. **应用层**：`helm rollback tidal-agent <上一 revision> -n tidal-system --wait`；
   GitOps 环境 revert commit 由 ArgoCD 同步。保留当前 Pod 日志与事件。
2. **调度层**：先 patch `tidal-cq.stopPolicy: HoldAndDrain` 并设
   `nominalQuota=0` 停止新准入；等待 graceful drain（≤15 分钟）；必要时
   `kubectl delete job -l tidal.io/managed-by=tidal -A`（检查点已保存）。
3. **数据库**：只允许 expand-contract 迁移，生产禁止 `alembic downgrade`；
   必须回退时使用最近快照 + WAL 恢复到新实例，切换 DSN Secret 后滚动重启。
4. **配置**：ConfigMap/Secret 回滚触发 `checksum/config` 滚动；watchdog 阈值
   回退后保持 shadow 1 小时。
5. **数据**：产物/检查点在 MinIO 保留；被抢占任务回 QUEUED 自动恢复；
   确认无孤儿 Job/Pod。
6. **验证**：`helm test`、冒烟任务、三张大盘恢复、无重复执行。

目标 RTO ≤30 分钟，RPO ≤5 分钟（PG 流复制）；回滚期间推理 SLO 不受影响。

---

## 4. 故障预案

### A. PostgreSQL 主从切换

- 检测：`PGPrimaryDown`（`pg_up==0`）、复制延迟突增、应用连接拒绝。
- 动作：CloudNativePG/Patroni 自动 promote（目标 <60s）；旧主 fence 防
  split-brain；asyncpg 连接池自动重连；30s 未恢复则只读 + 暂停准入。
- 校验：`SELECT pg_is_in_recovery()`、alembic 版本、队列行数、审计哈希链连续；
  恢复后先跑 1 个冒烟任务。
- 预防：同步复制、跨机架副本、每日备份 + WAL 归档、季度演练。

### B. 调度器 leader 丢失

- 检测：`SchedulerLeaderLost`、Lease `tidal-scheduler-leader` 过期、周期停滞。
- 动作：standby 在 Lease TTL（15s）内接管；runner 对账补发 ADMITTED 但无 Job
  的任务；PG `FOR UPDATE SKIP LOCKED` + 状态机 CAS 拦截重复准入。
- 校验：无重复 Job、队列深度单调合理、调度延迟恢复。
- 预防：2 副本跨节点、Lease 参数化、每月 kill leader 混沌演练。

### C. watchdog 误判

- 症状：headroom 突然归零但推理指标正常；准入无故暂停；频繁抢占。
- 检测：`tidal_headroom_stale`、headroom 与资源水位法背离 >0.3、`PreemptionStorm`。
- 动作：切 `TIDAL_WATCHDOG_SHADOW_MODE=true`（只记录）；手动 force_open；
  回退阈值 ConfigMap；核对 Prometheus 数据源与 recording rules。
- 防误判：stale 时 fail-closed 但不抢占；`stop_streak=2`；最小驻留 10 分钟；
  每分钟抢占上限；SLO 裕量法与资源水位法取 min；上线前 shadow 7 天。

### D. 其他高频故障

| 故障 | 处理 |
|---|---|
| etcd fsync p99 >10ms | 降准入批量（500/5s→300/3s）、检查 NVMe、暂停非关键写入、窗口内禁止备份 |
| apiserver 429/超时 | 检查 APF FlowSchema 是否覆盖 runner/kueue/controller-manager；先降速再考虑提限 |
| Kueue webhook 不可用 | 准入 fail-closed；scheduler 暂停；恢复后对账 Workload |
| gVisor runsc 启动失败 | 节点打 `tidal.io/agent-allowed=false` 并 drain Agent；任务 FAILED 可重试；不降级 runc |
| MinIO 不可用 | 暂停新准入；运行中任务下一步边界 checkpoint 失败则保留日志；恢复后重试上传 |
| Redis 不可用 | 限流降级为本地令牌桶（保守值）；缓存穿透保护；队列主链路不受影响 |
| 模型端点故障 | model-gateway 路由备用端点；无备用则任务可重试失败，不空转烧 CPU |

---

## 5. 资源预算

### 5.1 控制面 request

| 组件 | 副本 | CPU request | 内存 request |
|---|---:|---:|---:|
| apiserver | 2 | 1.0 | 2 GiB |
| scheduler | 2 | 1.0 | 1 GiB |
| runner | 2 | 1.0 | 2 GiB |
| watchdog | 2 | 0.5 | 1 GiB |
| model-gateway | 2 | 2.0 | 4 GiB |
| mcp-gateway | 2 | 1.0 | 2 GiB |
| console | 2 | 0.2 | 0.25 GiB |
| ingress-nginx | 2 | 1.0 | 1 GiB |
| kueue-controller-manager | 2 | 1.0 | 1 GiB |
| koordinator-controller-manager | 2 | 1.0 | 1 GiB |
| PostgreSQL 主+备 | 2 | 8.0 | 32 GiB |
| Redis | 3 | 3.0 | 6 GiB |
| MinIO | 4 | 4.0 | 16 GiB |
| VictoriaMetrics | 2 | 4.0 | 16 GiB |
| Grafana / Loki / Alertmanager | 1/2/2 | 2.7 | 5.5 GiB |
| **合计 request** | | **≈31.4 CPU** | **≈90.75 GiB** |

节点池建议：6 × 16c/64Gi（request 利用率约 33%/24%，可承受单节点故障）；
或 3 × 32c/128Gi。存储另计：PG 2×500Gi NVMe、Redis 3×20Gi、MinIO 4×1TiB。

### 5.2 数据面单节点（H800 256c/2TiB，D-018）

| 项 | CPU | 内存 |
|---|---:|---:|
| 推理 Pod 实际 p95 | 48 | 400 GiB |
| system/kube-reserved | 6 | 12 GiB |
| DaemonSet（koordlet/DCGM/node-exporter/CNI/日志） | 0.45 | 0.82 GiB |
| Agent Pod request（96 × 2c/4Gi） | 192 | 384 GiB |
| **合计** | **246.45 / 256** | **796.82 / 2048** |

request 口径 CPU 96.3%、内存 38.9%；Agent 实际使用约 15-25%。`density_cap_per_node=96`
与 `cpuSuppressThresholdPercent=78` 是保护推理尾延迟的显式取舍；干扰超标时先降
density（48→40），再考虑节点扩容。

---

## 6. etcd / apiserver / kubelet 调优

| 组件 | 参数 | 建议值 |
|---|---|---|
| etcd | `--quota-backend-bytes` | 8 GiB（默认 2 GiB 在 10k Job 下易 alarm） |
| etcd | `--auto-compaction-retention` | 1h |
| etcd | `--snapshot-count` | 10000 |
| etcd | `--heartbeat-interval` / `--election-timeout` | 100ms / 1000ms |
| apiserver | `--max-requests-inflight` | 3000 |
| apiserver | `--max-mutating-requests-inflight` | 1000（峰值写 600-900，留 30%） |
| apiserver | `--watch-cache-sizes` | `pods#5000,jobs#2000` |
| apiserver | `--event-ttl` | 1h |
| controller-manager | `--concurrent-job-syncs` | 50（默认 5 是万级 Job 滞后首因） |
| controller-manager | `--terminated-pod-gc-threshold` | 5000 |
| kube-scheduler | `--kube-api-qps` / `--kube-api-burst` | 200 / 400 |
| kubelet | `--max-pods` | 110（业务密度 96 + DaemonSet 余量） |
| kubelet | `--node-status-update-frequency` | 30s |
| kubelet | `--system-reserved` / `--kube-reserved` | `cpu=4,memory=8Gi` / `cpu=2,memory=4Gi` |
| kubelet | `--eviction-hard` | `memory.available<5%,nodefs.available<10%` |

APF FlowSchema 必须为 `tidal-runner`、`tidal-scheduler`、`kueue-controller`、
`kube-controller-manager`、`kube-scheduler`、`tidal-ops` 建独立流；监控
`apiserver_flowcontrol_rejected_requests_total`。

---

## 7. 真实集群必跑清单（发布门禁）

> 以下步骤无法在无集群 CI 中替代，必须在上线前于预发集群完整执行并留档。

### 7.1 PG 集成测试

- [ ] 用真实 PostgreSQL 16 跑 `platform/tests/integration`（PG 集成）：迁移、队列
      `FOR UPDATE SKIP LOCKED`、乐观锁、审计哈希链、用量聚合。
- [ ] 10k 行队列下 `dequeue_batch(500)` p95 与慢查询检查；连接池 <80%。
- [ ] 主备切换演练：promote 后应用自动重连，队列行数与审计链连续。

### 7.2 K8s e2e 测试

- [ ] 租户 provisioning 幂等：命名空间/配额/LimitRange/NetworkPolicy/SA/LocalQueue。
- [ ] runner 渲染 Job：名称 `tidal-<task_id[:8]>`、ttl=3600、backoffLimit=0、
      activeDeadlineSeconds=2×est、gVisor runtimeClass、Guaranteed QoS、密度 ≤96。
- [ ] 抢占链路：PriorityClass 抢占 → checkpoint → PREEMPTED → QUEUED → 恢复，
      恢复率 ≥99%、恢复 p95 <120s。
- [ ] Kueue `stopPolicy=HoldAndDrain` 窗口关闭：停止准入、排水运行中任务、
      重新开窗后恢复；LocalQueue 指向 `tidal-cq`。
- [ ] NetworkPolicy：租户 ns default-deny；仅 DNS/model-gateway/mcp-gateway/
      MinIO/runner 心跳可达；无 0.0.0.0/0 出站。
- [ ] `helm test` + 冒烟任务 + 三张大盘有数据；`promtool check rules` 通过。
- [ ] loadgen real 模式（`--context` 非 prod + `--allow-prod` 演练）：
      `tidal-loadgen` ns/LocalQueue、`tidal.io/loadgen=true` label、结束后零残留。

### 7.3 容量报告五问（research/02 §2.8.3）

1. apiserver 100 Pod/s 的 p99？
2. Job 状态回写 p95？
3. BE 压制后 TPOT 劣化？
4. etcd fsync p99？
5. Kueue 准入 p99？

任一一票否决项（丢任务、重复执行、调度 p95 ≥10s、恢复率 <99%、控制面 5xx >1%）
即判 FAIL；报告输出到 `reports/loadgen-<scenario>-<timestamp>.md|json`。

---

## 8. 日常运维命令

```bash
# 强制开窗 10 分钟（仅测试租户）
curl -X POST https://tidal.example.internal/api/v1/admin/tidal/override \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -d '{"mode":"force_open","ttl_min":10}'

# 手动暂停准入（保留运行中任务）
kubectl patch clusterqueue tidal-cq --type merge \
  -p '{"spec":{"stopPolicy":"HoldAndDrain"}}'

# 恢复准入
kubectl patch clusterqueue tidal-cq --type merge -p '{"spec":{"stopPolicy":"None"}}'

# 检查 leader / headroom / 队列
curl -s localhost:8001/metrics | grep -E 'tidal_(scheduler_leader|headroom|queue_depth)'
```

## 9. 已知遗留与后续

1. `platform/` 缺少 Alembic 迁移目录：Phase 4 的迁移 Job 需在迁移落地后启用。
2. runner 完整进程装配（informer/reconciler）待补；当前 compose 仅 health 面。
3. helm 二进制不随仓库分发；CI/发布机必须预装（`HELM_BIN`）。
4. VictoriaMetrics 与 Prometheus Operator CRD 需在 Phase 5 前就绪。
5. 本 runbook 的 Helm 渲染/`promtool` 校验需在带 helm/promtool 的 CI 完整跑一次；
   无 helm 环境仅能完成 `kubectl kustomize` + values schema + compose 校验。

---

## 10. HA/DR 与可观测运维（E5 additive）

> 本章为 E5 增量章节；不改变 §1–§9 的既有步骤与契约。默认 Helm values 保持单副本/
> 关闭 HA 数据面渲染，生产 overlay 显式开启 `postgresql.ha.enabled`、`backup.enabled`、
> `redis.ha.enabled`、`minio.erasure.enabled`。

### 10.1 控制面韧性

- 所有控制面 Deployment 默认 2 副本、`PodDisruptionBudget minAvailable=1`、按
  `kubernetes.io/hostname` 与 `topology.kubernetes.io/zone` 打散；关键服务 required
  anti-affinity。单节点 drain 时 PDB 阻止同时驱逐双副本。
- `priorityClassName: tidal-control-plane`（200）高于 Agent（100），低于 inference/training；
  抢占时先牺牲 Agent 任务。
- `terminationGracePeriodSeconds=60`、`preStop sleep 5` 先摘流量再退出；`startupProbe`
  防慢启动被误杀；依赖未就绪时通过可选 `readinessGates` 等待 PG/Redis/K8s/策略 bundle。
- leader 选举沿用 `scheduler/leader.py` + `fence.py`：Redis lease + fence + PG CAS。
  kill leader 后 standby 在 Lease TTL（15s）内接管；`kubectl delete pod` 验证无重复 Job。
- Kueue/Koordinator 不可用时：停止新准入、保留运行中任务、告警；不得绕过窗口/配额。

```bash
# 单节点 drain 演练（预发）
kubectl drain <node> --ignore-daemonsets --delete-emptydir-data --timeout=300s
kubectl get pdb -n tidal-system
kubectl get pod -n tidal-system -o wide | grep -E 'tidal-(apiserver|scheduler|runner|watchdog)'
kubectl rollout status deploy/tidal-apiserver -n tidal-system
```

### 10.2 PostgreSQL HA（CloudNativePG）

- `postgresql.ha.enabled=true` 渲染 CNPG `Cluster/tidal-pg` 3 实例：
  `synchronous_commit=remote_apply`、`minSyncReplicas=1`、跨机架存储；
  `postgresql.ha.pooler.enabled=true` 渲染 pgBouncer `Pooler`（transaction 模式）。
- 主库故障自动 failover；应用按指数退避重连（`TIDAL_PG_RETRY_MAX_BACKOFF_S=30`）。
  迁移 Job 单实例执行（`backoffLimit=0`），入口持有 `pg_advisory_lock('<migration-key>')`
  防止并发迁移；生产禁止 `alembic downgrade`。
- 校验复制：

```bash
kubectl exec -n tidal-system tidal-pg-1 -- psql -tAc \
  "SELECT application_name, state, sync_state, replay_lag FROM pg_stat_replication;"
kubectl get cluster tidal-pg -n tidal-system -o jsonpath='{.status.phase}'
kubectl get pods -n tidal-system -l cnpg.io/cluster=tidal-pg
```

### 10.3 备份、WAL 归档与 PITR

- `backup.enabled=true` 渲染每日 `ScheduledBackup/tidal-pg-daily`（`0 2 * * *`）与每月首个
  `ScheduledBackup/tidal-pg-monthly`（`0 3 1 * *`）；CNPG `barmanObjectStore` 持续归档 WAL，
  `AES256` 加密、`retentionPolicy=30d`，每月全备保留 90 天（annotation
  `tidal.io/retention-days`）。
- `wal-archive.yaml` 每 5 分钟检查 `pg_stat_archiver`，延迟 >900s 的 Job 失败并由
  `WALArchiveLag` 告警；`BackupFailed` 在最近成功备份 >26h 时触发。
- PITR：恢复到临时 namespace（默认 `tidal-dr-restore`）→ 行数/关键表/审计链校验 →
  应用 smoke → 通过后才允许生产切换；失败必须开缺陷并阻断发布。
- 相关配置：`TIDAL_BACKUP_BUCKET`、`TIDAL_BACKUP_KMS_KEY_REF`、`TIDAL_DR_RTO_MINUTES=30`、
  `TIDAL_DR_RPO_MINUTES=5`、`TIDAL_ALERT_RUNBOOK_BASE_URL`。

```bash
# 查看备份与 WAL 状态
kubectl get scheduledbackup -n tidal-system
kubectl get backup -n tidal-system
kubectl exec -n tidal-system tidal-pg-1 -- psql -tAc \
  "SELECT last_archived_time, last_failed_time, archived_count, failed_count FROM pg_stat_archiver;"
```

### 10.4 DR 演练（季度，证据归档）

```bash
# 干跑：验证计划、RTO/RPO 预算与报告生成
scripts/dr_drill.sh --dry-run \
  --restore-namespace tidal-dr-restore \
  --backup-bucket tidal-backup \
  --observed-rto-seconds 1200 \
  --observed-rpo-seconds 120 \
  --evidence-dir reports/dr

# 预发实操：恢复备份到临时 namespace 并 smoke
scripts/dr_drill.sh --execute \
  --restore-namespace tidal-dr-restore \
  --backup-bucket tidal-backup \
  --pg-dsn "$TIDAL_DR_PG_DSN" \
  --backup-age-seconds 120 \
  --smoke-url http://tidal-apiserver.tidal-dr-restore.svc:8000/readyz \
  --evidence-dir reports/dr
# 可单独执行恢复
python3 scripts/restore/restore_pg.py --backup-path s3://tidal-backup/pg/latest \
  --target-namespace tidal-dr-restore --pg-dsn "$TIDAL_DR_PG_DSN"
python3 scripts/restore/restore_minio.py --source s3://tidal-backup \
  --target s3://tidal-dr-restore --endpoint "$TIDAL_S3_ENDPOINT"
```

判定：RTO ≤30 分钟、RPO ≤5 分钟；恢复校验（行数、`alembic_version`、审计哈希链）与
smoke 全部通过才记 PASS。报告 JSON/Markdown 写入 `reports/dr/` 并归档到
`tidal-dr-evidence` 桶；演练失败必须开缺陷并阻断本轮发布。每季度首个工作日执行，
证据随发布评审归档。

### 10.5 Redis / MinIO HA

- `redis.ha.enabled=true`：3 节点 StatefulSet，AOF `appendfsync everysec`；
  `redis.sentinel.enabled=true` 同 Pod 部署 Sentinel（quorum 2，failover 60s）。
  切换期间预算/限流 fail-closed，恢复后 half-open，不得放行超预算请求。
- `minio.erasure.enabled=true`：4 节点 × 4 盘纠删码；init Job 开启版本化，并为
  `tidal-audit` 桶启用 Object Lock（GOVERNANCE 90d）。单节点故障数据仍可读；
  审计桶与产物桶分离、密钥分离。

```bash
kubectl exec -n tidal-system tidal-redis-0 -- redis-cli INFO persistence | grep aof
kubectl exec -n tidal-system tidal-redis-0 -- redis-cli -p 26379 sentinel masters
kubectl get pod -n tidal-system -l app.kubernetes.io/name=tidal-minio
```

### 10.6 告警与值班（12 条 HA/DR 告警）

| 告警 | 级别 | 触发 | 处置锚点 |
|---|---|---|---|
| `RunnerNotReady` | P0 | runner 就绪副本 <1 持续 2m | #runner-not-ready |
| `PolicyBundleStale` | P1 | bundle >24h 或验签失败 | #policy-bundle-stale |
| `PolicyDenySpike` | P1 | 硬拒绝 5m 速率 >1/s | #policy-deny-spike |
| `BudgetUnavailable` | P1 | 预算不可用 >1m | #budget-unavailable |
| `LeaseExpirySurge` | P2 | 10m 吊销/过期 >10 | #lease-expiry-surge |
| `AuditAnchorFailed` | P0 | 锚定失败或锚点 >26h | #audit-anchor-failed |
| `ChangesetPartialStuck` | P2 | partial >24h 未收敛 | #changeset-partial-stuck |
| `BackupFailed` | P0 | 最近成功备份 >26h | #backup-failed |
| `WALArchiveLag` | P1 | 归档延迟 >15m | #wal-archive-lag |
| `PGReplicationLag` | P1 | 复制延迟 >30s | #pg-replication-lag |
| `RedisFailover` | P1 | Sentinel 主备切换 | #redis-failover |
| `EgressDeniedSpike` | P1 | egress 拒绝 >10/s | #egress-denied-spike |
| `CertificateExpiry` | P2 | 证书 <30 天 | #certificate-expiry |
| `AlertDeliveryFailing` | P1 | 告警投递失败 | #alert-delivery-failing |

路由：P0 电话 + IM（5 分钟响应），P1 IM + 工单（30 分钟），P2 工单（1 工作日）；
DR/数据服务告警即使为 P2 也强制路由到 on-call。抑制：`PGPrimaryDown` 抑制
`PGReplicationLag`/`WALArchiveLag`，`BackupFailed` 抑制 `WALArchiveLag`，
`RedisFailover` 抑制 `RedisDown`，维护窗口抑制全部 HA/DR 告警；窗口关闭时队列类告警
继续抑制。值班表按周轮换（平台 SRE 主 + 数据面备份），交接需确认前一班未闭环的
P0/P1 与演练计划。

### 10.7 HA/DR 发布门禁清单

- [ ] `helm template` 渲染 3 副本 PG、PDB/反亲和/topologySpread、备份与 WAL 对象。
- [ ] `promtool check rules deploy/prometheus/rules/*.yaml` 与全部 promtool 单测通过。
- [ ] 预发 kill PG primary：自动 failover、应用重连、RTO/RPO 实测记录。
- [ ] 预发 drain 控制面节点：PDB 阻止双副本同时驱逐，leader 重新选举且无重复调度。
- [ ] 备份恢复演练 PASS，报告归档 `reports/dr/` 与 `tidal-dr-evidence`。
- [ ] 新大盘 sovereignty/dr/cost 无空 panel；12 条告警可触发、可路由、带 runbook。
## 11. 150 工作流生产部署与运行（迭代 9 闭合）

> 设计见 `plans/adr/ADR-016-final-closure.md`。执行宿主是**沙箱 Job**（agent-runtime），
> runner 只做路由与 gVisor 信任分类；两者共用同一 `WorkflowRegistry` catalogue。
> 迭代 9 的目录为 **150 个 YAML**：135 条故事定义 + 14 条周期订阅定义 + `code_review` 楔子。

### 11.1 镜像与打包前置

- `agent-runtime` wheel 必须包含 `domain_handlers/` 与 `workflows/{mfg,rnd}/*.yaml`。
  `pyproject.toml` 声明 `packages = ["tidal_runtime", "domain_handlers"]` 与
  `force-include "workflows" -> "tidal_runtime/workflows"`；镜像额外安装 `pyyaml`、`jsonschema`。
- 构建期断言按**递归**统计（wheel 保留 `mfg/`、`rnd/` 子目录：根层 15 + 域内 135 = 150）。
  必须实跑镜像构建，不能只做文本断言：

```bash
# 基础镜像默认经 DaoCloud 镜像源（--build-arg BASE_IMAGE=python:3.13-slim 可切官方源）
docker build -f agent-runtime/Dockerfile -t tidal-agent-runtime:verify .
# 构建日志必须出现：workflow definitions packaged: 150
docker run --rm --entrypoint python tidal-agent-runtime:verify -c \
  "import pathlib,tidal_runtime; root=pathlib.Path(tidal_runtime.__file__).parent/'workflows'; print(len(list(root.rglob('*.yaml'))))"
```

- 运行镜像自检（构建后、发布前）：

```bash
python - <<'PY'
from tidal_runtime.workflow_host import build_workflow_host
host = build_workflow_host()
assert len(host) == 150, len(host)
print("workflows:", len(host), "handlers:", len(host.handlers))
PY
```

- runner 控制面镜像若要执行 **workflow-aware 信任分类**，需同时安装 agent-runtime workflow host。
  未安装时并不放行：显式声明 workflow 的任务被判为 `untrusted`（强制 gVisor），仅 legacy 任务可运行。

### 11.2 环境变量

| 变量 | 默认 | 作用 |
|---|---|---|
| `TIDAL_WORKFLOW_ENABLED` | `true` | Job 内是否优先走工作流引擎；`false` 回退 legacy handler（紧急回滚开关） |
| `TIDAL_WORKFLOW_ROOT` | 空（打包目录） | 挂载目录覆盖内置 150 定义（气隙/自定义发布） |
| `TIDAL_DATA_QUERY_URL` / `TIDAL_FILE_SYNC_URL` | 空 | `data_query` / `file_sync` 步骤的 HTTP 适配器 |
| `TIDAL_NOTIFY_URL` | 空 | `notify` 步骤调用 notifier `/internal/v1/notify` |
| `TIDAL_NOTIFY_SERVICE_TOKEN` | 空（用任务令牌） | notifier 内部 API 服务凭据；未配置时 notify 步骤降级为 `delivered=false` |
| `TIDAL_AUDIT_ENABLED` | `true` | 沙箱步骤/命令审计回传 runner（失败不影响任务） |
| `TIDAL_AUDIT_ENDPOINT` | 空（复用 `TIDAL_ARTIFACT_ENDPOINT`） | runner 内部审计入口基地址 |
| `TIDAL_APPROVAL_STORE_PATH` | 空（内存） | **仅开发态**文件审批存储；生产走 runner 中继的 PG 审批表 |
| `TIDAL_APPROVAL_SECRET` | 空 | 审批令牌 HMAC 签名密钥（L4 双人审批必需） |
| `TIDAL_RUNNER_WORKFLOW_ROOT` | 空 | runner 侧 catalogue 目录（与 Job 相同定义） |
| `TIDAL_SUBSCRIPTION_TICK_S` | Helm `30` | apiserver 进程内周期订阅 ticker；`0` 关闭（改为人工触发） |

### 11.3 提交流程与验证

```bash
# 1) 提交一个工作流任务（workflow_id 是提交 payload 的顶层字段，不是 params 字段）
#    POST /api/v1/tasks  {"workflow_id":"US-301", "params": {...params_schema 字段}}
# 2) 观察 Job 退出码：0=成功；75=抢占/审批挂起（可续跑）；1=致命；2=可重试
kubectl get job -n <tenant-ns> -l tidal.io/task-id=<task-id> \
  -o jsonpath='{.items[0].status.conditions[0].type}'

# 3) 检查点（exit 75 恢复依据）
aws --endpoint-url "$TIDAL_S3_ENDPOINT" s3 ls \
  "s3://$TIDAL_ARTIFACT_BUCKET/<tenant>/<task>/checkpoints/workflow/"

# 4) 真实引擎回归（发布门禁）
cd platform && PYTHONPATH=.:../agent-runtime .venv/bin/python -m pytest \
  tests/integration/test_workflow_production_e2e.py -p no:warnings -q
PYTHONPATH=.:../agent-runtime .venv/bin/python -m pytest \
  ../agent-runtime/tests/test_workflow_host.py -p no:warnings -q
```

判定：`build_workflow_host()` 返回 150；US-301/US-401 生产 e2e 全绿；审批挂起任务重排后从
`checkpoint-latest.json` 续跑且不重复已完成步骤；显式 workflow 任务在无 catalogue 的 runner 上
Job 仍带 `runtimeClassName: gvisor`。

**订阅自动调度**：Helm 默认 `subscription.tickSeconds=30`，apiserver 每 30 秒调用
`trigger_due()`，按订阅 cron/时区以 CAS 领取到期行并提交任务；审计动作
`subscription.triggered`。`0` 关闭 ticker 后仍可用
`POST /internal/v1/subscriptions/trigger-due`（需服务令牌）做外部 CronJob 触发。

**沙箱审计**：Job 内 `WorkflowEngine` 与 `code_run` 通过 `POST /internal/v1/tasks/{id}/audit`
（任务令牌 + 租户绑定，单条 ≤16 KiB）回传 `workflow.step.*` 与
`sandbox.code_run.{started,completed,rejected}` 事件；runner 写入共享哈希链审计表，可用
`GET /api/v1/audit` 查询。审计通道故障只告警，不改变任务结果。

**审批并发**：`POST /approve` 使用乐观锁（`approved_by/state/args_hash` 为版本令牌）重试；
PG `upsert` 在 `SELECT ... FOR UPDATE` 下合并同代签名，sandbox 重派不会覆盖另一审批人的签署。

### 11.4 真实 PG 集成门禁（发布前必跑）

```bash
cd platform && TIDAL_TEST_PG_DSN='postgresql+asyncpg://postgres:tidal@<pg-host>:55432/tidal' \
  .venv/bin/python -m pytest tests -o addopts="" -p no:warnings -q
```

要求 **0 failed**；policy 无行时返回内置策略（行版本 0），changeset 严格 CAS 在 DB 单调时钟下
可重放（见 ADR-016-2）；`test_pg_task_approval` 覆盖并发签署与重派合并。

### 11.5 回滚

1. `TIDAL_WORKFLOW_ENABLED=false`（Job 重启后 **workflow-less** 任务回退 legacy handler；
   显式 `workflow_id` 任务 **fail-closed（exit 1）**，绝不由 legacy handler 误执行——回滚期间先暂停
   工作流提交，或回退到上一版镜像）。
2. 若仅某个定义异常：`TIDAL_WORKFLOW_ROOT` 指向剔除该文件的挂载目录并滚动重启。
3. runner 侧 catalogue 故障不阻断 legacy；显式 workflow 任务保持 untrusted（gVisor），不会降级 runc。

---

## 12. P2 远期项（镜像准入 / CNPG operator 演练 / 真实 10k）

> 本章为 P2 增量：本地已验证服务代码、单测与清单渲染；**CNPG operator failover 与真实
> 10k 必须在生产/预发集群执行**，本机 16 GB 不具备执行条件（曾因多 kind + 10k 尝试过载）。
> 证据与完成状态见 `plans/reviews/p2-completion.md`。

### 12.1 Harbor 扫描 + cosign 镜像准入 webhook

**服务**：`platform/services/admissionwebhook/`（独立进程，默认端口 8443/TLS）。
对 Pod/Deployment/StatefulSet/DaemonSet/ReplicaSet/Job/CronJob（含 init/ephemeral 容器）
逐镜像执行 fail-closed 判定：

1. registry 必须在 `TIDAL_ADMISSION_ALLOWED_REGISTRIES`（支持 `*.corp.internal`）；
2. 必须 digest 固定（`require_digest=true`，拒绝 tag-only）；
3. Harbor scan overview 必须 `Success`，critical/high 不超过阈值（与 MCP Harbor 连接器
   共用 `ScanAdmissionPolicy`，阈值不会漂移）；
4. `require_signature=true` 时用 cosign **key mode**（`--insecure-ignore-tlog`）验签，
   离线公钥来自 `tidal-cosign-pub/cosign.pub`。

任一查询失败/超时/响应畸形均拒绝（AdmissionResponse `allowed=false`，HTTP 仍为 200）。
`tidal-system` 与 `kube-system/cnpg-system/cert-manager` 等命名空间被排除，避免 webhook
自身不可用时因 `failurePolicy=Fail` 形成 bootstrap 死锁；生产镜像仍由 CI 扫描/签名门禁覆盖。

**前置 Secret/CRD**：

```bash
kubectl -n tidal-system get secret tidal-harbor-robot   # key: authorization（Basic/Bearer 原始头）
kubectl -n tidal-system get secret tidal-cosign-pub     # key: cosign.pub（key-mode 公钥）
kubectl get clusterissuer,issuer -A | grep tidal-ca     # cert-manager 签发 webhook TLS
```

**安装（二选一）**：

```bash
# Helm（推荐；默认关闭，显式开启）
helm upgrade --install tidal-agent deploy/helm/tidal-agent -n tidal-system \
  --set admissionWebhook.enabled=true \
  --set admissionWebhook.registries.requireSignature=true \
  --set admissionWebhook.harbor.baseUrl=https://harbor.corp.internal \
  --set admissionWebhook.tls.mode=certManager --wait

# Kustomize addon（默认要求 cosign 验签 + cert-manager）
kubectl apply -k deploy/kustomize/addons/admissionwebhook
```

**验证**：

```bash
kubectl get validatingwebhookconfiguration tidal-image-admission -o yaml
kubectl -n tidal-system rollout status deploy/tidal-admission-webhook
kubectl -n tidal-system get certificate tidal-admission-webhook-tls
# 期望拒绝：tag-only / 未扫描 / 高危 / 未签名
kubectl -n tenant-1 run bad --image=registry.internal/tidal/app:latest
kubectl -n tenant-1 run good --image=registry.internal/tidal/app@sha256:<digest>
kubectl -n tidal-system logs deploy/tidal-admission-webhook --tail=50
```

**回滚/应急**：先 `kubectl patch validatingwebhookconfiguration tidal-image-admission
--type=json -p='[{"op":"replace","path":"/webhooks/0/failurePolicy","value":"Ignore"}]'`
（保留审计、停止阻断），修复后再恢复 `Fail`；直接删除 webhook 配置会关闭准入门禁，
必须走安全评审。监控 `tidal_admission_reviews_total{decision="deny"}`、
`tidal_admission_scan_errors_total`。

### 12.2 CNPG operator 级 failover / PITR 演练

**清单**：Helm `templates/pg-cluster.yaml` 与 `deploy/kustomize/addons/cnpg/` 均渲染：
`Cluster/tidal-pg`（3 实例、`synchronous_commit=remote_apply`、`minSyncReplicas=1`、
`failoverDelay=0`、`switchoverDelay=60`、`primaryUpdateMethod=switchover`、WAL/PITR
barmanObjectStore）与 `Pooler/tidal-pg-pooler`（2 实例、transaction 模式）。

**安装 operator（独立生命周期，不随平台 chart 渲染）**：

```bash
helm repo add cnpg https://cloudnative-pg.github.io/charts
helm upgrade --install cnpg cnpg/cloudnative-pg -n cnpg-system --create-namespace \
  --version 0.23.2 -f deploy/kustomize/addons/cnpg/operator-values.yaml --wait
kubectl apply -k deploy/kustomize/addons/cnpg
kubectl -n tidal-system wait --for=condition=Ready cluster/tidal-pg --timeout=15m
```

**演练（生产/预发执行，禁止本地）**：

```bash
# 本地仅生成计划与 PITR recovery manifest（不调用 kubectl）
scripts/dr/cnpg_operator_drill.sh --plan --report-dir reports/dr

# 预发/生产：operator 自动 fencing/重建 + 新主选举 + Pooler 写回 + PITR
scripts/dr/cnpg_operator_drill.sh --execute --confirm-production \
  --allow-prod --kube-context <prod-context> \
  --mode all --rto-budget-s 1800 --rpo-budget-s 300 --report-dir reports/dr
```

演练脚本：记录 acked 事务 → `kubectl delete pod <primary>`（不手动 promote）→ 轮询
`status.currentPrimary` 直到新主 healthy → 校验旧 Pod UID 已重建、3 实例 Running、Pooler
可写；随后创建 `Backup`，生成 `Cluster/<pitr>`（`bootstrap.recovery.targetTime`）并验证
目标前哨行存在、目标后行不存在。证据写 `reports/dr/cnpg-operator-drill-<run>.json|md`。

**判定**：RTO ≤30 分钟、RPO ≤5 分钟、operator 重建旧实例、Pooler 写入成功、PITR 目标行
校验通过。失败必须开缺陷并阻断发布；`--keep` 保留恢复集群供取证。幂等性：脚本不修改
原 Cluster；恢复集群/PVC 默认在退出时删除。

### 12.3 真实 10k 集群压测（生产执行）

**边界**：本机 16 GB 禁止执行；本地只验证计划、波次数学、限速、清单渲染与护栏。
集群配置与队列：

```bash
kubectl apply -f deploy/kustomize/loadtest/loadtest-queues.yaml   # 专用 CQ/LQ
# 3 控制面 + ≥50 worker，kubeadm 调优见 deploy/kustomize/loadtest/kubeadm-config-10k.yaml
```

**执行**：

```bash
# 1) 离线计划（无集群访问）
scripts/production_10k_loadtest.sh --plan --report-dir reports/loadtest
# 2) 自检波次/护栏
scripts/production_10k_loadtest.sh --self-test
# 3) 预发/生产执行
scripts/production_10k_loadtest.sh --execute --confirm-production \
  --allow-prod --kube-context <dedicated-loadtest-context> --apply-queues \
  --jobs 10000 --wave-size 1000 --submit-rate 100 --concurrency 100 \
  --job-duration-s 60 --job-timeout-s 7200 --report-dir reports/loadtest
```

**安全护栏**：`loadgen` 在访问 kubeconfig 之前拒绝 <5000 Job 之外的 `--production`
缺失、缺少 `--confirm-production`、prod 上下文缺少 `--allow-prod`；脚本额外要求
≥`--min-nodes`（默认 50）Ready 节点、Kueue CRD/LocalQueue、无残留 loadgen Job，
`--wave-cleanup never` 保留 9k pending 队列用于测量。任何护栏失败均退出 2，不创建 Job。

**采集与报告**：loadgen 输出 `loadgen-k8s-real-<run>.json|md`（提交/调度/完成 p50-p99、
丢失/重复、每节点分布、Kueue 准入延迟）；脚本保存有效 apiserver/etcd flags 快照与
wrapper JSON；按 `plans/reviews/scale-calibration-template.md` 填写五问（apiserver
100 Pod/s p99、Job 回写 p95、TPOT 劣化、etcd fsync p99、Kueue 准入 p99）。证据归档
`reports/loadtest/`，失败同样归档并阻断发布。**外推不得写入实测列**。
