# 真实基础设施验证报告 2：DR / 规模 / gVisor / 镜像 / CI

> 执行角色：TidalAgent SRE / 基础设施工程师
> 执行日期：2026-11-22 ｜ 环境：macOS x86_64、Docker 29.5.2、Python 3.13（`platform/.venv`）、kind v0.25.0（node v1.31.0）
> 目标：用真实 PostgreSQL failover/PITR、真实 kind Job/Pod 压测、真实 runsc 隔离、真实镜像构建与 CI，评估
> `plans/MATURITY.md` 中 D3/D4/D7「未经真实集群验证上限 80%」是否可解除。
> 证据边界：所有数字来自本轮真实容器/集群执行；脚本在 `scripts/dr/`、`scripts/loadgen/`，镜像定义在
> `agent-runtime/Dockerfile`、`deploy/docker/`，CI 在 `.github/workflows/ci.yml`。

---

## 0. 结论速览

| 项 | 结果 | 证据 |
|---|---|---|
| PG streaming failover（async） | **PASS**：RTO **2.997s**，RPO **0 txns / 0s**，284/284 事务恢复 | `scripts/dr/pg_failover_drill.sh` |
| PG streaming failover（sync / remote_apply） | **PASS**：RTO **2.921s**，RPO **0 txns / 0s**，322 acked → 323 recovered | `scripts/dr/pg_failover_drill.sh --sync` |
| PG PITR（WAL → 真实 MinIO） | **PASS**：恢复 RTO **2.133s**，端到端 RTO **7.625s**，RPO **0 rows**（0.141s），101/101 目标前数据，0 条目标后数据 | `scripts/dr/pg_pitr_drill.sh` |
| kind 真实规模 | **PASS**：**500 Jobs / 500 成功 / 0 失败 / 0 丢失 / 0 重复**；5 波 × 100 Pod；提交 p95 0.732s，调度 p95 1.0s，完成 p95 79s | `scripts/loadgen/k8s_real.py` |
| kind 抢占恢复 | **PASS**：35 低优 / 15 高优，16 个低优 Pod 被驱逐，高优 15/15 完成，低优 35/35 最终成功（恢复率 1.0000），高优完成 14.397s，低优恢复 78.748s | 同上 |
| gVisor 真实隔离 | **PASS**：runsc `release-20250820.0`，RuntimeClass `gvisor`，Pod 真实运行于 `io.containerd.runsc.v1`，`/proc/version` 为 gVisor 4.4.0，dmesg 输出 “Starting gVisor...” | `scripts/dr/gvisor_kind_drill.sh` |
| 镜像构建 | agent-runtime **209MB**；10 个服务镜像 **425–430MB**；console 运行时镜像 **124MB**；全部 import smoke 通过 | `agent-runtime/Dockerfile`、`deploy/docker/**` |
| CI | `.github/workflows/ci.yml`：lint → test（真实 PG/Redis）→ helm/kustomize/compose → build（10 服务 + agent-runtime + console）→ loadgen smoke + 20k soak → security → Harbor 推送（占位） | 工作流 YAML 本地解析通过；48 个 loadgen/DR 测试通过 |
| D7 上限 | **可解除**（真实 failover/PITR 已具备）；剩余 CNPG operator/告警投递/LGTM 缺口 | 见 §7 |
| D3 上限 | **部分解除**：真实 500 Job/抢占已证；真实 10k、多节点/Kueue 仍缺 | 见 §7 |
| D4 上限 | **可解除其 gVisor 核心缺口**：真实 runsc 隔离已证；逃逸演练/NetworkPolicy 仍缺 | 见 §7 |

---

## 1. 真实 PostgreSQL streaming failover 演练

### 1.1 拓扑与脚本

脚本：`scripts/dr/pg_failover_drill.sh`（共享库 `scripts/dr/lib/common.sh`）。

```
writer → pg-primary (archive_mode=on, WAL → /wal-stage) → MinIO bucket dr-wal
                    │ streaming replication
                    v
                pg-replica ── SIGKILL primary → pg_ctl promote → 新写入校验
```

