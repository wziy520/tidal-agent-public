# Spec 06：部署架构与可观测性（Deployment & Observability）

> 版本：v1.0 ｜ 日期：2026-11-22 ｜ 状态：待开发
> 覆盖故事：**US-020 万级任务压测与容量报告**、**US-021 部署物料（Helm / Kustomize / compose / 可观测）**
> 文件边界：本 Spec 的实现只允许修改 `deploy/**`、`scripts/**`；其余目录由对应 Spec 负责。
> 绑定文档：`00-architecture-brief.md`（架构基准）、`01a-domain-contract.md`（§8 配置默认值、§10 K8s 资源约定，**冲突时以 01a 为准**）。
> 参考：`research/02`（Kueue/Koordinator/万级调优）、`research/03`（DCGM/SLO/headroom）、`research/06`（可观测栈/三张大盘/告警抑制）。

---

## 0. 摘要、范围与契约对齐

### 0.1 交付物清单

| 路径 | 内容 | 负责故事 |
|---|---|---|
| `deploy/helm/tidal-agent/` | 平台唯一 Helm chart：6 服务 + 控制台 + PG/Redis/MinIO 子依赖 + 调度 CR | US-021 |
| `deploy/kustomize/{base,overlays/dev,overlays/staging,overlays/prod}` | 三环境叠加层，Helm inflation + patch | US-021 |
| `deploy/compose/` | 本地一键栈：PG16/Redis7/MinIO/Mailpit + 6 服务热重载 + 控制台 dev server | US-021 |
| `deploy/grafana/dashboards/` | 三张大盘 JSON：集群推理 / 潮汐调度 / 租户 | US-020/021 |
| `deploy/prometheus/` | 告警规则、recording rules、ServiceMonitor/PodMonitor、Alertmanager 配置 | US-020/021 |
| `scripts/bootstrap.sh` | 本地栈引导（预检→依赖→迁移→种子→启动） | US-021 |
| `scripts/loadgen/` | 万级压测：生成器、提交器、fake launcher、采集器、报告器 | US-020 |
| `scripts/provision-tenants.sh` | 租户批量 provisioning（ns/quota/LocalQueue/RBAC） | US-021 |

### 0.2 契约对齐声明（强制）

1. **端口**：apiserver 8000、scheduler 8001、runner 8002、watchdog 8003、model-gateway 8004、mcp-gateway 8005（01a §9）。控制台 5173（dev）/80（容器）。
2. **配置前缀**：全部环境变量 `TIDAL_`；默认值严格采用 01a §8：`schedule_interval_s=5`、`batch_max=500`、`watchdog_interval_s=30`、`theta_start=0.25`、`theta_stop=0.15`、`tp8_theta_start=0.35`、`stop_streak=2`、`drain_lead_min=15`、`density_cap_per_node=96`、`tz=Asia/Shanghai`、`job_ttl_s=3600`、`max_attempts=3`。
3. **PriorityClass**：`training=1000000`、`inference=500000`、`tidal-agent=100`（preemptionPolicy=`PreemptLowerPriority`，D-013 训练最高）。额外提供 `tidal-agent-spot=50`（`Never`，低价值任务可选），不改动契约三档语义。
4. **Job 渲染**：名称 `tidal-<task_id[:8]>`；`ttlSecondsAfterFinished=3600`；`activeDeadlineSeconds=est_duration_s*2`；`backoffLimit=0`（重试由平台控制，01a 优先于 research 的 3）；labels `tidal.io/tenant`、`tidal.io/task-id`、`tidal.io/task-type`、`tidal.io/managed-by=tidal`。
5. **Pod**：`runtimeClassName=gvisor`（不可信类型）；`requests=limits=est_cpu/est_mem_gb`（Guaranteed QoS）；`nodeSelector: tidal.io/agent-allowed=true`；容忍 GPU 节点 taint；调度器侧密度计数 ≤96/节点。
6. **Kueue**：每租户 LocalQueue → ClusterQueue `tidal-cq`；窗口开关 = `stopPolicy: HoldAndDrain` / `None`。
7. **命名空间**：控制面 `tidal-system`；租户 `tidal-u-<uid>` / `tidal-t-<team>`；调度底座 `kueue-system`、`koordinator-system`；可观测 `monitoring`。

### 0.3 非目标

- 不在本 Spec 内实现 ArgoCD 控制器，只保证 GitOps-ready（纯声明式、无命令式副作用）。
- 不实现多集群分发；runner 的 K8s 客户端保持可注入多集群配置的接口形态即可（research/02 §2.5.8）。
- 不引入 Thanos 分片体系；P0 采用 VictoriaMetrics（或 Prometheus + 长期对象存储），Mimir 作为多租户开放后的升级路径。

---

## 1. 完整部署架构

### 1.1 总体部署图（节点池、副本、资源、网络流）

```mermaid
flowchart TB
  subgraph CP["控制面节点池 tidal-system（CPU 节点 ×6，跨机架反亲和）"]
    ING["ingress-nginx ×2<br/>500m/512Mi"]
    CON["console ×2<br/>100m/128Mi"]
    API["tidal-apiserver ×2<br/>500m/1Gi"]
    SCH["tidal-scheduler ×2 leader<br/>500m/512Mi"]
    RUN["tidal-runner ×2<br/>500m/1Gi"]
    WD["tidal-watchdog ×2 leader<br/>250m/512Mi"]
    MG["model-gateway ×2<br/>1c/2Gi"]
    MCP["mcp-gateway ×2<br/>500m/1Gi"]
    PG[("PostgreSQL 16<br/>主+备 4c/16Gi")]
    RDS[("Redis 7 ×3<br/>1c/2Gi")]
    S3[("MinIO ×4<br/>1c/4Gi · 4×1TiB")]
  end
  subgraph KS["kueue-system（控制面节点）"]
    KQ["kueue-controller-manager ×2<br/>500m/512Mi"]
  end
  subgraph KO["koordinator-system（控制面节点）"]
    KC["koordinator-controller-manager ×2<br/>500m/512Mi"]
  end
  subgraph CTL["K8s 控制面"]
    K8S["kube-apiserver ×3<br/>etcd ×5（本地 NVMe）"]
    KSCH["kube-scheduler<br/>+ Koordinator 插件"]
  end
  subgraph DATA["数据面 GPU 节点池 ×1250（H800 256c/2TiB）"]
    KL["koordlet DaemonSet<br/>100m/200Mi"]
    DC["dcgm-exporter DaemonSet<br/>100m/256Mi"]
    AG["Agent Pod ×≤96/节点<br/>2c/4Gi request · BE QoS · gvisor"]
    INF["推理 Pod vLLM/SGLang<br/>PriorityClass inference"]
  end
  subgraph MON["monitoring（控制面节点）"]
    PROM[("VictoriaMetrics ×2<br/>2c/8Gi")]
    GRAF["Grafana ×1<br/>500m/1Gi"]
    AM["Alertmanager ×2<br/>100m/256Mi"]
    LOKI["Loki ×2<br/>1c/2Gi"]
  end
  CON --> ING --> API
  API --> PG
  API --> RDS
  API --> S3
  API -->|"队列/潮汐状态"| SCH
  SCH -->|"launch / cancel / drain"| RUN
  RUN -->|"Job CRUD（label 过滤）"| K8S
  SCH -->|"patch ClusterQueue"| KQ
  KQ --> K8S
  WD -->|"PromQL 只读"| PROM
  WD -->|"patch CQ / 紧急抢占"| K8S
  K8S --> KSCH
  KSCH -->|"bind / preempt"| AG
  KSCH --> INF
  AG -->|"OpenAI 兼容"| MG
  MG -->|"路由 / 限流 / 计量"| INF
  AG -->|"MCP 工具调用"| MCP
  MCP --> EXT["内部业务系统"]
  AG -->|"心跳 / 状态"| RUN
  AG -->|"checkpoint / artifacts"| S3
  KL -->|"cpuset 减核 / PSI 压制"| AG
  DC -->|"GPU 指标 :9400"| PROM
  KL -.->|"干扰指标"| PROM
  AG -.->|"/metrics"| PROM
  MG -.->|"token / 延迟"| PROM
  PROM --> GRAF
  PROM --> AM
  PROM --> LOKI
  K8S -.->|"日志 / 审计"| LOKI
```

**读图要点**

- 控制面与数据面物理分离：`tidal-system` 是普通 CPU 节点池，不占 GPU 节点；GPU 节点只承载 Agent Pod 与推理 Pod。
- Kueue 与 Koordinator 的 **控制器**都在控制面节点；Koordinator 的 **koordlet** 以 DaemonSet 落在每台 GPU 节点，负责 cpuset/PSI 级压制；Kueue 没有节点侧组件。
- 三条控制回路：① 业务调度（scheduler→runner→K8s）；② 资源准入（scheduler/watchdog→Kueue ClusterQueue）；③ 干扰压制（koordlet 本地闭环，不依赖控制面网络）。

### 1.2 控制面节点池 `tidal-system`

| 组件 | 副本 | requests（每副本） | 反亲和/可用性 | 说明 |
|---|---:|---|---|---|
| tidal-apiserver | 2 | 500m / 1Gi | 跨节点硬反亲和，PDB minAvailable=1 | 无状态；JWT 校验、CRUD、SSE 事件 |
| tidal-scheduler | 2 | 500m / 512Mi | 跨节点硬反亲和 | leader election（Lease `tidal-scheduler-leader`）；非 leader 热备 |
| tidal-runner | 2 | 500m / 1Gi | 跨节点硬反亲和 | leader election；informer watch 自己创建的 Job，不 watch 全量 Pod |
| tidal-watchdog | 2 | 250m / 512Mi | 跨节点软反亲和 | leader election；每 30s 采样、合成 headroom、patch CQ |
| model-gateway | 2 | 1c / 2Gi | 跨节点硬反亲和 | SSE 透传、Redis 令牌桶、usage 计量 |
| mcp-gateway | 2 | 500m / 1Gi | 跨节点硬反亲和 | JSON-RPC 代理、凭据注入、工具哈希钉住 |
| console（nginx 静态） | 2 | 100m / 128Mi | 软反亲和 | 构建产物 baked-in；`/api` 反代到 apiserver |
| ingress-nginx | 2 | 500m / 512Mi | 跨节点硬反亲和 | TLS 终止、限流、WAF 可选 |
| PostgreSQL 16 | 主 1 + 备 1 | 4c / 16Gi | 主备跨机架 | 本地 NVMe 500Gi；同步复制（或 CloudNativePG/外部 RDS） |
| Redis 7 | 3 | 1c / 2Gi | 跨节点 | Sentinel 或 Cluster；缓存/锁/令牌桶 |
| MinIO | 4 | 1c / 4Gi | 每节点一块盘 | 4×1TiB；bucket：artifacts/checkpoints/logs |
| kueue-controller-manager | 2 | 500m / 512Mi | 跨节点 | 仅控制面；webhook 必须高可用 |
| koordinator-controller-manager | 2 | 500m / 512Mi | 跨节点 | 仅控制面；koordlet 在数据面 |

副本原则：所有无状态服务 ≥2；有状态 PG 主备、Redis 3 节点、MinIO 4 盘。控制面节点建议 **6 × 16c/64Gi**（或 3 × 32c/128Gi），按机架打散，保留 N+1。详细预算见 §9。

### 1.3 数据面 GPU 节点池

| 项 | 约定 |
|---|---|
| 节点标签 | `tidal.io/agent-allowed=true`；`tidal.io/gpu-pool=inference`；`topology.kubernetes.io/rack` |
| 污点 | GPU 节点默认 `nvidia.com/gpu=present:NoSchedule`；Agent Pod 显式 toleration |
| 单节点规格假设 | 256 vCPU / 2048 GiB / 8×H800 / 25 Gbps（D-018） |
| Agent 密度 | **≤96 Pod/节点**（scheduler 准入计数，非 K8s 硬限）；kubelet `--max-pods=110` 给 DaemonSet 留位 |
| Agent QoS | requests=limits（Guaranteed），标签 `koordinator.sh/qosClass: BE`；由 LimitRange 强制 |
| 沙箱 | `runtimeClassName: gvisor`；只读根文件系统、非 root、drop ALL capabilities、seccomp RuntimeDefault |
| 推理保护 | PriorityClass `training=1000000`、`inference=500000`；Agent `tidal-agent=100`；Kueue 层面禁止 Agent 互抢 |
| DaemonSet 预算/节点 | koordlet 100m/200Mi、dcgm-exporter 100m/256Mi、node-exporter 50m/64Mi、CNI 100m/100Mi、日志采集 100m/200Mi，共约 450m/820Mi |
| 驱逐与排水 | Agent 无 PDB；`terminationGracePeriodSeconds=120`；SIGTERM 后当前步骤边界 checkpoint，退出码 75 |

**密度与干扰的关系**：research/02 证明容量不是约束、干扰才是。96 的密度上限是用 request 换推理尾延迟稳定性的显式取舍（D-018 由 48 上调，256c 节点）；`cpuSuppressThresholdPercent` 建议 75–80（实测标定），压制方式是 **cpuset 减核而非 cpu.max 限流**。

### 1.4 调度底座安装位置与职责边界