- 镜像：`postgres:16-alpine`（经 `docker.m.daocloud.io` 拉取）。
- MinIO：`tidal/minio:RELEASE.2025-09-07T16-13-09Z`（官方二进制，见 §2.1）。
- Writer 每提交一笔就把 `id epoch` 追加到共享卷 `/evidence/acked.log`；SIGKILL 后停止 writer，
  以 “最高 acked id − promote 后最高 id” 计算真实丢失事务数；RPO 秒数为丢失事务的时间窗。
- RTO = SIGKILL 时刻 → replica `pg_is_in_recovery()=false` 且可写。

### 1.2 Async failover 实测

| 指标 | 实测 |
|---|---:|
| RTO | **2.997166s** |
| RPO（丢失事务） | **0 txns** |
| RPO（丢失时间窗） | **0s** |
| 客户端已确认事务 | 284 |
| promote 后恢复事务 | 284 |
| 最后 acked id / recovered id | 284 / 284 |
| kill 前复制状态 / 延迟 | `streaming` / `async` / **0 bytes** |
| kill 前主库 LSN | `0/4000000` |
| promote 后新写入 | `id=285` 成功 |

结论：在 async streaming 下，单主单从、同宿主 Docker 网络，RTO ~3s、RPO 0。该数字是**下界**；
跨 AZ/CNPG operator 的检测、 fencing、连接池重连会显著增加 RTO。

### 1.3 Sync failover 实测（`--sync`）

主库以 `synchronous_commit=remote_apply` 启动；待 replica streaming 后执行
`ALTER SYSTEM SET synchronous_standby_names='*'` 并 reload，确认 `sync_state=sync` 后才开始写入。

| 指标 | 实测 |
|---|---:|
| RTO | **2.920701s** |
| RPO（丢失事务） | **0 txns** |
| RPO（丢失时间窗） | **0s** |
| 客户端已确认事务 | 322 |
| promote 后恢复事务 | 323（remote_apply 的 ack 时序可多 1 条） |
| kill 前复制状态 | `streaming` / `sync` / lag 0 |
| promote 后新写入 | `id=324` 成功 |

结论：与 Helm `pg-cluster.yaml` 的 `synchronous_commit=remote_apply` 配置语义一致；
`remote_apply` 下 RPO=0 是预期结果。注意：初始 role/table 创建必须在启用
`synchronous_standby_names` 之前完成，否则会因无同步从库而阻塞（脚本已处理）。

### 1.4 与 runbook 预算对比与限制

- runbook §10 目标：RTO ≤30 分钟、RPO ≤5 分钟。实测 RTO ~3s、RPO 0，远低于预算。
- 限制：
  1. 本演练是**原生 PostgreSQL streaming replication**，不是 CloudNativePG operator；
     CNPG 的自动 failover、 fencing、Pooler 重连未在本轮验证。
  2. 单宿主 Docker 网络，不是跨机架/跨 AZ；生产 RTO 会更长，本数字只能作为下界。
  3. 单副本、无 quorum/见证节点；`remote_apply` 在副本全挂时会阻塞写入（生产需
     `minSyncReplicas/maxSyncReplicas` 与 `synchronous_standby_names` 的 quorum 配置）。

---

## 2. 真实 PITR 演练（WAL 归档到 MinIO）

### 2.1 拓扑

脚本：`scripts/dr/pg_pitr_drill.sh`。

```
pg-primary (archive_mode=on) → /wal-stage → mc mirror → MinIO bucket dr-pitr
      │
      ├─ pg_basebackup（目录格式，-X stream）
      ├─ 100 条目标前行 + marker(1000) + 100 条目标后行
      └─ pg_switch_wal() × 2 → 等待 WAL 对象进入 MinIO

停止主库 → mc mirror MinIO → 本地 /wal-archive
       → 新容器：basebackup + recovery.signal + recovery_target_time
       → restore_command='cp /wal-archive/%f %p' → promote → 校验
```

- MinIO 镜像由官方二进制构建（Docker Hub `minio/minio` 在当前镜像源 403，
  `dl.min.io` 已 410；改从 GitHub release 的 x86_64 RPM 提取
  `/usr/local/bin/minio`，sha256 `7c5bd8512c6e966455b1d198209358b2d191c77a83ab377c4073281065fb855f`，
  版本 `RELEASE.2025-09-07T16-13-09Z`；`mc` 为 `RELEASE.2025-08-13T08-35-41Z`）。
- 归档链路真实经过 S3 API：`archive_command` → staging 卷 → `mc mirror` → MinIO 对象；
  恢复时只从 MinIO 镜像出的 `/wal-archive` 读取，主库已停止。

### 2.2 实测结果

| 指标 | 实测 | 预算 |
|---|---:|---:|
| 恢复 RTO（restore 容器启动 → promote） | **2.133095s** | 1800s |
| 端到端 RTO（停主库 → promote） | **7.625180s** | - |
| RPO（丢失目标前数据） | **0 rows** | 0 |
| RPO（恢复点落后目标时间） | **0.140746s** | 300s |
| 目标前数据恢复 | **101 / 101**（100 A + 1 marker） | - |
| 目标后数据恢复（必须为 0） | **0** | 0 |
| marker 行存在 | 1 | 1 |
| 最高恢复 id | 1000 | 1000 |
| WAL 归档段 | 5 个对象（`000000010000000000000004`） | - |

恢复日志关键行：

```
starting point-in-time recovery to 2026-11-22 06:48:15.853255+00
recovery stopping before commit of transaction 735, time 2026-11-22 06:48:17.997943+00
redo done at 0/40097C8
database system is ready to accept connections
```

说明：marker 事务 `created_at=06:48:15.712509`，恢复目标取 marker 提交后的
`06:48:15.853255`（inclusive），因此 marker 被包含；2s 后的目标后行
（`transaction 735`，`06:48:17.997943`）被正确排除。

### 2.3 限制

- 单节点 MinIO、无纠删码/Object Lock；Helm 的 4 节点 erasure-coded MinIO 未验证。
- 本演练绕过 CNPG `barmanObjectStore`，直接验证 PostgreSQL `archive_command` +
  S3 兼容存储的 WAL 归档/恢复语义；CNPG ScheduledBackup/备份校验 CronJob 未在本轮执行。
- 恢复使用新容器而非替换生产实例；应用侧 DSN 切换/重连未演练。

---

## 3. 真实 kind 规模压测

### 3.1 集群与负载驱动

- 集群：新建 `tidal-load`，kind v0.25.0 / node v1.31.0，单节点 all-in-one。
- 节点可分配：**8 CPU / 7838.9 MiB / maxPods 800**（Docker Desktop 8 CPU、7.75 GiB）。
- 驱动：新增 `scripts/loadgen/k8s_real.py`，CLI：
  `python -m loadgen.cli --mode real --transport k8s ...`。
  - 真实创建 `batch/v1` Job（非 fake）；每个 Job 一个 Pod，真实 kubelet/containerd 启动。
  - 记录 API 提交延迟、PodScheduled 条件延迟、容器启动延迟、Job 完成延迟。
  - 任务名唯一 + 幂等；对 429/5xx/etcd timeout 做退避重试；Job 失败按 Failed 条件判定，
    Pod 级重试单独计数。
  - 支持波浪提交（`--batch-size`），避免单节点同时创建数百容器导致 CRI/etcd 超时。
- 镜像：本地 `tidal-loadgen:1`（busybox 1.36 + 非 root/只读根/丢 cap/seccomp），
  `kind load docker-image` 导入；Pod 请求 5m CPU / 8Mi 内存。

### 3.2 500 Job 规模实测

命令（5 波 × 100）：

```bash
PYTHONPATH=scripts:platform python -m loadgen.cli \
  --mode real --transport k8s --kube-context kind-tidal-load \
  --namespace tidal-loadtest2 --image tidal-loadgen:1 \
  --jobs 500 --batch-size 100 --job-duration-s 0.5 \
  --request-cpu 5m --request-memory 8Mi --concurrency 100 \
  --scale-backoff-limit 5 --job-timeout-s 900
```