| 组件 | 安装位置 | 职责 | 不做什么 |
|---|---|---|---|
| Kueue | `kueue-system`，控制面节点 | 配额记账、原子准入、Cohort 借调、`stopPolicy` 潮汐开关 | 不做 Pod 放置、不做 gang |
| Koordinator 控制器 | `koordinator-system`，控制面节点 | QoS 分级、SLO 配置下发、干扰检测聚合 | 不做准入 |
| koordlet | 每台 GPU 节点 DaemonSet | cpuset 减核、PSI/CPI 采集、BE 压制 | 不做跨节点决策 |
| kube-scheduler | K8s 控制面 | Pod→Node 放置、拓扑打散、原生抢占（仅推理/训练） | 不做配额 |
| tidal-scheduler | `tidal-system` | 窗口判断、DRF 公平、headroom 门禁、决定入哪个 LQ | 不做配额记账、不做 Pod 放置 |
| tidal-runner | `tidal-system` | Job 渲染、下发、状态回写、重试、检查点 | 不 watch 全量 Pod |
| tidal-watchdog | `tidal-system` | SLO 采集、headroom 合成、patch CQ、紧急抢占 | 常态不直接删 Pod |

**安装顺序**（详见 §7）：Kueue/Koordinator 的 CRD 与控制器先于平台；平台先于租户 provisioning。Kueue 与 Koordinator 均以独立 Helm release 管理，**不作为平台 chart 的子 chart**，避免生命周期耦合；平台 chart 只创建 ClusterQueue/LocalQueue/SLO Config 等 CR（开关见 §2）。

### 1.5 网络流、端口与依赖

| 源 → 目标 | 端口/协议 | 用途 | 网络策略 |
|---|---|---|---|
| 浏览器 → ingress | 443/TLS | 控制台/OpenAPI | 允许公网/办公网 |
| ingress → console | 80 | 静态资源 | 集群内允许 |
| ingress → apiserver | 8000/HTTP | `/api/v1/*`、SSE | 集群内允许 |
| apiserver → PG | 5432/TCP | 任务/租户/审计/配额 | 仅 `tidal-system` |
| apiserver → Redis | 6379/TCP | 缓存/限流 | 仅 `tidal-system` |
| apiserver → MinIO | 9000/TCP | 预签名/产物元数据 | 仅 `tidal-system` |
| apiserver → scheduler | 8001/HTTP | 潮汐状态、队列视图 | 内部 mTLS 可选 |
| scheduler → runner | 8002/HTTP | launch/cancel/drain（JobLauncher 适配器） | 内部 |
| runner → kube-apiserver | 6443/TLS | Job CRUD、informer watch | 出站允许 |
| scheduler/watchdog → kube-apiserver | 6443/TLS | patch ClusterQueue、紧急抢占 | 出站允许 |
| watchdog → VictoriaMetrics | 8428/HTTP | PromQL 只读 | 出站允许 |
| Agent Pod → model-gateway | 8004/HTTP | OpenAI 兼容 | 租户 NetworkPolicy 白名单 |
| Agent Pod → mcp-gateway | 8005/HTTP | MCP JSON-RPC | 租户白名单 |
| Agent Pod → MinIO | 9000/TCP | checkpoint/artifacts | 租户白名单 |
| Agent Pod → DNS | 53/UDP+TCP | 解析 | 租户白名单 |
| Agent Pod → 其他租户/公网 | — | 默认拒绝 | default-deny egress |
| Agent Pod → runner | 8002/HTTP | 30s 心跳 | 租户白名单（仅 `/internal/v1/heartbeat`） |
| 推理 Pod → Prometheus | 被 scrape | vLLM/DCGM 指标 | 监控命名空间 |

**关键隔离规则**：租户 namespace 默认 deny-all（ingress+egress），仅放行 DNS、model-gateway、mcp-gateway、MinIO、runner 心跳；所有外部业务系统访问经 mcp-gateway 代理，凭据不下发沙箱。

### 1.6 命名空间、RBAC 与租户 provisioning

| 对象 | 创建者 | 内容 |
|---|---|---|
| `tidal-system` | Helm | 6 服务、console、ingress、ServiceAccount、RBAC |
| `kueue-system` / `koordinator-system` | 各自 Helm release | 控制器、webhook、RBAC |
| `monitoring` | 监控栈 | VictoriaMetrics/Grafana/Alertmanager/Loki/ServiceMonitor |
| `tidal-u-<uid>` / `tidal-t-<team>` | `scripts/provision-tenants.sh` 或 Job | ResourceQuota、LimitRange、NetworkPolicy、SA `tidal-agent`、Role/RoleBinding、LocalQueue |
| `tidal-loadgen` | loadgen real 模式临时创建 | 压测专用 ns + LocalQueue，任务结束清理 |

租户 provision 的幂等流程：`namespace`（server-side apply）→ `ResourceQuota`（cpu/mem/pods≤max_concurrent*2/pvc）→ `LimitRange`（默认 2c/4Gi，强制 requests=limits + BE label）→ `NetworkPolicy`（default-deny + 白名单）→ `ServiceAccount` + 最小 Role → `LocalQueue`（指向 `tidal-cq`）。脚本支持 `--tenant`、`--all`、`--dry-run`，失败回滚该租户全部对象。

### 1.7 K8s 对象约定（绑定 01a §10）

| 对象 | 名称/取值 | 备注 |
|---|---|---|
| PriorityClass | `training=1000000`、`inference=500000`、`tidal-agent=100`、`tidal-agent-spot=50` | spot 仅 `Never`，供用户显式选择（D-013 训练最高） |
| RuntimeClass | `gvisor`（handler `runsc`）；`kata` 可选但 P0 不默认 | 仅不可信任务类型使用 gvisor |
| ClusterQueue | `tidal-cq`，cohort `tidal`，`nominalQuota` 夜间 20000 vCPU/40TiB/12000 pods | `stopPolicy` 窗口内 `None`，窗口外 `HoldAndDrain` |
| LocalQueue | `tidal-lq`（每租户） | 指向 `tidal-cq` |
| Job | `tidal-<task_id[:8]>` | `ttl=3600`、`backoffLimit=0`、`activeDeadlineSeconds=2*est` |
| Job labels | `tidal.io/tenant`、`tidal.io/task-id`、`tidal.io/task-type`、`tidal.io/managed-by=tidal` | runner informer 的 label selector |
| Pod | `requests=limits`、`runtimeClassName=gvisor`、`nodeSelector tidal.io/agent-allowed=true` | Guaranteed QoS；BE 标签由 LimitRange 注入 |
| 每租户配额 | ResourceQuota + LimitRange + NetworkPolicy + SA | 见 §1.6 |
| 清理 | Job TTL 1h；Pod GC 阈值 5000；`podReplacementPolicy=Failed` | 控制 etcd 写放大 |

---

## 2. Helm Chart 设计

### 2.1 目录结构

```text
deploy/helm/tidal-agent/
├── Chart.yaml                  # apiVersion v2, version 0.1.0, appVersion 0.1.0
├── values.yaml                 # 唯一默认值源（结构见 §2.2）
├── values.schema.json          # 机器可校验的 values 契约（TDD 断言）
├── README.md                   # 安装/升级/回滚（允许的 README）
├── templates/
│   ├── _helpers.tpl
│   ├── namespace.yaml
│   ├── serviceaccount-rbac.yaml
│   ├── configmap-platform.yaml
│   ├── secret-platform.yaml
│   ├── deployment-apiserver.yaml
│   ├── deployment-scheduler.yaml
│   ├── deployment-runner.yaml
│   ├── deployment-watchdog.yaml
│   ├── deployment-model-gateway.yaml
│   ├── deployment-mcp-gateway.yaml
│   ├── deployment-console.yaml
│   ├── service-platform.yaml          # 多文档：7 个 Service
│   ├── ingress.yaml
│   ├── priorityclass.yaml
│   ├── runtimeclass-gvisor.yaml
│   ├── clusterqueue.yaml
│   ├── localqueue-system.yaml
│   ├── networkpolicy-platform.yaml
│   ├── poddisruptionbudget.yaml
│   ├── servicemonitor.yaml
│   ├── hpa.yaml                       # 可选，默认关闭
│   ├── migration-job.yaml             # 一次性 Alembic 迁移（helm hook 或手工 apply）
│   ├── provisioning-job.yaml          # 可选：租户批量 provisioning
│   ├── NOTES.txt
│   └── tests/test-connection.yaml     # helm test
└── charts/                            # 可选子 chart 缓存（pg/redis/minio）
```

### 2.2 `values.yaml` 完整结构

```yaml
global:
  imageRegistry: registry.internal/tidal
  imagePullSecrets: [tidal-registry]
  imagePullPolicy: IfNotPresent
  timezone: Asia/Shanghai
  environment: prod                 # dev | staging | prod
  nodePool: tidal-system
  commonLabels:
    app.kubernetes.io/part-of: tidal-agent
    app.kubernetes.io/managed-by: Helm
  podSecurityContext:
    runAsNonRoot: true
    seccompProfile: {type: RuntimeDefault}

images:                             # 镜像与 tag 分离，生产用 digest 锁定
  apiserver:     {repository: tidal-agent/apiserver,     tag: "0.1.0", digest: ""}
  scheduler:     {repository: tidal-agent/scheduler,     tag: "0.1.0", digest: ""}
  runner:        {repository: tidal-agent/runner,        tag: "0.1.0", digest: ""}
  watchdog:      {repository: tidal-agent/watchdog,      tag: "0.1.0", digest: ""}
  modelGateway:  {repository: tidal-agent/model-gateway, tag: "0.1.0", digest: ""}
  mcpGateway:    {repository: tidal-agent/mcp-gateway,   tag: "0.1.0", digest: ""}
  console:       {repository: tidal-agent/console,       tag: "0.1.0", digest: ""}

apiserver:
  enabled: true
  replicas: 2
  image: {repository: "", tag: "", digest: ""}   # 空则回落 images.apiserver
  resources:
    requests: {cpu: 500m, memory: 1Gi}
    limits:   {cpu: 2,    memory: 2Gi}
  env:
    TIDAL_PG_DSN: {secretKeyRef: {name: tidal-platform, key: pg-dsn}}
    TIDAL_REDIS_URL: {secretKeyRef: {name: tidal-platform, key: redis-url}}
    TIDAL_S3_ENDPOINT: {secretKeyRef: {name: tidal-platform, key: s3-endpoint}}
    TIDAL_OIDC_ISSUER: ""
    TIDAL_DEV_AUTH_SECRET: {secretKeyRef: {name: tidal-platform, key: dev-auth-secret}}
    TIDAL_SCHEDULER_URL: "http://tidal-scheduler:8001"
  podAntiAffinity: hard
  service: {type: ClusterIP, port: 8000}
  probes: {liveness: /healthz, readiness: /readyz}

scheduler:
  enabled: true
  replicas: 2
  resources:
    requests: {cpu: 500m, memory: 512Mi}
    limits:   {cpu: 2,    memory: 1Gi}
  env:
    TIDAL_PG_DSN: {secretKeyRef: {name: tidal-platform, key: pg-dsn}}
    TIDAL_REDIS_URL: {secretKeyRef: {name: tidal-platform, key: redis-url}}
    TIDAL_SCHEDULE_INTERVAL_S: "5"
    TIDAL_BATCH_MAX: "500"
    TIDAL_THETA_START: "0.25"
    TIDAL_THETA_STOP: "0.15"
    TIDAL_TP8_THETA_START: "0.35"
    TIDAL_DENSITY_CAP_PER_NODE: "96"
    TIDAL_RUNNER_URL: "http://tidal-runner:8002"
    TIDAL_KUEUE_ENABLED: "true"
  leaderElection: {enabled: true, leaseName: tidal-scheduler-leader}
  service: {port: 8001}

runner:
  enabled: true
  replicas: 2
  resources:
    requests: {cpu: 500m, memory: 1Gi}
    limits:   {cpu: 2,    memory: 2Gi}
  env:
    TIDAL_PG_DSN: {secretKeyRef: {name: tidal-platform, key: pg-dsn}}
    TIDAL_S3_ENDPOINT: {secretKeyRef: {name: tidal-platform, key: s3-endpoint}}
    TIDAL_LAUNCHER: "k8s"            # k8s | fake（loadgen 无集群模式）
    TIDAL_JOB_TTL_S: "3600"
    TIDAL_MAX_ATTEMPTS: "3"
    TIDAL_DENSITY_CAP_PER_NODE: "48"
  leaderElection: {enabled: true, leaseName: tidal-runner-leader}
  service: {port: 8002}

watchdog:
  enabled: true
  replicas: 2
  resources:
    requests: {cpu: 250m, memory: 512Mi}
    limits:   {cpu: 1,    memory: 1Gi}
  env:
    TIDAL_WATCHDOG_INTERVAL_S: "30"
    TIDAL_THETA_START: "0.25"
    TIDAL_THETA_STOP: "0.15"
    TIDAL_STOP_STREAK: "2"
    TIDAL_METRICS_URL: "http://victoriametrics.monitoring:8428"
    TIDAL_KUEUE_ENABLED: "true"
    TIDAL_WATCHDOG_SHADOW_MODE: "false"   # 灰度期 true，只观测不动作
  leaderElection: {enabled: true, leaseName: tidal-watchdog-leader}
  service: {port: 8003}

modelGateway:
  enabled: true
  replicas: 2
  resources:
    requests: {cpu: 1, memory: 2Gi}
    limits:   {cpu: 4, memory: 4Gi}
  env:
    TIDAL_REDIS_URL: {secretKeyRef: {name: tidal-platform, key: redis-url}}
    TIDAL_MODEL_ENDPOINTS_CONFIG: /etc/tidal/endpoints.yaml
  endpoints:
    - name: deepseek-v4.1-flash-1017
      baseUrl: http://llm-inference.inference.svc.cluster.local:8000/v1
      apiKeyEnv: TIDAL_MODEL_API_KEY       # 占位：由 Secret 注入真实值
      models: [deepseek-v4.1-flash-1017]
      weight: 100
      timeoutSeconds: 600
    - name: deepseek-v4.1-flash-1017-canary
      baseUrl: http://llm-inference-canary.inference.svc.cluster.local:8000/v1
      apiKeyEnv: TIDAL_MODEL_API_KEY
      models: [deepseek-v4.1-flash-1017]
      weight: 0                            # 占位，灰度时调权重
      timeoutSeconds: 600
  rateLimit: {defaultRps: 20, defaultBurst: 40, redis: true}
  service: {port: 8004}
  serviceMonitor: {enabled: true, interval: 10s}

mcpGateway:
  enabled: true
  replicas: 2
  resources:
    requests: {cpu: 500m, memory: 1Gi}
    limits:   {cpu: 2,    memory: 2Gi}
  env:
    TIDAL_PG_DSN: {secretKeyRef: {name: tidal-platform, key: pg-dsn}}
    TIDAL_VAULT_ADDR: ""
    TIDAL_DEV_CREDENTIAL_KEY: {secretKeyRef: {name: tidal-platform, key: dev-credential-key}}
  service: {port: 8005}

console:
  enabled: true
  replicas: 2
  resources:
    requests: {cpu: 100m, memory: 128Mi}
    limits:   {cpu: 500m, memory: 256Mi}
  service: {port: 80}
  apiBaseUrl: /api

postgresql:
  mode: internal                    # internal | external
  external:
    host: ""
    port: 5432
    database: tidal
    existingSecret: tidal-pg-external
  internal:
    image: postgres:16
    replicas: 2                     # 主 + 备（或 CloudNativePG 3 实例）
    resources:
      requests: {cpu: "4", memory: 16Gi}
      limits:   {cpu: "8", memory: 32Gi}
    storage: {size: 500Gi, storageClass: local-nvme}
    auth: {database: tidal, username: tidal, existingSecret: tidal-pg}
    metrics: {enabled: true}

redis:
  mode: internal                    # internal | external
  external: {url: "", existingSecret: tidal-redis-external}
  internal:
    image: redis:7
    replicas: 3
    sentinel: {enabled: true}
    resources:
      requests: {cpu: 1, memory: 2Gi}
      limits:   {cpu: 2, memory: 4Gi}
    persistence: {size: 20Gi, storageClass: local-nvme}
    auth: {enabled: true, existingSecret: tidal-redis}

minio:
  mode: internal                    # internal | external
  external: {endpoint: "", existingSecret: tidal-s3-external}
  internal:
    image: minio/minio
    replicas: 4
    drivesPerNode: 4
    resources:
      requests: {cpu: 1, memory: 4Gi}
      limits:   {cpu: 2, memory: 8Gi}
    storage: {size: 1Ti, storageClass: local-nvme}
    buckets: [tidal-artifacts, tidal-checkpoints, tidal-logs]
    existingSecret: tidal-minio

kueue:
  enabled: true                     # false = 外部/既有 Kueue
  installCRs: true                  # chart 只创建 CR，不安装控制器
  clusterQueue:
    name: tidal-cq
    cohort: tidal
    nominalQuota: {cpu: "20000", memory: 40Ti, pods: "12000"}
    borrowingLimit: {cpu: "60000"}
    stopPolicy: HoldAndDrain        # 窗口开启时由 watchdog patch 为 None
  localQueue: {name: tidal-lq}
  preemption: {withinClusterQueue: LowerPriority}

koordinator:
  enabled: true                     # false = 外部/未安装
  installCRs: true                  # 创建 SLO Config，不安装 operator
  qosClass: BE
  cpuSuppressThresholdPercent: 78   # 实测标定区间 75-80

runtimeClasses:
  gvisor: {enabled: true, handler: runsc}
  kata:   {enabled: false, handler: kata}

priorityClasses:
  inference: 1000000
  training: 500000
  tidalAgent: 100
  tidalAgentSpot: 50

ingress:
  enabled: true
  className: nginx
  host: tidal.example.internal
  tls:
    enabled: true
    secretName: tidal-tls
    issuer: letsencrypt-internal   # cert-manager ClusterIssuer
  annotations:
    nginx.ingress.kubernetes.io/proxy-read-timeout: "3600"
    nginx.ingress.kubernetes.io/proxy-body-size: "32m"

serviceMonitor:
  enabled: true
  interval: 15s
  labels:
    prometheus: tidal

networkPolicy:
  enabled: true
  defaultDeny: true
  allowedEgress: [dns, model-gateway, mcp-gateway, minio, runner]

podDisruptionBudget:
  enabled: true
  minAvailable: 1

tenantProvisioning:
  enabled: false                    # 生产用 scripts/provision-tenants.sh；chart 可开 Job
  image: tidal-agent/provisioner:0.1.0
  concurrency: 20

nodeSelector: {tidal.io/control-plane: "true"}
tolerations: []
```

### 2.3 templates 清单与渲染规则

| 模板 | 渲染对象 | 关键断言（供 §8 测试） |
|---|---|---|
| `_helpers.tpl` | 名称/标签/镜像/环境变量片段 | 所有对象含 `app.kubernetes.io/name`、`instance`、`version` |
| `namespace.yaml` | Namespace `tidal-system` | 不覆盖已存在 ns（`helm.sh/resource-policy: keep`） |
| `serviceaccount-rbac.yaml` | SA + Role/RoleBinding | runner 仅 Job/Pod 的 get/list/watch/create/delete；scheduler 仅 ClusterQueue patch |
| `configmap-platform.yaml` | 非敏感环境配置 | 键全部 `TIDAL_` 前缀；包含阈值与密度默认 |
| `secret-platform.yaml` | PG/Redis/S3/dev secret 引用 | **不渲染明文**；支持 `existingSecret` |
| `deployment-*.yaml` | 7 个 Deployment | replicas/probes/resources/anti-affinity/securityContext 齐全；镜像非 `latest` |
| `service-platform.yaml` | 7 个 Service | 端口 8000–8005、80；selector 与 Deployment 标签一致 |
| `ingress.yaml` | Ingress | TLS secret、host、`/api` 与 `/` 路由 |
| `priorityclass.yaml` | 4 个 PriorityClass | 数值与 01a §10 一致；spot 为 `Never` |
| `runtimeclass-gvisor.yaml` | RuntimeClass | handler `runsc`；节点需预装 gVisor |
| `clusterqueue.yaml` | ClusterQueue + ResourceFlavor | `stopPolicy`、nominalQuota、cohort、preemption 策略 |
| `localqueue-system.yaml` | 系统 LocalQueue | 指向 `tidal-cq`；租户 LQ 由 provisioning 创建 |
| `networkpolicy-platform.yaml` | 平台 ns 策略 | 入站仅 ingress/monitoring；出站 PG/Redis/S3/K8s |
| `poddisruptionbudget.yaml` | PDB | 6 服务 minAvailable=1 |
| `servicemonitor.yaml` | ServiceMonitor ×7 | path `/metrics`、interval、labels 与 Prometheus selector 匹配 |
| `hpa.yaml` | HPA（可选） | 默认 `enabled: false`；仅对 apiserver/model-gateway 开放 |
| `migration-job.yaml` | Job（Alembic） | 单次执行、`backoffLimit=0`、失败即停 |
| `provisioning-job.yaml` | Job（可选） | 幂等、`backoffLimit=0`、失败可见 |
| `tests/test-connection.yaml` | helm test Pod | 逐个 `GET /healthz` 并退出非零 |

**渲染与发布规则**

1. 镜像 tag 必须来自 `images.*.tag` 或 digest；禁止 `latest`（values.schema.json 用 pattern 拒绝）。
2. 所有 Pod 设置 `securityContext`（runAsNonRoot、readOnlyRootFilesystem、drop ALL）；平台服务允许写 `/tmp` emptyDir。
3. ConfigMap/Secret 变更通过 `checksum/config` 注解触发滚动更新。
4. 生产 release 名固定 `tidal-agent`，namespace `tidal-system`；禁止 `--force` 升级。
5. `helm template` 必须可离线渲染（不依赖集群查询）。

---

## 3. Kustomize overlays

### 3.1 目录与组合方式

```text
deploy/kustomize/
├── base/
│   ├── kustomization.yaml          # helmCharts: tidal-agent, valuesFile: values-base.yaml
│   └── values-base.yaml            # 从 chart 默认值派生，仅保留结构
└── overlays/
    ├── dev/
    │   ├── kustomization.yaml      # helmChart valuesInline + patch
    │   └── patches/…
    ├── staging/
    └── prod/
```

base 使用 Kustomize 的 `helmCharts` inflation（`helmGlobals.chartHome: ../../helm`），overlay 通过 `valuesInline` 覆盖。禁止在 overlay 里复制整份 Deployment；只允许 JSON6902/strategic-merge patch 差异字段。

### 3.2 dev / staging / prod 差异表

| 维度 | dev | staging | prod |
|---|---|---|---|
| 副本（6 服务） | 1（scheduler/runner/watchdog 也 1） | 2 | 2（PG 主备、Redis 3、MinIO 4） |
| 认证 | HMAC mock token（`TIDAL_DEV_AUTH_SECRET`） | OIDC 测试 IdP | OIDC 生产 IdP + RBAC |
| PG | compose 本地 PG16 或 chart 单实例 | chart 主备（小规格 2c/8Gi） | 主备 4c/16Gi + 备份 |
| Redis | compose 单实例 | 3 节点 Sentinel | 3 节点 Sentinel + 持久化 |
| MinIO | compose 单实例 | 4 盘 | 4 盘 4×1TiB |
| 模型端点 | mock `/v1`（可选本地 vLLM） | `deepseek-v4.1-flash-1017` staging | `deepseek-v4.1-flash-1017` 生产 + canary 权重 |
| MCP | mock server | 内部测试业务系统 | 生产业务系统（Vault） |
| Ingress/TLS | 无（port-forward） | 内网 host + 自签 | 正式域名 + cert-manager |
| 资源 | requests 极小，limits 宽松 | 生产 50% | 生产 100% |
| NetworkPolicy | 关闭（便于调试） | 开启 | 开启 + egress gateway |
| Kueue | enabled=false 或单 CQ 小配额 | enabled=true，配额 10% | enabled=true，配额 100% |
| Koordinator | 关闭（无 GPU 节点） | 开启（预发 GPU 池） | 开启（全量 GPU 池） |
| ServiceMonitor | 关闭 | 开启 | 开启 |
| 日志 | DEBUG 全量 | INFO | INFO + 结构化 + 采样 |
| 灰度开关 | — | watchdog shadow=true | shadow 7 天后 false |

### 3.3 补丁策略

- `dev`：删除 PDB、去掉 anti-affinity、`TIDAL_WATCHDOG_SHADOW_MODE=true`、`TIDAL_KUEUE_ENABLED=false`。
- `staging`：副本=2、资源 50%、真实 OIDC 测试租户、ServiceMonitor 开启、watchdog 先 shadow。
- `prod`：全量资源、OIDC、TLS、NetworkPolicy、egress gateway、PDB、备份 CronJob、watchdog 实动。
- 任何 overlay 不允许修改 01a §10 的对象契约（PriorityClass 值、Job 命名、端口），测试会校验。

---

## 4. docker-compose 本地栈

### 4.1 服务清单与健康检查

| 服务 | 镜像 | 端口 | 健康检查 | 依赖 |
|---|---|---|---|---|
| `pg` | `postgres:16-alpine` | 5432 | `pg_isready -U tidal -d tidal` | — |
| `redis` | `redis:7-alpine` | 6379 | `redis-cli ping` | — |
| `minio` | `minio/minio` | 9000/9001 | `curl -f /minio/health/live` | — |
| `minio-init` | `minio/mc` | — | 一次性创建 bucket | minio healthy |
| `mailpit` | `axllent/mailpit` | 1025/8025 | HTTP `/api/v1/info` | — |
| `apiserver` | 本地 build | 8000 | `curl -f /healthz` | pg/redis/minio healthy |
| `scheduler` | 本地 build | 8001 | `/healthz` | pg/redis healthy |
| `runner` | 本地 build | 8002 | `/healthz` | pg/minio healthy |
| `watchdog` | 本地 build | 8003 | `/healthz` | pg/redis healthy；metrics mock 可选 |
| `model-gateway` | 本地 build | 8004 | `/healthz` | redis healthy |
| `mcp-gateway` | 本地 build | 8005 | `/healthz` | pg healthy |
| `console` | `node:22-alpine` | 5173 | Vite dev server ready | apiserver healthy |