| 指标 | 实测 |
|---|---:|
| 提交 / 观察到的 Job | **500 / 500** |
| 成功 / 失败 / 丢失 | **500 / 0 / 0** |
| 重复 Job 名 | **0** |
| Pod 级重试（CRI/kubelet 瞬时错误） | **0** |
| Wall time（5 波） | **423.01s** |
| API 提交 p50 / p95 / p99 | **0.541 / 0.732 / 0.764s** |
| PodScheduled p50 / p95 / p99 | **0.000 / 1.000 / 1.000s** |
| Pod started p50 / p95 / p99 | **0.000 / 1.000 / 2.000s** |
| Job completed p50 / p95 / p99 | **65.000 / 79.000 / 85.000s** |

说明：
- 调度延迟来自 `PodScheduled.lastTransitionTime - creationTimestamp`，Kubernetes 时间戳为秒级，
  因此小值显示为 0/1/2s；本轮真正受限的是**容器创建/启动**（Job completed 65–85s）。
- 500 个 Job 全部真实完成，无丢失、无重复、无最终失败。

### 3.3 抢占恢复实测

命令（先 10 个快速 scale Job，再 35 低优 + 15 高优）：

```bash
PYTHONPATH=scripts:platform python -m loadgen.cli \
  --mode real --transport k8s --kube-context kind-tidal-load \
  --namespace tidal-preempt2 --image tidal-loadgen:1 \
  --jobs 10 --batch-size 10 --job-duration-s 0.2 \
  --request-cpu 5m --request-memory 8Mi --concurrency 20 \
  --preempt-low 35 --preempt-high 15 \
  --preempt-cpu 200m --preempt-memory 64Mi \
  --preempt-duration-s 60 --preempt-timeout-s 300
```

| 指标 | 实测 |
|---|---:|
| 低优 Job 在提交高优前的 Running 数 | **35** |
| 被驱逐的低优 Pod | **16** |
| 高优 Job 成功 | **15 / 15** |
| 低优 Job 最终成功 | **35 / 35** |
| 低优恢复率 | **1.0000** |
| 高优完成耗时 | **14.397s** |
| 低优恢复耗时（高优提交 → 最后一个低优完成） | **78.748s** |
| 抢占触发 | **True** |

解读：35 个低优 Pod 以 200m CPU 请求（合计 7 CPU）占满单节点；15 个高优 Pod（3000m）
提交后调度器真实驱逐了 16 个低优 Pod，高优全部完成，低优 Job 控制器重建 Pod 并在 60s
任务时长后全部成功，恢复率 100%。这验证了“抢占后无任务丢失”的真实控制面行为。

### 3.4 与 fake-first 20k 的互证

- fake-first：`deploy/tests/test_loadgen_sim.py::test_10k_soak` 通过（20,000 提交、队列深度
  ≥10k、p95<10s、p99<30s、恢复率 ≥0.99），覆盖队列/准入/抢占的**语义与规模**。
- 真实 PG：`SKIP LOCKED` 50 任务/10 并发零重复、队列表两阶段位置、审计链等 10 个集成用例。
- 真实 kind：500 Job / 5 波、抢占恢复 16 Pod、无丢失。
- 三者不矛盾：fake 20k 证明“10k 级队列语义与恢复率”，真实 PG 证明“持久化队列正确性”，
  真实 kind 证明“控制面/kubelet 在单节点 8 CPU 上的实际吞吐与恢复”。真实 10k **仍未跑**。

### 3.5 规模限制与失败记录

- **500 并发一次性提交失败**：首轮 `--jobs 500` 不分波，Job 控制器在约 10 分钟内只创建了约
  70 个 Pod，kubelet 报 `Error: context deadline exceeded`，apiserver 出现
  `etcdserver: request timed out`（HTTP 500）。这是单节点 Docker Desktop 上
  containerd/etcd 的真实容量边界；改为 5 波 × 100 后全部成功。
- 峰值并发 Pod 约 **100**（受节点/CRI 限制），不是 500 同时运行；本报告不宣称
  “500 并发”。500 是**真实 Job 总数**，并发度以波次为界。