### 4.2 依赖顺序（compose 语义）

```text
pg ─┐
redis ─┼─> apiserver ─┐
minio ─┘              ├─> console
       ├─> scheduler ─┤
       ├─> runner ────┤
       ├─> watchdog ──┤
       ├─> model-gateway
       └─> mcp-gateway
```

`depends_on` 使用 `condition: service_healthy`（不是仅 started）；`minio-init` 使用 `service_completed_successfully`。apiserver 启动前执行 `alembic upgrade head`（entrypoint 或 bootstrap），避免多服务并发迁移：迁移只在 apiserver 容器执行，其余服务等待其 healthy。

### 4.3 compose 关键片段

```yaml
x-app: &app
  build:
    context: ../../
    dockerfile: deploy/compose/Dockerfile
  working_dir: /app
  env_file: [.env]
  environment:
    PYTHONPATH: /app
    PYTHONUNBUFFERED: "1"
  volumes:
    - ../../platform:/app
    - uv-cache:/root/.cache/uv

services:
  pg:
    image: postgres:16-alpine
    environment: {POSTGRES_DB: tidal, POSTGRES_USER: tidal, POSTGRES_PASSWORD: tidal-dev}
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U tidal -d tidal"]
      interval: 3s
    volumes: [pg-data:/var/lib/postgresql/data]
  redis:
    image: redis:7-alpine
    command: ["redis-server", "--appendonly", "yes"]
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 3s
  minio:
    image: minio/minio
    command: ["server", "/data", "--console-address", ":9001"]
    environment: {MINIO_ROOT_USER: tidal, MINIO_ROOT_PASSWORD: tidal-dev-secret}
    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost:9000/minio/health/live"]
      interval: 5s
  minio-init:
    image: minio/mc
    depends_on: {minio: {condition: service_healthy}}
    entrypoint: >
      /bin/sh -c "mc alias set local http://minio:9000 tidal tidal-dev-secret &&
      mc mb --ignore-existing local/tidal-artifacts local/tidal-checkpoints local/tidal-logs"
  mailpit:
    image: axllent/mailpit
    ports: ["1025:1025", "8025:8025"]
  apiserver:
    <<: *app
    command: ["uv", "run", "sh", "-c", "alembic upgrade head && uvicorn services.apiserver.app:app --host 0.0.0.0 --port 8000 --reload"]
    ports: ["8000:8000"]
    healthcheck: {test: ["CMD-SHELL", "curl -fsS http://localhost:8000/healthz"], interval: 5s, timeout: 3s, retries: 20}
    depends_on:
      pg: {condition: service_healthy}
      redis: {condition: service_healthy}
      minio: {condition: service_healthy}
  scheduler:
    <<: *app
    command: ["uv", "run", "uvicorn", "services.scheduler.app:app", "--host", "0.0.0.0", "--port", "8001", "--reload"]
    ports: ["8001:8001"]
    healthcheck: {test: ["CMD-SHELL", "curl -fsS http://localhost:8001/healthz"], interval: 5s, timeout: 3s, retries: 20}
    depends_on: {apiserver: {condition: service_healthy}}
  runner:
    <<: *app
    command: ["uv", "run", "uvicorn", "services.runner.app:app", "--host", "0.0.0.0", "--port", "8002", "--reload"]
    ports: ["8002:8002"]
    healthcheck: {test: ["CMD-SHELL", "curl -fsS http://localhost:8002/healthz"], interval: 5s, timeout: 3s, retries: 20}
    depends_on: {apiserver: {condition: service_healthy}}
  watchdog:
    <<: *app
    command: ["uv", "run", "uvicorn", "services.watchdog.app:app", "--host", "0.0.0.0", "--port", "8003", "--reload"]
    ports: ["8003:8003"]
    healthcheck: {test: ["CMD-SHELL", "curl -fsS http://localhost:8003/healthz"], interval: 5s, timeout: 3s, retries: 20}
    depends_on: {apiserver: {condition: service_healthy}}
  model-gateway:
    <<: *app
    command: ["uv", "run", "uvicorn", "services.modelgateway.app:app", "--host", "0.0.0.0", "--port", "8004", "--reload"]
    ports: ["8004:8004"]
    healthcheck: {test: ["CMD-SHELL", "curl -fsS http://localhost:8004/healthz"], interval: 5s, timeout: 3s, retries: 20}
    depends_on: {redis: {condition: service_healthy}}
  mcp-gateway:
    <<: *app
    command: ["uv", "run", "uvicorn", "services.mcpgateway.app:app", "--host", "0.0.0.0", "--port", "8005", "--reload"]
    ports: ["8005:8005"]
    healthcheck: {test: ["CMD-SHELL", "curl -fsS http://localhost:8005/healthz"], interval: 5s, timeout: 3s, retries: 20}
    depends_on: {apiserver: {condition: service_healthy}}
  console:
    image: node:22-alpine
    working_dir: /app/console
    command: ["sh", "-c", "npm ci && npm run dev -- --host 0.0.0.0"]
    volumes: ["../../console:/app/console", "console-modules:/app/console/node_modules"]
    ports: ["5173:5173"]
    healthcheck: {test: ["CMD-SHELL", "wget -qO- http://localhost:5173 >/dev/null"], interval: 5s, timeout: 3s, retries: 20}
    depends_on: {apiserver: {condition: service_healthy}}
volumes: {pg-data: {}, uv-cache: {}, console-modules: {}}
```

### 4.4 `scripts/bootstrap.sh` 流程

```text
1. 预检：python>=3.12、uv、node>=20、docker compose v2、端口 5432/6379/9000/8000-8005/5173 未被占用
2. 环境：若 .env 不存在，从 .env.example 生成；用 openssl rand -hex 32 生成 TIDAL_DEV_AUTH_SECRET
3. 依赖：docker compose up -d pg redis minio mailpit；等待 healthy（超时 120s 报错退出）
4. 对象存储：docker compose run --rm minio-init（幂等创建三个 bucket）
5. 迁移：docker compose run --rm apiserver alembic upgrade head
6. 种子：python -m scripts.seed_dev --tenant dev --quota-profile dev（创建 tidal-u-dev、配额、管理员 token）
7. 调度对象：KUBECONFIG 可用时 scripts/provision-tenant.sh --tenant dev；不可用则跳过并提示
8. 启动：docker compose up -d apiserver scheduler runner watchdog model-gateway mcp-gateway console
9. 验证：轮询 7 个 /healthz + /readyz；console 5173 可访问
10. 输出：服务 URL、dev token、mailpit 地址；失败时保留日志并返回非零
```

要求：`--reset` 才会删除 volume；默认幂等（重复执行不重复造数据）；每一步失败显式输出命令与上下文；支持 `--no-console`、`--only-infra`。

---

## 5. 可观测性物料

### 5.1 指标命名、标签与基数纪律

**命名**：自有指标统一 `tidal_` 前缀；单位用 `_seconds`/`_bytes`/`_total`/`_ratio`；直方图暴露 `_bucket/_sum/_count`。

| 指标 | 类型 | 关键标签 | 来源 |
|---|---|---|---|
| `tidal_tasks_total` | counter | `state`、`task_type`、`tenant` | apiserver |
| `tidal_queue_depth` | gauge | `scope`（global/tenant）、`tenant` | scheduler |
| `tidal_queue_oldest_age_seconds` | gauge | `tenant` | scheduler |
| `tidal_scheduling_latency_seconds` | histogram | `result` | scheduler（QUEUED→ADMITTED） |
| `tidal_admission_total` | counter | `result`（admitted/rejected/window_closed/no_headroom） | scheduler |
| `tidal_preemption_total` | counter | `reason`（slo_redline/window_drain/manual/node_evict） | runner/watchdog |
| `tidal_checkpoint_total` | counter | `result` | runner |
| `tidal_headroom` | gauge | `pool`（default/tp8） | watchdog |
| `tidal_headroom_stale` | gauge | — | watchdog |
| `tidal_window_open` | gauge | — | scheduler |
| `tidal_window_next_transition_seconds` | gauge | `next_state` | scheduler |
| `tidal_llm_requests_total` | counter | `tenant`、`endpoint`、`model`、`code` | model-gateway |
| `tidal_llm_tokens_total` | counter | `tenant`、`model`、`kind`（prompt/completion） | model-gateway |
| `tidal_agent_cpu_cores` | gauge | `tenant`、`task_type` | runner（心跳聚合） |
| `tidal_agent_cpu_quota_cores` | gauge | `tenant` | apiserver |
| `tidal_tenant_quota_used` | gauge | `tenant`、`resource`（cpu_hours/tokens/concurrent） | apiserver |
| `tidal_tenant_quota_limit` | gauge | `tenant`、`resource` | apiserver |
| `tidal_tenant_drf_share` | gauge | `tenant` | scheduler |
| `tidal_tenant_drf_entitlement` | gauge | `tenant` | scheduler |
| `tidal_egress_denied_total` | counter | `tenant`、`reason` | egress gateway/CNI 适配 |
| `tidal_sandbox_violation_total` | counter | `tenant`、`kind` | runner（gVisor 事件） |
| `tidal_scheduler_leader` | gauge | `replica` | scheduler |
| `tidal_runner_leader` | gauge | `replica` | runner |

**基数纪律（CI 强制）**：`task_id`、`pod_name`、`trace_id`、`prompt_hash`、`job_name` 一律禁止进入 metric label；只允许进 exemplar、Loki structured metadata、trace。`tenant` 上限约 1 万，可接受；`model`、`endpoint`、`state` 均为有限枚举。CI 增加 lint：扫描 dashboard JSON/recording rules 的 label 使用。

### 5.2 Grafana 三张大盘（JSON 结构与面板清单）

三张盘共享变量 `$cluster`、`$tenant`、`$window`，但**不共享时间范围与刷新率**。JSON 顶层结构统一：

```json
{
  "uid": "tidal-cluster-inference",
  "title": "TidalAgent / 01 集群推理",
  "schemaVersion": 39,
  "refresh": "30s",
  "time": {"from": "now-6h", "to": "now"},
  "templating": {"list": [
    {"name": "cluster", "type": "query", "query": "label_values(up, cluster)"},
    {"name": "model", "type": "query", "query": "label_values(vllm:gpu_cache_usage_perc, model_name)"},
    {"name": "window", "type": "custom", "options": ["current", "last-night", "7d"]}
  ]},
  "panels": [
    {"id": 1, "type": "timeseries", "title": "TTFT p99", "targets": [{"expr": "tidal:inference_ttft_p99:5m", "legendFormat": "{{model_name}}"}]}
  ]
}
```

**盘一：集群推理大盘（SRE/推理 owner，刷新 30s，1h–7d）**

| 分区 | 面板 | PromQL/数据源 |
|---|---|---|
| 黄金信号 | TTFT p50/p95/p99 | `histogram_quantile(0.99, sum by (le, model_name) (rate(vllm:time_to_first_token_seconds_bucket[5m])))` |
| 黄金信号 | TPOT p99 | `histogram_quantile(0.99, sum by (le, model_name) (rate(vllm:inter_token_latency_seconds_bucket[5m])))` |
| 黄金信号 | 请求成功率 / 5xx 比例 | `sum(rate(tidal_llm_requests_total{code!~"5.."}[5m])) / sum(rate(tidal_llm_requests_total[5m]))` |
| 黄金信号 | QPS | `sum by (model) (rate(tidal_llm_requests_total[1m]))` |
| 容量 | 推理队列深度 | `sum by (model_name) (vllm:num_requests_waiting)` |
| 容量 | KV cache 使用率 | `max by (model_name) (vllm:gpu_cache_usage_perc)` |
| 容量 | 抢占速率 | `sum by (model_name) (rate(vllm:num_preemptions_total[5m]))` |
| GPU 硬件 | Tensor Core 活跃度 | `avg by (node) (DCGM_FI_PROF_TENSOR_UTIL_RATIO{gpu_pool="inference"})` |
| GPU 硬件 | 显存占用率 | `avg by (node) (1 - DCGM_FI_DEV_FB_FREE_BYTES / DCGM_FI_DEV_FB_CAPACITY_BYTES)` |
| GPU 硬件 | 功耗/降频 | `avg by (node)(DCGM_FI_DEV_BOARD_POWER_WATTS)/700`；`sum by(node)(rate(DCGM_FI_DEV_GPU_THERMAL_THROTTLE_SECONDS_TOTAL[5m]))` |
| GPU 硬件 | XID/ECC/NVLink 误码 | `DCGM_FI_DEV_XID_ERROR != 0`；`increase(DCGM_FI_DEV_ECC_DBE_VOL_TOTAL[10m]) > 0`；`sum by(node,gpu)(rate(DCGM_FI_DEV_NVLINK_CRC_FLIT_ERROR_TOTAL[5m])) > 0.1` |
| 节点压力 | CPU PSI / 内存 PSI | `rate(node_pressure_cpu_waiting_seconds_total[1m])`、`rate(node_pressure_memory_waiting_seconds_total[1m])` |
| 副本 | 期望/就绪副本 | `kube_deployment_status_replicas_ready{namespace="tidal-system"} / kube_deployment_spec_replicas{namespace="tidal-system"}` |
| 变更 | 24h Deployment/ConfigMap 变更 annotation | Grafana annotations（CI 写入） |

**盘二：潮汐调度大盘（平台 owner，刷新 10s，24h–30d）**

| 分区 | 面板 | PromQL/数据源 |
|---|---|---|
| 窗口 | 当前窗口开关 | `tidal_window_open`（state timeline：准入/暂停/紧急抢占三态） |
| 窗口 | 距下次切换倒计时 | `tidal_window_next_transition_seconds` |
| 窗口 | 手动覆盖标记 | `tidal_calendar_override{mode!="auto"}` |
| Headroom | headroom 时序 + θ_start/θ_stop 参考线 | `tidal_headroom{pool="default"}`、`tidal_headroom{pool="tp8"}`；常量线 0.25/0.15/0.35 |
| Headroom | 数据新鲜度 | `tidal_headroom_stale` |
| 队列 | 排队数（全局/按租户/按类型） | `sum(tidal_queue_depth{scope="global"})`；`sum by (tenant)(tidal_queue_depth)`；`sum by (task_type)(tidal_queue_depth)` |
| 队列 | 排队时长 p50/p95/p99、最老任务年龄 | `histogram_quantile(0.95, sum by(le)(rate(tidal_queue_wait_seconds_bucket[5m])))`；`max by(tenant)(tidal_queue_oldest_age_seconds)` |
| 吞吐 | 准入/完成/失败速率 | `sum(rate(tidal_admission_total{result="admitted"}[1m]))`；`sum(rate(tidal_tasks_total{state="SUCCEEDED"}[5m]))`；`sum(rate(tidal_tasks_total{state="FAILED"}[5m]))` |
| 抢占 | 每分钟抢占次数与原因 | `sum by(reason)(rate(tidal_preemption_total[5m]))*60` |
| 抢占 | checkpoint 成功/失败率 | `sum(rate(tidal_checkpoint_total{result="ok"}[10m])) / sum(rate(tidal_checkpoint_total[10m]))` |
| 抢占 | 恢复耗时 p95 | `histogram_quantile(0.95, sum by(le)(rate(tidal_resume_seconds_bucket[5m])))` |
| 排空 | drain 进度/剩余 Pod | `sum(tidal_tasks_total{state="RUNNING",draining="true"})`；`sum(tidal_pods_running{phase="draining"})` |
| 成本 | token/s、CPU·h/h、折算 RMB/h | `sum(rate(tidal_llm_tokens_total[1h]))`；`sum(rate(tidal_agent_cpu_seconds_total[1h]))/3600`；乘单价 recording rule |

**盘三：租户大盘（员工/团队 lead，刷新 60s，7d–90d）**

| 分区 | 面板 | PromQL/数据源 |
|---|---|---|
| 配额 | 并发使用/上限 | `tidal_tenant_quota_used{resource="concurrent"} / tidal_tenant_quota_limit{resource="concurrent"}` |
| 配额 | 今日 CPU·h / token 与预测耗尽 | `tidal_tenant_quota_used{resource="cpu_hours"}`；`predict_linear(..., 6*3600)` |
| 我的任务 | 运行/排队/完成/失败 | `sum by(state)(tidal_tasks_total{tenant="$tenant"})` |
| 质量 | 成功率、一次通过率、人工接管率 | `sum(rate(tidal_tasks_total{tenant="$tenant",state="SUCCEEDED"}[1d])) / sum(rate(tidal_tasks_total{tenant="$tenant"}[1d]))` |
| 效率 | 任务时长 p50/p95、排队 p95 | `histogram_quantile(0.95, sum by(le)(rate(tidal_task_duration_seconds_bucket{tenant="$tenant"}[1h])))` |
| 公平性 | DRF 实得 vs 应得份额 | `tidal_tenant_drf_share{tenant="$tenant"} / tidal_tenant_drf_entitlement{tenant="$tenant"}` |
| 异常 | 外联被拒、凭据刷新失败、沙箱拦截 | `sum(rate(tidal_egress_denied_total{tenant="$tenant"}[1h]))`；`sum(rate(tidal_sandbox_violation_total{tenant="$tenant"}[1h]))` |

三张盘均输出为 `deploy/grafana/dashboards/*.json`，由 ConfigMap `grafana-dashboards` 挂载；CI 校验：panel id 唯一、datasource 存在、每个 target 的 `expr` 非空、无禁用高基数 label。

### 5.3 Prometheus 告警规则

文件：`deploy/prometheus/rules/tidal-slo.yaml`、`tidal-headroom.yaml`、`tidal-queue.yaml`、`tidal-preemption.yaml`、`tidal-abuse.yaml`、`tidal-platform.yaml`。

**Recording rules（先聚合，告警只引用稳定指标）**

```yaml
groups:
- name: tidal-recording
  interval: 30s
  rules:
  - record: tidal:inference_ttft_p99:5m
    expr: histogram_quantile(0.99, sum by (le, model_name) (rate(vllm:time_to_first_token_seconds_bucket[5m])))
  - record: tidal:inference_tpot_p99:5m
    expr: histogram_quantile(0.99, sum by (le, model_name) (rate(vllm:inter_token_latency_seconds_bucket[5m])))
  - record: tidal:llm_error_ratio:5m
    expr: sum(rate(tidal_llm_requests_total{code=~"5.."}[5m])) / clamp_min(sum(rate(tidal_llm_requests_total[5m])), 1)
  - record: tidal:checkpoint_failure_ratio:10m
    expr: sum(rate(tidal_checkpoint_total{result="failed"}[10m])) / clamp_min(sum(rate(tidal_checkpoint_total[10m])), 1)
```

**核心告警**

```yaml
groups:
- name: tidal-slo
  rules:
  - alert: InferenceTTFTBreach
    expr: tidal:inference_ttft_p99:5m > 1.5
    for: 5m
    labels: {severity: P0, service: inference}
    annotations: {summary: "TTFT p99 超过交互式 SLO 红线 1.5s", runbook: "runbook#slo-breach"}
  - alert: InferenceTPOTBreach
    expr: tidal:inference_tpot_p99:5m > 0.12
    for: 5m
    labels: {severity: P0, service: inference}
  - alert: ErrorBudgetBurnFast
    expr: tidal:llm_error_ratio:5m > (14.4 * 0.005)
    for: 2m
    labels: {severity: P0, service: inference}
    annotations: {summary: "错误预算 1h 燃烧率 > 14.4x，立即暂停准入并紧急抢占"}

- name: tidal-headroom
  rules:
  - alert: HeadroomLow
    expr: (tidal_headroom{pool="default"} < 0.15) and on() (tidal_window_open == 1)
    for: 2m
    labels: {severity: P1, service: watchdog}
    annotations: {summary: "headroom 低于 θ_stop=0.15（窗口内），准入应已暂停"}
  - alert: HeadroomStale
    expr: tidal_headroom_stale == 1
    for: 2m
    labels: {severity: P1, service: watchdog}
    annotations: {summary: "headroom 数据过期，watchdog 已 fail-closed 暂停准入"}
  - alert: HeadroomCriticallyLow
    expr: (tidal_headroom{pool="default"} < 0.10) and on() (tidal_window_open == 1)
    for: 1m
    labels: {severity: P0, service: watchdog}
    annotations: {summary: "headroom < 0.10，触发紧急抢占"}

- name: tidal-queue
  rules:
  - alert: QueueBacklog
    expr: (sum(tidal_queue_depth{scope="global"}) > 5000) and on() (tidal_window_open == 1)
    for: 10m
    labels: {severity: P1, service: scheduler}
    annotations: {summary: "窗口内全局排队 > 5000，检查准入速率与 headroom"}
  - alert: QueueStarvation
    expr: max by (tenant) (tidal_queue_oldest_age_seconds) > 3600
    for: 15m
    labels: {severity: P2, service: scheduler}
    annotations: {summary: "存在租户队首任务等待 > 1h，检查 DRF/老化"}

- name: tidal-preemption
  rules:
  - alert: PreemptionStorm
    expr: sum(rate(tidal_preemption_total[5m])) * 60 > 12
    for: 5m
    labels: {severity: P1, service: runner}
    annotations: {summary: "抢占风暴（>12 次/分），检查 headroom 抖动或节点压力"}
  - alert: CheckpointFailureHigh
    expr: tidal:checkpoint_failure_ratio:10m > 0.05
    for: 10m
    labels: {severity: P1, service: runner}
    annotations: {summary: "checkpoint 失败率 > 5%，抢占恢复率将受损"}
  - alert: PreemptionRecoveryLow
    expr: sum(rate(tidal_resume_total{result="ok"}[30m])) / clamp_min(sum(rate(tidal_resume_total[30m])), 1) < 0.99
    for: 30m
    labels: {severity: P1, service: runner}

- name: tidal-abuse
  rules:
  - alert: MiningSuspectCpuFullZeroLLM
    expr: |
      (avg by (tenant) (tidal_agent_cpu_cores / clamp_min(tidal_agent_cpu_quota_cores, 1)) > 0.90)
      and on (tenant)
      (sum by (tenant) (rate(tidal_llm_requests_total[15m])) == 0)
    for: 15m
    labels: {severity: P1, service: security}
    annotations: {summary: "疑似挖矿：CPU 持续满载且 15 分钟零 LLM 调用"}

- name: tidal-platform
  rules:
  - alert: TidalServiceDown
    expr: up{job=~"tidal-.*"} == 0
    for: 2m
    labels: {severity: P0}
  - alert: PGPrimaryDown
    expr: pg_up == 0
    for: 1m
    labels: {severity: P0, service: postgresql}
  - alert: RedisDown
    expr: redis_up == 0
    for: 2m
    labels: {severity: P1, service: redis}
  - alert: SchedulerLeaderLost
    expr: sum(tidal_scheduler_leader) == 0
    for: 1m
    labels: {severity: P0, service: scheduler}
  - alert: WatchdogStale
    expr: tidal_headroom_stale == 1
    for: 5m
    labels: {severity: P1, service: watchdog}
  - alert: KueueStoppedUnexpectedly
    expr: (tidal_window_open == 1) and on() (kueue_cluster_queue_active{name="tidal-cq"} == 0)
    for: 3m
    labels: {severity: P1, service: kueue}
```

阈值按 SLO 层级参数化：交互式 TTFT p99 1.5s、会话式 3s、批处理 60s；示例中的 1.5s 为交互式红线，生产用 `tidal_slo_ttft_p99_seconds{tier}` 注入而非硬编码。

**告警与窗口状态耦合**：`QueueBacklog`、`NoAdmission` 在 `tidal_window_open == 0` 时被抑制（窗口关闭时排队是预期行为）；`WatchdogStale` 抑制 `HeadroomLow`（数据过期时报告数据源故障而非容量不足）。告警分级：P0 电话+IM（5 分钟响应）、P1 IM+工单（30 分钟）、P2 工单（1 工作日）、P3 仅大盘。

### 5.4 ServiceMonitor / PodMonitor

```yaml
apiVersion: monitoring.coreos.com/v1
kind: ServiceMonitor
metadata:
  name: tidal-apiserver
  namespace: monitoring
  labels: {prometheus: tidal}
spec:
  namespaceSelector: {matchNames: [tidal-system]}
  selector: {matchLabels: {app.kubernetes.io/name: tidal-apiserver}}
  endpoints:
    - port: http
      path: /metrics
      interval: 15s
      scrapeTimeout: 10s
      relabelings:
        - {sourceLabels: [__meta_kubernetes_pod_node_name], targetLabel: node}
```

- 6 服务 + console 各一个 ServiceMonitor（console 只暴露 nginx stub_status 可选）。
- Agent Pod 用 **PodMonitor**（`namespaceSelector.any: true`）但 **只抓取 `/metrics` 且丢弃 `pod`/`container` 标签**，防止 Pod churn 造成序列爆炸；实际采集间隔 30s。
- kube-state-metrics、node-exporter、DCGM-exporter 用独立 ServiceMonitor；DCGM 保留 `node/gpu/UUID/modelName`，禁止 Pod 标签写入时序库。
- 生产采用 VictoriaMetrics Operator 的 `VMPodScrape`/`VMServiceScrape` 等价物，或 Prometheus Operator 兼容 CRD；YAML 结构保持一致。

### 5.5 Loki 标签规范与日志分层

**标签（低基数）**：`cluster`、`namespace`、`app`、`level`、`task_type`、`window_id`。
**structured metadata（高基数，不建索引）**：`task_id`、`trace_id`、`pod_name`、`attempt`、`tenant_uid`。
**禁止**：`task_id`/`pod_name`/`trace_id` 作为 stream label（一万任务 = 一万流）。

| 日志类型 | 采集 | 保留 | 量级 |
|---|---|---|---|
| Agent 结构化事件（阶段/工具/LLM 摘要） | 全量 JSON → Loki | 30d | ~200 GB/d |
| Agent stdout | ERROR/WARN 全量 + INFO 1% 采样 | 7d | ~80 GB/d |
| 控制面服务日志 | 全量结构化 | 30d | ~5 GB/d |
| 推理服务日志 | 全量 | 30d | ~10 GB/d |
| 审计日志 | 全量、独立 bucket/对象存储 | 3y | 极小 |