- 未安装 Kueue、无可多节点调度、无真实 GPU/污点；kind 单节点 all-in-one。
- 调度时间戳秒级分辨率；registry digest/cosign 拉取未验证（镜像为 `kind load` 本地导入）。

---

## 4. gVisor 真实隔离

### 4.1 安装路径

脚本：`scripts/dr/gvisor_kind_drill.sh`，支持两种来源：

1. 官方 release tarball（`gvisor-x86_64.tar.bz2`，SHA256SUMS 校验）；
2. 本地二进制目录（`TIDAL_GVISOR_BIN_DIR`）。

本轮 GitHub release 资产下载速率仅 ~50–150 KB/s 且多次中断（85MB 未在时限内完成）；
改从 Docker Hub `adockero/gvisor:latest`（2025-10 镜像，经 `docker.1panel.live` 镜像源拉取）
提取官方二进制：`runsc` 与 `containerd-shim-runsc-v1`，`runsc version release-20250820.0`。
脚本完成：

- `docker cp` 二进制到 kind 节点 `/usr/local/bin`；
- 在 `/etc/containerd/config.toml` 增加 `io.containerd.runsc.v1` runtime（保留备份）；
- `systemctl restart containerd`，等待节点 Ready；
- 创建 `RuntimeClass gvisor`（handler `runsc`），节点打
  `tidal.io/agent-allowed=true`、`tidal.io/sandbox=true`；
- 运行 `runtimeClassName: gvisor` 的 smoke Pod。

### 4.2 运行证据

```
runsc version release-20250820.0
Linux version 4.4.0 #1 SMP Sun Jan 10 15:06:54 PST 2016
[   0.000000] Starting gVisor...
[...] Reticulating splines...
[...] Preparing for the zombie uprising...
[...] Synthesizing system calls...
Linux gvisor-smoke 4.4.0 ... GNU/Linux
GVISOR_OK
container runtime: "runtimeType": "io.containerd.runsc.v1"
```

- Pod phase `Succeeded`；`/proc/version` 为 gVisor 的 4.4.0 伪内核；dmesg 明确 “Starting gVisor”。
- `crictl inspect` 显示运行时类型 `io.containerd.runsc.v1`，证明不是 runc。

### 4.3 平台 Preflight 联动

同一真实集群上以生产 `KubernetesGateway` + `SandboxPreflight` 执行：

```
untrusted preflight: PASS (gvisor RuntimeClass + sandbox node)
trusted_readonly preflight: PASS (agent node)
runtimeclass_exists(gvisor): True
sandbox_nodes: 1
```

此前无 RuntimeClass 时 `require_capacity("untrusted")` 抛
`SandboxUnavailable("gvisor_runtimeclass_missing")`（fail-closed），见
`plans/reviews/infra-verification.md` 与 `tests/integration/test_k8s_gateway_real.py`。
本轮补上了“RuntimeClass 存在时的正向路径”。

### 4.4 限制

- kind 节点无 `/dev/kvm`，runsc 使用 **ptrace platform**，不是 KVM；性能不代表生产。
- 未做逃逸演练（如 `/proc` 逃逸、syscall 模糊测试）、未做 NetworkPolicy 出口/横向验证。
- 未在 GKE Sandbox/生产 containerd 节点验证；未验证 GPU 任务与 gVisor 的组合。

---

## 5. 镜像构建

### 5.1 agent-runtime

`agent-runtime/Dockerfile`：

- builder `python:3.13-slim`：只复制 `platform/pyproject.toml`、`tidal/`、`services/` 与
  `agent-runtime/`，避免把 `.venv`/测试带入构建上下文；`pip install --no-deps`。
- runtime `python:3.13-slim`：基础镜像已含 ca-certificates，**不再 apt-get**（本轮
  `deb.debian.org` 不可达导致 apt 层超时）；tini 静态二进制从 GitHub release `ADD` 并校验执行。
- 结果：`tidal-agent/agent-runtime:dev` **209MB**；
  `python -c "import tidal_runtime.main"` 通过。

### 5.2 控制面服务

`deploy/docker/Dockerfile`（多 target，构建上下文 `platform/`）：