Loki 配置：单二进制 `-target=all` 起步，超过 500 GB/d 再拆 microservices；`limits_config` 按租户设置 `max_streams_per_user`、`max_query_series`、`ingestion_rate_mb`；查询用 `{namespace="tidal-u-123"} | json | task_id="..."`，不依赖标签。

### 5.6 OpenTelemetry 追踪接入点

追踪结构为 **task → step → llm_call/tool_call** 三层嵌套；一次任务可能数百 span。采用 tail-based 采样：失败任务与耗时 >p99 全留，成功任务 5–10%，每个任务保留根 span 与所有 LLM 调用的摘要属性（不含完整 prompt）。

| 接入点 | span 名称 | 关键属性 |
|---|---|---|
| apiserver HTTP 中间件 | `http.server.request` | `http.method`、`http.route`、`tidal.tenant`、`tidal.task_id` |
| apiserver → scheduler | `tidal.scheduler.call` | `rpc.method`、`rpc.status` |
| scheduler 调度周期 | `tidal.schedule.cycle` | `admitted`、`headroom`、`window_open`、`batch_size` |
| runner Job 下发 | `tidal.job.launch` | `k8s.job`、`k8s.namespace`、`task_type` |
| runner 状态回写 | `tidal.job.status` | `from_state`、`to_state`、`attempt` |
| runner 心跳聚合 | `tidal.heartbeat` | `step`、`cpu_seconds`、`tokens` |
| agent-runtime 任务 | `task.run` | `task_id`、`tenant`、`task_type`、`window_id` |
| agent-runtime 步骤 | `step.*`（plan/tool_call/llm_call/code_exec/review/artifact_upload） | `step.index`、`step.name` |
| agent-runtime LLM | `step.llm_call` | `gen_ai.request.model`、`gen_ai.usage.input_tokens`、`gen_ai.usage.output_tokens`（自有 schema 映射） |
| model-gateway 上游 | `llm.upstream` | `endpoint`、`model`、`http.status`、`tokens`、`latency_ms` |
| mcp-gateway 工具 | `mcp.tool_call` | `server`、`tool`、`tool_uid_hash`、`status` |

传播：W3C `traceparent`/`tracestate`；apiserver 生成根 trace，经 task 元数据传给 runner，runner 注入 Job annotation，agent-runtime 启动时恢复 context；model-gateway 透传给推理服务（vLLM 支持 OTel）。OTel Collector 以 DaemonSet（节点侧）+ Deployment（网关侧）两级部署，导出到 Tempo/Jaeger 后端。

### 5.7 Alertmanager 路由与抑制

```yaml
route:
  receiver: default
  group_by: [cluster, service, severity]
  group_wait: 30s
  group_interval: 5m
  repeat_interval: 4h
  routes:
    - {matchers: [severity="P0"], receiver: pager, repeat_interval: 1h}
    - {matchers: [severity="P1"], receiver: oncall-im, repeat_interval: 4h}
    - {matchers: [severity="P2"], receiver: ticket, repeat_interval: 24h}
inhibit_rules:
  - {source_matchers: [alertname="TidalClusterDown"], target_matchers: [severity=~"P0|P1"], equal: [cluster]}
  - {source_matchers: [alertname="InferenceTTFTBreach"], target_matchers: [alertname=~"TidalTaskFailed|TidalTaskSlow"], equal: [cluster]}
  - {source_matchers: [alertname="NodeNotReady"], target_matchers: [severity=~"P1|P2"], equal: [node]}
  - {source_matchers: [alertname="HeadroomStale"], target_matchers: [alertname="HeadroomLow"], equal: [cluster]}
  - {source_matchers: [alertname="MaintenanceSilence"], target_matchers: [severity=~"P1|P2"]}
```

抑制原则：根因告警抑制下游噪声；窗口关闭时抑制队列类告警；节点级告警抑制其上 Pod 级告警。另设“告警 SLI”：每周统计 P0 precision（真实需人工介入比例），<50% 时调整阈值或抑制规则。

---

## 6. 万级压测方案（US-020，`scripts/loadgen`）

### 6.1 验收目标

| 指标 | 目标 | 口径 |
|---|---|---|
| 排队规模 | 10,000 任务同时 QUEUED | PG 队列深度连续 10 分钟 ≥10k |
| 运行规模 | 1,000 任务同时 RUNNING | fake 时钟或真实集群 Pod 数 |
| 注入速率 | 设计峰值 1.7 任务/s，支持 3× 余量 = **5.1/s** | 到达过程按 Poisson，5 分钟滑动平均 |
| 调度延迟 | **p95 < 10s**，p99 < 30s | `TaskEvent` QUEUED→ADMITTED 时间差 |
| 无丢任务 | 提交数 = 终态 + 在途 + 排队；重复 Job = 0 | 每 60s 对账，结束时强校验 |
| 抢占恢复率 | **≥99%**，恢复 p95 < 120s | 注入抢占后从 checkpoint 恢复并成功 |
| 控制面健康 | apiserver p99 < 1s；scheduler 周期 p95 < 5s；PG 连接 < 80% | 压测期间 Prometheus |
| 推理干扰 | TPOT p99 劣化 <10%（真实集群模式） | 与基线对比 |

### 6.2 目录与模块

```text
scripts/loadgen/
├── __init__.py
├── cli.py                 # argparse：scenario/mode/duration/seed/report
├── model.py               # frozen dataclass：LoadProfile、ArrivalPlan、LoadTask、RunResult
├── generator.py           # 纯函数：到达时间表、任务属性分布、租户分布
├── submitter.py           # 异步提交（幂等键、并发度、重试）
├── fake_launcher.py       # 实现 JobLauncher 协议，虚拟时钟生命周期
├── fault_injection.py     # 抢占/失败/延迟注入（可复现随机）
├── collector.py           # DB + Prometheus 指标采集与对账
├── report.py              # 生成 Markdown/JSON 容量报告
├── scenarios/
│   ├── 10k-steady.yaml    # 10k 排队 + 1k 运行，1.7/s
│   ├── 5x-burst.yaml      # 5.1/s 峰值 ×3 余量
│   └── preemption.yaml    # 高频抢占恢复
└── tests/                 # 见 §8 任务卡
```

**纯域逻辑（100% 单测）**：`ArrivalPlan` 生成、任务属性采样、对账不变量、百分位统计、报告聚合。I/O 层（HTTP、K8s、PG）只做薄适配，便于 fake。

### 6.3 负载模型与注入速率

- 租户分布：Zipf（约 200 个活跃租户，头部 10 个占 60%），验证 DRF 与老化。
- 任务类型：code_dev 30%、code_eval 30%、review 15%、doc 15%、data 10%。
- 资源：2 vCPU/4 GiB 为主（80%），10% 为 4c/8Gi，10% 为 1c/2Gi。
- 时长：对数正态，中位数 10 分钟；deadline 20% 设置。
- 到达：5 分钟 ramp 0→1.7/s，稳态 90 分钟（约 9,180 任务），尾部补足至 10k；另设 5 分钟 5.1/s 突发段验证 3× 余量。
- 运行规模控制：通过 Kueue nominalQuota / fake launcher 并发上限维持约 1,000 RUNNING。
- 可复现：`--seed` 固定随机源；同一 seed 的到达表哈希写入报告。

### 6.4 fake K8s 模式（无集群）

- runner 配置 `TIDAL_LAUNCHER=fake`，注入 `FakeJobLauncher`（实现 01a §6 `JobLauncher` 协议：`launch/cancel/signal_drain`）。
- 虚拟时钟：1 秒真实时间 = 可配置 N 秒任务时间（默认 10×），任务按分布完成；支持 `signal_drain` 后在下一个步骤边界返回“已检查点”。
- 故障注入：5% 可重试失败、2% 不可重试失败、按场景注入抢占；抢占后任务回到 QUEUED 并从 `checkpoint_step` 恢复。
- 仍使用真实 PG/Redis/apiserver/scheduler/runner 进程，验证队列、状态机、公平调度、恢复链路；只是不创建真实 Pod。
- 适用：CI、开发机、无 K8s 环境；不验证 apiserver/etcd 写放大与真实调度延迟。

### 6.5 真实集群模式

- 专用 namespace `tidal-loadgen` + LocalQueue `loadgen-lq` + ClusterQueue `loadgen-cq`（nominalQuota 有上限，避免影响生产）。
- 任务 label `tidal.io/loadgen=true`，nodeSelector 指向专用/可牺牲节点池（`tidal.io/loadgen-allowed=true`）；生产集群必须显式 `--allow-prod` 且带上限。
- 安全护栏：默认拒绝 context 名含 `prod`；压测前检查当前窗口（可在测试窗口强制 `force_open`）；结束后按 label 清理 Job/Pod/ns，保留报告。
- 采集：Prometheus（apiserver/etcd/scheduler/kueue/PG/Redis）+ PG 对账查询；推理 SLO 基线对比。
- 必须回答 research/02 §2.8.3 五问：apiserver 100 Pod/s 的 p99、Job 状态回写 p95、BE 压制后 TPOT 劣化、etcd fsync p99、Kueue 准入 p99。

### 6.6 指标采集与判定

**对账不变量（每 60s 与结束时）**

```text
submitted == SUCCEEDED + FAILED + CANCELLED + EXPIRED
           + QUEUED + ADMITTED + RUNNING + CHECKPOINTED + PREEMPTED
每个 task_id 至多一个活跃 Job；idempotency_key 重复提交不产生新任务
checkpoint_uri 非空的 PREEMPTED 任务恢复时 step 单调不减
```

**采集项**

| 类别 | 指标 |
|---|---|
| 提交 | 成功/失败/重试次数、端到端提交延迟 |
| 调度 | QUEUED→ADMITTED p50/p95/p99、ADMITTED→RUNNING p95、批量大小分布 |
| 队列 | 全局/租户深度、最老任务年龄、DRF 份额偏差 |
| 执行 | 完成/失败/取消/过期、时长 p50/p95、token 与 CPU·h |
| 抢占 | 次数、原因、checkpoint 成功/失败、恢复耗时、恢复成功率 |
| 控制面 | apiserver QPS/延迟/429、etcd fsync、scheduler 周期、Kueue 准入延迟、PG 连接/慢查询 |
| 推理 | TTFT/TPOT p99、队列深度、KV cache（真实模式） |

**判定**：任一一票否决项（丢任务、重复执行、调度 p95≥10s、恢复率<99%、控制面 5xx>1%）即失败；报告给出 PASS/FAIL 与证据链接。

### 6.7 容量报告模板

`report.py` 输出 `reports/loadgen-<scenario>-<timestamp>.md` 与同名 JSON，结构：

```markdown
# TidalAgent 容量报告：<scenario>
- 时间 / 环境 / commit / seed / 模式（fake|real）
- 配置：租户数、任务数、到达率、运行上限、窗口状态、资源配额

## 1. 结论
PASS/FAIL；一句话结论；与上次基线对比。

## 2. 核心指标
| 指标 | 目标 | 实测 | 判定 |
| 调度延迟 p95 | <10s | … | … |
| 调度延迟 p99 | <30s | … | … |
| 注入峰值 | ≥5.1/s | … | … |
| 丢失任务 | 0 | … | … |
| 重复执行 | 0 | … | … |
| 抢占恢复率 | ≥99% | … | … |

## 3. 控制面
apiserver p99、etcd fsync p99、scheduler cycle p95、Kueue 准入 p99、PG 连接/慢查询、Redis 命中率。

## 4. 数据面与干扰（real 模式）
Pod 创建速率、节点密度、BE 压制次数、推理 TTFT/TPOT 基线与压测对比、PSI。

## 5. 瓶颈与建议
按 research/02 五问逐条回答；给出参数调整（准入批量、concurrent-job-syncs、etcd 盘、密度）。

## 6. 复现
命令、镜像 digest、values/overlay、清理确认。
```

---

## 7. 上线 Runbook

### 7.1 安装顺序（CRD → Koordinator → Kueue → 平台 → 租户 provisioning）

**Phase 0 预检**

```bash
kubectl version --short           # >=1.29
helm version --short              # >=3.14
kubectl auth can-i create clusterrole
kubectl get storageclass          # local-nvme 存在
kubectl get nodes -l tidal.io/agent-allowed=true
# 检查 GPU 节点 runsc 已安装、DCGM 可运行、koordlet 端口无冲突
```

**Phase 1 平台基础对象（CRD 与集群级对象）**

```bash
kubectl apply -f deploy/kustomize/base/crds/          # PriorityClass、RuntimeClass（非 CRD 但属基线）
kubectl apply -f deploy/helm/tidal-agent/templates/priorityclass.yaml  # 或 helm template 渲染后 apply
kubectl get runtimeclass gvisor
```

**Phase 2 Koordinator（先于 Kueue，保证 BE 压制就绪）**

```bash
helm repo add koordinator https://koordinator-sh.github.io/charts
helm upgrade --install koordinator koordinator/koordinator \
  -n koordinator-system --create-namespace \
  -f deploy/helm/values-koordinator.yaml --wait --timeout 10m
kubectl -n koordinator-system get pods
kubectl get daemonset -n koordinator-system koordlet -o wide   # 每个 GPU 节点 Ready
kubectl apply -f deploy/helm/tidal-agent/templates/koordinator-slo-config.yaml
# 验证：kubectl get configmap -n koordinator-system slo-controller-config -o yaml
```