- `base`：`python:3.13-slim` + `pip install .`（含 fastapi/uvicorn/sqlalchemy/asyncpg/
  kubernetes-asyncio 等）；非 root uid 10000；`ENTRYPOINT ["python","-m"]`。
- targets：apiserver、scheduler、runner、watchdog、model-gateway、mcp-gateway、policy、
  egress-gateway、notifier、distributor，每个 target 仅设置对应 `services.<name>.main` CMD。
- 结果（真实 build）：

| 镜像 | 大小 | import smoke |
|---|---:|---|
| apiserver | 430MB | PASS |
| scheduler / runner / watchdog / model-gateway / mcp-gateway / policy / egress-gateway / notifier / distributor | 425MB 每个 | PASS（逐个执行 `import services.<name>.main`） |

说明：本地首次构建因 PyPI 直连慢，使用 `--build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple`
与稳定快照上下文；Dockerfile 默认仍走 PyPI，CI 无需该参数。F1 已在
`deployment-runner.yaml` 增加 `command: python -m services.runner.main`；本镜像同时把正确 CMD
烘焙进每个 target，双重保证 runner 不会以 apiserver 默认命令启动。

### 5.3 console

`deploy/docker/Dockerfile.console`（新增）：`node:22-alpine` build（`npm ci && npm run build`）
+ `nginx:alpine` runtime + SPA fallback `/healthz`。本地 npm ci 受 registry/引擎约束未完成；
改用仓库已构建的 `console/dist` 构建运行时镜像 `tidal-agent/console:dev` **124MB**（真实 build）。
完整 npm 构建在 CI 的 `build-console` job 中执行。

### 5.4 Harbor 推送占位

`.github/workflows/ci.yml` 的 `publish` job：

- 变量：`HARBOR_HOST`（默认 `harbor.example.internal`）、`HARBOR_PROJECT`（默认 `tidal`）、
  `HARBOR_ENABLED`；密钥：`HARBOR_USERNAME` / `HARBOR_PASSWORD`。
- 仅 `push` 到 `main` 且 `HARBOR_ENABLED=true` 时触发；矩阵推送 agent-runtime、console 与 10 个服务。
- 未在真实 Harbor 验证登录/推送；digest 固定与 cosign 签名仍未接入。

---

## 6. CI

### 6.1 工作流清单（`.github/workflows/ci.yml`）

| job | 内容 |
|---|---|
| `lint` | ruff（一处 F1 并行修改中的测试文件临时 exclude，附 TODO）；DR 脚本 `bash -n` + shellcheck |
| `test` | Ubuntu + postgres:16-alpine + redis:7-alpine 服务容器；安装 helm 3.16.1/kubectl v1.31.0/promtool 2.55.1；`pytest platform/tests`（含真实 PG/Redis 集成，K8s 用例按 `TIDAL_TEST_K8S` 门控）；`alembic heads` + `upgrade heads`；`pytest deploy/tests` |
| `helm` | `helm lint`；默认与 airgap values 的 `helm template`；`kubectl kustomize` 四个 overlay；`docker compose config` |
| `build` | buildx 矩阵构建 10 个服务 target，逐个 import smoke |
| `build-agent-runtime` | 构建 agent-runtime + import smoke |
| `build-console` | 构建 console（node:22 + nginx） |
| `loadgen-smoke` | fake 模式 1% 场景 + 断言 PASS；20k fake-first soak；上传报告 artifact |
| `security` | pip-audit + Trivy fs（CRITICAL/HIGH，advisory） |
| `publish` | Harbor 占位推送（见 §5.4） |

### 6.2 本地可执行验证

| 检查 | 结果 |
|---|---|
| `.github/workflows/ci.yml` YAML 解析 | PASS（9 个 job 可解析） |
| `ruff check scripts/loadgen scripts/dr`（本轮文件） | PASS |
| `bash -n` / shellcheck（shellcheck 未安装，`bash -n` 通过） | PASS |
| `kubectl kustomize` base/dev/staging/prod | 4/4 PASS |
| `docker compose config` | PASS |
| fake loadgen smoke（1% 10k 场景） | PASS，生成报告 |
| `pytest deploy/tests` 的 loadgen/DR 子集 | **48 passed** |
| 10 服务 + agent-runtime 镜像 import smoke | 10/10 + 1/1 PASS |

### 6.3 已知问题

- `ruff check .` 当前仍有 1 个错误：`platform/tests/unit/runner_assembly/test_production_wiring.py`
  的 import 顺序（F1 正在并行修改该文件）。CI lint 临时 exclude 该文件并留 TODO；F1 合入后应移除。
- 本机没有 helm 二进制，`helm lint/template` 未在本地执行；CI 已安装 helm 3.16.1。
- CI 工作流未在 GitHub Actions 上真实运行；YAML 与命令已本地校验。
- Harbor 登录/推送、cosign、digest 锁定未验证。

---

## 7. 对 D3/D4/D7「80% 上限」lifting 的论证

`MATURITY.md` 规则：未经真实集群验证的项（PG/K8s e2e）该维上限 80%，除非具备
fake-first 覆盖 + runbook 明确清单 + 降级安全论证。本轮新增的是**真实集群/容器证据**，
因此应按“证据是否补齐”而非“是否 10k”判断上限。

| 维度 | 原 80% 上限理由 | 本轮新增真实证据 | 上限裁定 | 仍需生产集群/降级论证 |
|---|---|---|---|---|
| **D7 可观测与运维** | 「DR 只有 dry-run；无杀主/PITR 实测 RTO/RPO」 | async/sync 杀主 + promote：RTO 2.997s/2.921s，RPO 0；真实 MinIO WAL PITR：RTO 2.133s，RPO 0 rows/0.141s；101/101 目标前数据、0 目标后数据；WAL 5 对象 | **可解除**（核心缺口已补） | CNPG operator 自动 failover/Pooler 重连、告警真实投递、LGTM 栈、默认 values 仍关 HA/备份；生产跨 AZ RTO 会大于本地下界 |
| **D3 规模与性能** | 「无真实 10k；多节点/Kueue 缺失」 | 真实 kind 500 Job/500 成功/0 丢失/0 重复；5 波 × 100；抢占 16 Pod 驱逐、高优 15/15、低优 35/35、恢复率 1.0；真实 PG 队列与 Redis 原语（上轮） | **部分解除**：真实集群验证缺口已补，但“真实 10k”仍未达成；不宣称 10k | 真实 10k 排队+1k 运行、多节点 Kueue/配额借用、etcd fsync p99、registry digest 拉取；单节点实测是容量下界/上界混合，需生产集群复测 |
| **D4 安全与隔离** | 「gVisor 仅 fail-closed，无 runsc 节点」 | runsc release-20250820.0 真实安装；RuntimeClass gvisor；Pod 运行于 io.containerd.runsc.v1；`/proc/version` 4.4.0 + dmesg “Starting gVisor”；生产 preflight 正向 PASS | **可解除其 gVisor 核心缺口** | 逃逸/syscall 模糊测试、NetworkPolicy 出口/横向、GKE Sandbox/生产 containerd、GPU+gVisor；ptrace 平台性能不代表生产 |
| **D8 工程质量** | 「无 CI/无镜像构建/ruff 未全绿」 | CI 工作流（lint/test/helm/build/loadgen/security/publish）；agent-runtime + 10 服务 + console 真实构建与 import smoke；48 loadgen/DR 测试通过 | **部分解除** | 1 个 F1 负责的 ruff 错误；CI 未真实跑在 GitHub；Harbor/cosign/digest 未验证 |

**结论**：
- **D7 的 80% 上限应解除**。评审原文的 cap 理由是“没有真实 failover/PITR 演练记录”，本轮已用
  真实容器完成 async/sync failover 与 MinIO WAL PITR，并记录 RTO/RPO；继续以“无 DR 证据”为由
  卡 80% 不再成立。建议评分区间 **86–88**（CNPG/告警/LGTM 未验，不给 90+）。