**Phase 3 Kueue（控制器 + CRD + 队列）**

```bash
helm upgrade --install kueue oci://registry.k8s.io/kueue/charts/kueue \
  -n kueue-system --create-namespace --wait --timeout 10m
kubectl -n kueue-system get pods
kubectl get crd | grep kueue.x-k8s.io
kubectl apply -f deploy/helm/tidal-agent/templates/clusterqueue.yaml
kubectl get clusterqueue tidal-cq -o yaml   # 确认 stopPolicy=HoldAndDrain（初始关闭）
```

**Phase 4 平台（Secret → 迁移 → Helm）**

```bash
# 4.1 密钥：ExternalSecret/SealedSecret 或运维手工创建，禁止明文入库
kubectl -n tidal-system get secret tidal-platform
# 4.2 数据库迁移（一次性 Job，失败即停）
helm template tidal-agent deploy/helm/tidal-agent -n tidal-system -f overlay/prod/values.yaml \
  --show-only templates/migration-job.yaml | kubectl apply -f -
kubectl -n tidal-system wait job/tidal-migrate --for=condition=complete --timeout=10m
# 4.3 平台安装
helm upgrade --install tidal-agent deploy/helm/tidal-agent \
  -n tidal-system --create-namespace \
  -f deploy/kustomize/overlays/prod/values.yaml \
  --wait --timeout 15m
helm test tidal-agent -n tidal-system
```

**Phase 5 可观测**

```bash
kubectl apply -f deploy/prometheus/servicemonitors/
kubectl apply -f deploy/prometheus/rules/
kubectl apply -f deploy/grafana/dashboards-configmap.yaml
kubectl apply -f deploy/prometheus/alertmanager-config.yaml
# 验证：Grafana 三张盘有数据；Alertmanager 无 firing 噪声；watchdog 有 headroom
```

**Phase 6 租户 provisioning**

```bash
scripts/provision-tenants.sh --all --dry-run     # 先看 diff
scripts/provision-tenants.sh --all --concurrency 20
kubectl get ns -l tidal.io/tenant=true | wc -l
kubectl get localqueue -A | grep tidal-lq
```

**Phase 7 冒烟**

```bash
# 强制开窗 10 分钟（仅测试租户），提交 1 个 code_eval 任务
curl -X POST https://tidal.example.internal/api/v1/tasks \
  -H "Authorization: Bearer $DEV_TOKEN" -H "Idempotency-Key: smoke-$(date +%s)" \
  -d '{"task_type":"code_eval","title":"smoke","params":{...}}'
# 验证：QUEUED→ADMITTED→RUNNING→SUCCEEDED；产物在 MinIO；事件流完整；计费有记录
```

### 7.2 灰度策略（1% → 10% → 全量）

| 阶段 | 范围 | 时长 | 准入门槛 | 观察指标 | 回滚触发 |
|---|---|---|---|---|---|
| 内部 dogfood | 平台团队 20 人 | 1 周 | 手动邀请 | 任务成功率、P0 告警 | 任一 P0 |
| 1% 员工 | 约 100 人（按 uid 哈希） | 1 周 | 成功率 ≥95%、调度 p95<10s | SLO、抢占恢复率、工单 | SLO 击穿或恢复率<99% |
| 10% 员工 | 约 1,000 人 | 2 周 | 同上 + 推理 TPOT 劣化<10% | 租户配额、公平性、成本 | 连续 2 天不达标 |
| 全量 | 全体 | 持续 | 前两阶段稳定 + 容量报告 PASS | 全部 | 按预案 |

灰度开关：apiserver 读取租户白名单/百分比（`TIDAL_ROLLOUT_PERCENT`），未命中租户返回“功能未开放”；watchdog 灰度期 `shadow=true`，只记录动作不 patch CQ；Kueue 配额按阶段放大（10% → 30% → 100%）。

### 7.3 回滚步骤

1. **应用层**：`helm rollback tidal-agent <上一 revision> -n tidal-system --wait`；GitOps 环境 revert commit 由 ArgoCD 同步。保留当前 Pod 日志与事件。
2. **调度层**：先把 `tidal-cq.stopPolicy` patch 为 `HoldAndDrain`，`nominalQuota=0`，停止新准入；等待 graceful drain（≤15 分钟）；必要时对租户 ns 执行 `kubectl delete job -l tidal.io/managed-by=tidal`（检查点已保存）。
3. **数据库**：迁移只允许 expand-contract（先加列/表，后删旧结构），生产禁止 `alembic downgrade`；若必须回退，使用最近快照 + WAL 恢复到新实例，切换 DSN Secret 后滚动重启。
4. **配置**：ConfigMap/Secret 回滚后触发 `checksum/config` 滚动；watchdog 阈值回退到上一版本并保持 shadow 1 小时。
5. **数据**：产物/检查点在 MinIO 保留；被抢占任务回 QUEUED，平台自动恢复；确认无孤儿 Job/Pod。
6. **验证**：`helm test`、冒烟任务、三张大盘数据恢复、无重复执行。

目标：RTO ≤30 分钟，RPO ≤5 分钟（PG 流复制）；回滚期间推理 SLO 不受影响（Agent 全部让路）。

### 7.4 故障预案

**A. PG 主从切换**

- 检测：`PGPrimaryDown`（`pg_up==0`）、`pg_replication_lag_seconds` 突增、应用大量 `connection refused`。
- 动作：CloudNativePG/Patroni 自动 promote（目标 <60s）；旧主 fence（`pg_ctl promote` 前确认无 split-brain）；apiserver/scheduler/runner 的 asyncpg 连接池自动重连；若 30s 未恢复，切只读模式并暂停准入。
- 校验：`SELECT pg_is_in_recovery()`、alembic 版本、队列行数与审计哈希链连续性；恢复后先跑 1 个冒烟任务。
- 预防：同步复制、跨机架副本、每日备份 + WAL 归档、季度演练。

**B. 调度器 leader 丢失**

- 检测：`SchedulerLeaderLost`（sum==0）、Lease `tidal-scheduler-leader` 过期、调度周期停滞。
- 动作：standby 在 Lease TTL（15s）内接管；确认 `ADMITTED` 但无 Job 的任务由 runner 对账补发；由于准入使用 PG `FOR UPDATE SKIP LOCKED` + 状态机 CAS，重复准入被数据库拦截。
- 校验：无重复 Job、队列深度单调合理、调度延迟恢复；必要时重启两个副本并观察选主。
- 预防：2 副本跨节点、Lease 参数化、混沌测试每月 kill leader。

**C. watchdog 误判**

- 症状：headroom 突然归零但推理指标正常；准入被无故暂停；频繁抢占。
- 检测：`tidal_headroom_stale`、headroom 与资源水位法结果背离 >0.3、`PreemptionStorm`。
- 动作：watchdog 进入 `shadow`（只记录不 patch）；手动 `tidal calendar force_open` 恢复窗口；回退阈值 ConfigMap；核对 Prometheus 数据源与 recording rules；若为指标标签变更导致，修复后重放 30 分钟数据。
- 防误判：`stale=true` 时 fail-closed 但不抢占；`stop_streak=2` 滞回；最小驻留 10 分钟；每分钟抢占上限（如 50 个或运行量 5%）；SLO 裕量法与资源水位法取 min 并记录分歧；上线前 shadow 7 天。

**D. 其他高频故障**

| 故障 | 处理 |
|---|---|
| etcd fsync p99 >10ms | 降准入批量（500/5s→300/3s）、检查 NVMe、暂停非关键写入、禁止窗口内备份 |
| apiserver 429/超时 | 检查 APF FlowSchema 是否覆盖 runner/kueue/controller-manager；提高 `--max-mutating-requests-inflight` 前先降速 |
| Kueue webhook 不可用 | 准入 fail-closed；scheduler 暂停；恢复后对账 Workload |
| gVisor `runsc` 启动失败 | 该节点打 `tidal.io/agent-allowed=false` 并 drain Agent；任务 FAILED 可重试；不自动降级到 runc |
| MinIO 不可用 | 暂停新任务准入；运行中任务在下一步边界 checkpoint 失败则保留日志；恢复后重试上传 |
| Redis 不可用 | 限流降级为本地令牌桶（保守值）；缓存穿透保护；不影响队列主链路 |
| 模型端点故障 | model-gateway 路由到备用端点；无备用则任务可重试失败，不空转烧 CPU |

---

## 8. TDD 任务分解

### 8.1 测试策略

1. **渲染测试优先**：先写断言（期望的 Kind/名称/端口/资源/标签），再补模板直到 `helm template` / `kubectl kustomize` 通过。
2. **纯逻辑 100% 单测**：loadgen 的到达表、采样、对账、统计、报告聚合不依赖 I/O。
3. **契约测试**：values.schema.json 拒绝危险配置（`latest`、无 resources、生产关闭 TLS、PriorityClass 数值偏离 01a）。
4. **慢测试隔离**：10k soak、真实集群压测标记 `@pytest.mark.slow` / `@pytest.mark.cluster`，CI 默认跳过。
5. **无 Docker/无集群自动 skip**：compose/Kustomize 测试在工具缺失时 skip 并明确原因，不得静默通过。

测试目录：`deploy/tests/`（渲染/配置）、`scripts/loadgen/tests/`（域逻辑）、`scripts/tests/`（bootstrap）。统一 pytest，`pyproject.toml` 中注册 marker。

### 8.2 任务卡与验收标准

| ID | 目标与文件 | RED（先写失败测试） | GREEN（最小实现） | 验收标准 |
|---|---|---|---|---|
| T-DEP-01 | Chart 骨架与渲染冒烟：`deploy/helm/tidal-agent/Chart.yaml`、`values.yaml`、`templates/_helpers.tpl` | `helm template` 退出码 0；断言 7 个 Deployment、7 个 Service、kind 集合 | 写 helpers 与空 Deployment 骨架 | 渲染成功；所有对象含统一 labels；`helm lint` 通过 |
| T-DEP-02 | values 契约：`values.schema.json` | 非法 values（tag=latest、无 resources、prod 关闭 TLS）必须失败；合法 values 通过 | 编写 JSON Schema 与最小合法 values | 10 条 schema 用例全绿；错误信息含字段路径 |
| T-DEP-03 | 服务渲染语义：`templates/deployment-*.yaml`、`service-platform.yaml`、`configmap-platform.yaml`、`secret-platform.yaml` | 断言端口 8000–8005、probes、resources、securityContext、anti-affinity、`TIDAL_` 前缀、Secret 无明文 | 补齐模板 | 每服务断言通过；Secret 仅引用；ConfigMap 含 §0.2 默认值 |
| T-DEP-04 | 调度对象：`priorityclass.yaml`、`runtimeclass-gvisor.yaml`、`clusterqueue.yaml`、`localqueue-system.yaml` | 断言 4 个 PriorityClass 数值、spot=Never、gvisor handler、CQ `stopPolicy`/quota/cohort、LQ 指向 | 编写模板 | 全部与 01a §10 一致；CQ 初始 HoldAndDrain |
| T-DEP-05 | 隔离与可观测对象：`networkpolicy-platform.yaml`、`servicemonitor.yaml`、`poddisruptionbudget.yaml` | 断言 default-deny、白名单端口、7 个 SM path/interval/labels、PDB minAvailable | 编写模板 | NetworkPolicy 无 `0.0.0.0/0` 出站；SM selector 与 Service 匹配 |
| T-DEP-06 | Kustomize 三环境：`deploy/kustomize/**` | `kubectl kustomize overlays/{dev,staging,prod}` 均成功；断言 dev 单副本/mock、prod 2 副本/TLS/OIDC/CQ 开启 | base + 三个 overlay 与 patch | 差异表（§3.2）逐项有测试；overlay 不复制整份 Deployment |
| T-DEP-07 | compose 契约：`deploy/compose/docker-compose.yml` | `docker compose config --format json` 成功；断言 12 服务、端口、healthcheck、depends_on condition、无 `latest`（dev 基础镜像除外） | 编写 compose 与 Dockerfile | 全部依赖为 `service_healthy`；minio-init completed；热重载命令存在 |
| T-DEP-08 | bootstrap 幂等：`scripts/bootstrap.sh`、`scripts/seed_dev.py` | `--dry-run` 输出 10 步且不产生副作用；二次执行不重复建租户；依赖未就绪时非零退出 | 实现分步函数与 trap | dry-run 测试通过；失败路径有明确日志；`--reset` 才删 volume |
| T-OBS-01 | 三张大盘 JSON：`deploy/grafana/dashboards/*.json` | JSON Schema 校验；panel id 唯一；每个 target expr 非空；禁止 `task_id`/`pod_name` label | 编写三份 JSON | 三张盘均可导入；面板清单覆盖 §5.2；无高基数 label |
| T-OBS-02 | 告警规则：`deploy/prometheus/rules/*.yaml` | `promtool check rules` 通过；用 `promtool test rules` 断言 HeadroomLow、QueueBacklog、PreemptionStorm、MiningSuspect 的触发/抑制 | 编写 rules + unit test yaml | 5 类核心告警在给定序列下正确 firing；窗口关闭时队列告警被抑制 |
| T-OBS-03 | ServiceMonitor/Alertmanager：`deploy/prometheus/**` | YAML schema 校验；断言抑制规则覆盖 SLO/节点/窗口三类；路由分级正确 | 编写配置 | 规则可被 Prometheus/Alertmanager 加载；无重复 receiver |
| T-LOAD-01 | loadgen 域逻辑：`scripts/loadgen/model.py`、`generator.py`、`report.py` | 测试到达表单调、1.7/s 稳态计数、5.1/s 峰值、Zipf 分布边界、百分位算法、对账不变量 | 纯函数实现 | 覆盖率 ≥95%；同 seed 输出哈希稳定；边界（0/负/极大）显式报错 |
| T-LOAD-02 | FakeJobLauncher 契约：`scripts/loadgen/fake_launcher.py` | 断言实现 `JobLauncher` 协议；drain 后退出码 75；虚拟时钟确定性；抢占后 step 不倒退 | 实现 fake launcher | 单测覆盖 launch/cancel/signal_drain/恢复；无真实 K8s 依赖 |
| T-LOAD-03 | 10k 加速 soak：`scenarios/10k-steady.yaml`、`collector.py` | 加速时钟下跑 10k/1k，断言无丢任务、无重复、调度 p95<10s（fake 时间） | 接入 scheduler/runner/PG 的集成 harness | `@slow` 测试 <15 分钟；报告生成成功；失败时输出对账差集 |
| T-LOAD-04 | 报告模板：`report.py` | golden 文件比对：章节、表格列、PASS/FAIL、五问回答占位 | 实现 Markdown/JSON 渲染 | golden 一致；JSON 可被 CI 解析；含复现命令与 seed |
| T-RB-01 | Runbook 预检：`scripts/preflight.sh`、`scripts/provision-tenants.sh` | mock kubectl/helm 下 dry-run 输出正确；缺 CRD/节点/StorageClass 时非零退出 | 实现检查与 dry-run | 7 类前置条件有测试；provision 幂等且失败回滚 |

### 8.3 验收门禁

- `pytest deploy/tests scripts/loadgen/tests scripts/tests -q` 全绿；域逻辑覆盖率 ≥95%，部署物料测试覆盖所有模板。
- `helm lint`、`helm template`、`kubectl kustomize` 三环境、`docker compose config`、`promtool check rules` 全部进入 CI。
- 任何 `latest` 镜像、明文 Secret、缺失 resources、生产关闭 NetworkPolicy/TLS 均使 CI 失败。
- loadgen 报告必须能回答 research/02 §2.8.3 五问，且包含 PASS/FAIL 与证据。

---

## 9. 资源预算与集群调优

### 9.1 控制面总预算

| 类别 | 组件 | 副本 | CPU request | 内存 request |
|---|---|---:|---:|---:|
| 应用 | apiserver | 2 | 1.0 | 2 GiB |
| 应用 | scheduler | 2 | 1.0 | 1 GiB |
| 应用 | runner | 2 | 1.0 | 2 GiB |
| 应用 | watchdog | 2 | 0.5 | 1 GiB |
| 应用 | model-gateway | 2 | 2.0 | 4 GiB |
| 应用 | mcp-gateway | 2 | 1.0 | 2 GiB |
| 应用 | console | 2 | 0.2 | 0.25 GiB |
| 入口 | ingress-nginx | 2 | 1.0 | 1 GiB |
| 调度 | kueue-controller-manager | 2 | 1.0 | 1 GiB |
| 调度 | koordinator-controller-manager | 2 | 1.0 | 1 GiB |
| **应用小计** | | | **9.7** | **15.25 GiB** |
| 存储 | PostgreSQL 主+备 | 2 | 8.0 | 32 GiB |
| 存储 | Redis | 3 | 3.0 | 6 GiB |
| 存储 | MinIO | 4 | 4.0 | 16 GiB |
| **存储小计** | | | **15.0** | **54 GiB** |
| 可观测 | VictoriaMetrics | 2 | 4.0 | 16 GiB |
| 可观测 | Grafana | 1 | 0.5 | 1 GiB |
| 可观测 | Loki | 2 | 2.0 | 4 GiB |
| 可观测 | Alertmanager | 2 | 0.2 | 0.5 GiB |
| **可观测小计** | | | **6.7** | **21.5 GiB** |
| **合计 request** | | | **31.4 CPU** | **90.75 GiB** |

**节点池建议**：6 × 16c/64Gi（96 CPU / 384 GiB），request 利用率约 33%/24%，可承受单节点故障与升级滚动；或 3 × 32c/128Gi。存储另计：PG 2×500Gi NVMe、Redis 3×20Gi、MinIO 4×1TiB。生产 limit 总量约为 request 的 2 倍（约 60 CPU / 180 GiB），仍有余量。

### 9.2 数据面单节点预算（H800 256c/2TiB，D-018）

| 项 | CPU | 内存 |
|---|---:|---:|
| 推理 Pod 实际 p95 | 48 | 400 GiB |
| system-reserved | 4 | 8 GiB |
| kube-reserved | 2 | 4 GiB |
| DaemonSet（koordlet/DCGM/node-exporter/CNI/日志） | 0.45 | 0.82 GiB |
| Agent Pod request（96 × 2c/4Gi） | 192 | 384 GiB |
| **合计** | **246.45 / 256** | **796.82 / 2048** |

结论：request 口径 CPU 96.3%、内存 38.9%，但 Agent 实际使用约 15–25%（research/02），真实 CPU 占用约 30–48 核；剩余空间由 koordlet 动态压制保护推理。若实测 TPOT p99 劣化 >10%，优先降密度（96→80）或降 `cpuSuppressThresholdPercent`，而不是加节点。

### 9.3 etcd / apiserver / controller 调优参数

| 组件 | 参数 | 建议值 | 说明 |
|---|---|---|---|
| etcd | `--quota-backend-bytes` | 8 GiB | 默认 2 GiB 在 10k Job 下易 alarm |
| etcd | `--auto-compaction-retention` | 1h | 潮汐写入集中 |
| etcd | `--snapshot-count` | 10000 | 默认 100k 导致 WAL 过大 |
| etcd | `--heartbeat-interval` / `--election-timeout` | 100ms / 1000ms | 跨 AZ 可 200/2000 |
| etcd | 存储 | 本地 NVMe，fsync p99 <1ms | 最关键；网络盘不达标 |
| apiserver | `--max-requests-inflight` | 3000 | 含 watch |
| apiserver | `--max-mutating-requests-inflight` | 1000 | 峰值写 600–900，留 30% 余量 |
| apiserver | `--watch-cache-sizes` | `pods#5000,jobs#2000` | 降低 etcd 读压力 |
| apiserver | `--event-ttl` | 1h | 控制事件量 |
| apiserver | `--audit-log-maxbackup` | 3 | 审计轮转 |
| apiserver | 副本/入口 | 3 实例 + LB；`--advertise-address` 指向 LB | 避免 watch 绕过 LB |
| controller-manager | `--concurrent-job-syncs` | 50 | 默认 5 是万级 Job 状态滞后的首因 |
| controller-manager | `--concurrent-gc-syncs` | 30 | |
| controller-manager | `--terminated-pod-gc-threshold` | 5000 | 降低 etcd 压力 |
| controller-manager | `--kube-api-qps` / `--kube-api-burst` | 100 / 200 | |
| kube-scheduler | `--kube-api-qps` / `--kube-api-burst` | 200 / 400 | |
| kube-scheduler | `percentageOfNodesToScore` | 自动（约 30%） | 调度 p99>1s 时显式 20% |
| kubelet | `--max-pods` | 110 | 业务密度 96 + DaemonSet 余量 |
| kubelet | `--node-status-update-frequency` | 30s | 默认 10s 写压力大 |
| kubelet | `--kube-api-qps` / `--kube-api-burst` | 50 / 100 | |
| kubelet | `--system-reserved` / `--kube-reserved` | `cpu=4,memory=8Gi` / `cpu=2,memory=4Gi` | 默认在 128 核机器上严重不足 |
| kubelet | `--eviction-hard` | `memory.available<5%,nodefs.available<10%` | 防 kswapd 全局停顿 |

### 9.4 APF FlowSchema（必须）

为以下客户端建立独立 FlowSchema，避免 Agent 洪峰打满默认流导致运维失去集群控制权：

| FlowSchema | 主体 | PriorityLevel | 目的 |
|---|---|---|---|
| `tidal-runner` | SA `tidal-system/tidal-runner` | `workload-high` | Job CRUD/状态回写 |
| `tidal-scheduler` | SA `tidal-system/tidal-scheduler` | `workload-high` | ClusterQueue patch/查询 |
| `kueue-controller` | SA `kueue-system/kueue-controller-manager` | `workload-low` | Workload 准入 |
| `kube-controller-manager` | system:kube-controller-manager | `workload-leader` | Job/Pod GC |
| `kube-scheduler` | system:kube-scheduler | `system` | 绑定/抢占 |
| `tidal-ops` | 运维组 | `exempt`（谨慎） | 故障时保留 kubectl |

监控 `apiserver_flowcontrol_rejected_requests_total` 与 `apiserver_longrunning_requests`；任一 FlowSchema 持续被拒即触发 P1。

---

## 10. 验收清单（US-020 / US-021 Definition of Done）

### US-021 部署物料

- [ ] `helm template` 离线渲染成功；`helm lint`、`helm test` 通过；values.schema.json 拒绝危险配置。
- [ ] 6 服务 + console + PG/Redis/MinIO 的副本、资源、探针、反亲和、PDB、securityContext 齐全。
- [ ] PriorityClass、RuntimeClass、ClusterQueue、LocalQueue、NetworkPolicy、ServiceMonitor 全部由 chart/Kustomize 声明，且与 01a §10 一致。
- [ ] dev/staging/prod 三 overlay 可渲染，差异表逐项有测试。
- [ ] `docker compose config` 通过；`scripts/bootstrap.sh` 在干净机器上 10 分钟内拉起全栈并可提交任务。
- [ ] 生产 overlay 无明文 Secret、无 `latest`、TLS/OIDC/NetworkPolicy 开启。
- [ ] 安装 runbook 在预发环境完整演练一次，记录耗时与问题。

### US-020 万级压测

- [ ] `scripts/loadgen` 支持 fake 与 real 两种模式；fake 模式无需 K8s。
- [ ] 10k 排队 + 1k 运行场景可复现（seed 固定），对账无丢任务、无重复执行。
- [ ] 调度延迟 p95 <10s、p99 <30s；注入峰值 ≥5.1/s（1.7/s ×3）。
- [ ] 抢占恢复率 ≥99%，恢复 p95 <120s；checkpoint 失败率 <5%。
- [ ] 容量报告包含 research/02 五问回答、PASS/FAIL、复现命令与资源数据。
- [ ] 真实集群模式有安全护栏（拒绝 prod、配额上限、自动清理），演练后无残留 Job/Pod/ns。

### 可观测性

- [ ] 三张 Grafana 大盘可导入、面板齐全、无高基数 label；关键面板有数据。
- [ ] 告警规则通过 `promtool`；SLO 红线、headroom 低、队列积压、抢占风暴、挖矿信号五类均能触发。
- [ ] 窗口关闭时队列类告警被抑制；watchdog 数据过期时报告数据源故障而非容量不足。
- [ ] Loki 标签符合规范；OTel 三层 span 可在一次任务中串联。

---

## 附录 A：文件清单（实现边界）

```text
deploy/
├── helm/tidal-agent/{Chart.yaml,values.yaml,values.schema.json,templates/**,charts/**}
├── kustomize/{base,overlays/{dev,staging,prod}}/**
├── compose/{docker-compose.yml,Dockerfile,.env.example}
├── grafana/dashboards/{cluster-inference,tidal-scheduling,tenant}.json
└── prometheus/{rules/**,servicemonitors/**,alertmanager/**,recording-rules.yaml}

scripts/
├── bootstrap.sh
├── preflight.sh
├── provision-tenants.sh
├── seed_dev.py
└── loadgen/{__init__.py,cli.py,model.py,generator.py,submitter.py,fake_launcher.py,
             fault_injection.py,collector.py,report.py,scenarios/**,tests/**}
```

## 附录 B：关键设计决策摘要

1. **控制面/数据面物理分离**：6 服务只跑 CPU 节点池，GPU 节点只放 Agent 与推理，避免控制面故障影响数据面。
2. **三层调度职责**：平台 scheduler 决定“何时/给谁”，Kueue 决定“能准入多少”，kube-scheduler 决定“放哪台”；Koordinator 只在节点本地做 BE 压制。
3. **窗口开关零节点搬迁**：`stopPolicy: HoldAndDrain` + 配额 patch，毫秒级、可回滚，不 drain 物理节点。
4. **可观测起步用 VictoriaMetrics**：4.5M 序列、300K samples/s 量级下单机/小集群足够；Mimir 留作多租户开放升级。
5. **告警与窗口状态耦合**：窗口关闭时的排队是预期行为，必须抑制，否则团队两周内会忽略所有告警。
6. **压测 fake-first**：fake launcher 用真实控制面验证状态机/公平/恢复，真实集群只用于验证 apiserver/etcd 写放大与干扰，成本与风险可控。
7. **灰度按员工比例而非按服务**：1%→10%→全量，watchdog 先 shadow，任何阶段 SLO 或恢复率不达标即回滚。