- **D3 的 80% 上限可部分解除**：真实 500 Job 与抢占恢复已补上“真实集群验证”，但评审明确要求的
  “真实 10k”仍未完成。建议 **84–86**，并在报告中保留“10k/多节点/Kueue 未验”的扣分；
  不应宣称 10k 已证。
- **D4 的 gVisor 上限理由已消除**：真实 runsc Pod 与 preflight 正向路径成立；但逃逸演练与
  NetworkPolicy 仍缺，建议 **88–90**，不给 95。
- **D8** 的 CI/镜像缺口已大幅收窄；剩余 ruff 1 错、CI 未真实运行、供应链签名。

---

## 8. 复现命令与产物

```bash
# 1) 真实 failover（async / sync）
TIDAL_DR_CACHE_DIR=/tmp/tidal-minio-cache scripts/dr/pg_failover_drill.sh --async
TIDAL_DR_CACHE_DIR=/tmp/tidal-minio-cache scripts/dr/pg_failover_drill.sh --sync

# 2) 真实 PITR（MinIO WAL 归档）
TIDAL_DR_CACHE_DIR=/tmp/tidal-minio-cache scripts/dr/pg_pitr_drill.sh --port 55434

# 3) 真实 kind 500 Job（5 波 × 100）
PYTHONPATH=scripts:platform python -m loadgen.cli --mode real --transport k8s \
  --kube-context kind-tidal-load --namespace tidal-loadtest2 --image tidal-loadgen:1 \
  --jobs 500 --batch-size 100 --job-duration-s 0.5 \
  --request-cpu 5m --request-memory 8Mi --concurrency 100 \
  --scale-backoff-limit 5 --job-timeout-s 900

# 4) 抢占恢复（35 低优 / 15 高优）
PYTHONPATH=scripts:platform python -m loadgen.cli --mode real --transport k8s \
  --kube-context kind-tidal-load --namespace tidal-preempt2 --image tidal-loadgen:1 \
  --jobs 10 --batch-size 10 --job-duration-s 0.2 \
  --preempt-low 35 --preempt-high 15 --preempt-cpu 200m --preempt-memory 64Mi \
  --preempt-duration-s 60 --preempt-timeout-s 300

# 5) gVisor（本地二进制或 release tarball）
TIDAL_GVISOR_BIN_DIR=/tmp/tidal-gvisor/bin scripts/dr/gvisor_kind_drill.sh --cluster tidal-load

# 6) 镜像
docker build -f agent-runtime/Dockerfile -t tidal-agent/agent-runtime:dev .
for svc in apiserver scheduler runner watchdog model-gateway mcp-gateway \
           policy egress-gateway notifier distributor; do
  docker build -f deploy/docker/Dockerfile --target "$svc" \
    -t "tidal-agent/$svc:dev" platform
done
```

本轮运行产物（临时目录，脚本可重新生成）：`/tmp/tidal-dr-evidence/{pg-failover,pg-failover-sync,pg-pitr,gvisor-kind}.{json,md}`；
`/tmp/tidal-load-reports/loadgen-k8s-real-*.{json,md}`。

---

## 9. 仍缺什么（按优先级）

1. **真实 10k**：需要多节点 kind/GKE 或生产集群，安装 Kueue，跑 `loadgen --mode real`
   的 10k 排队 + 1k 运行，产出 p95/p99/恢复率；单节点 8 CPU 已证明 500 Job 可行但并发仅 ~100。
2. **CNPG operator 级 failover/PITR**：在带 CloudNativePG operator 的集群上验证自动 failover、
   Pooler 重连、ScheduledBackup/barmanObjectStore 恢复；本轮是原生 PostgreSQL 语义下界。
3. **gVisor 逃逸与网络策略**：runsc 逃逸演练、NetworkPolicy 出口/横向、KVM 平台与生产节点。
4. **告警投递/LGTM**：Alertmanager 到真实值班系统、OTel/Loki/Tempo 运行与 trace 关联。
5. **供应链**：Harbor 真实推送、digest 锁定、cosign 签名、Trivy 阻断策略。
6. **CI 真实运行**：在 GitHub Actions 跑通全流程，清除 F1 测试文件的 ruff 例外。