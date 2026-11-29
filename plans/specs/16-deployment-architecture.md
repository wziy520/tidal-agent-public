# TidalAgent 整体业务部署架构与 K8s GPU 集群调度指南

> 本文回答三问：①整体业务部署架构 ②如何与 K8s GPU 集群配合 ③如何调度 GPU 集群里的 CPU/内存。
> 配套：`deploy/helm/tidal-agent/`（40+ 模板）、`deploy/compose/`、`scripts/run_dev.sh`、runbook（07）。

## 1. 整体业务部署架构

### 1.1 架构图

```mermaid
flowchart TB
  subgraph Access["接入层"]
    Console["React 控制台<br/>Tide 设计系统"]
    API["OpenAPI / CLI"]
    MCPc["平台 MCP Server<br/>(IDE/AI 接入)"]
  end

  subgraph CP["控制面 (独立 CPU 节点池 tidal-system, 不占 GPU)"]
    AS["apiserver :8000<br/>认证/RBAC/任务/模板/审计"]
    SCH["scheduler :8001<br/>潮汐窗口+公平准入"]
    RUN["runner :8002<br/>Job 渲染/状态/检查点"]
    WD["watchdog :8003<br/>SLO 门禁/headroom"]
    MG["model-gateway :8004<br/>OpenAI 兼容→内部推理"]
    MCPG["mcp-gateway :8005<br/>内部系统代理"]
    DIST["distributor<br/>结果分发/git push"]
    NOT["notifier<br/>按 uid 通知"]
    POL["policy<br/>ABAC 决策"]
  end

  subgraph Sched["调度底座 (GPU 集群内)"]
    KUE["Kueue<br/>ClusterQueue tidal-cq<br/>cpu/memory/pods 配额"]
    KOO["Koordinator<br/>BE QoS / CPU 抑制"]
    KS["kube-scheduler<br/>PriorityClass 抢占"]
  end

  subgraph DP["数据面 (H800 GPU 节点闲置 CPU/内存)"]
    INF["推理 Pod (inference)<br/>GPU + 部分 CPU"]
    TRN["训练 Pod (training)<br/>GPU + 部分 CPU"]
    AGT["Agent Pod (tidal-agent)<br/>仅 CPU/内存, gVisor 沙箱<br/>每租户 namespace"]
  end

  subgraph Data["数据与可观测"]
    PG["PostgreSQL (CNPG 3副本)"]
    RD["Redis Sentinel"]
    S3["对象存储 MinIO<br/>产物/检查点/WORM"]
    PROM["Prometheus+Grafana<br/>DCGM-exporter"]
  end

  Console --> AS
  API --> AS
  MCPc --> AS
  AS --> SCH
  SCH --> KUE
  SCH --> RUN
  WD --> PROM
  WD --> SCH
  RUN --> KS
  KUE --> KS
  KOO --> AGT
  KS --> AGT
  AGT --> MG
  AGT --> MCPG
  MG --> INF
  RUN --> DIST
  DIST --> NOT
  AS --> PG
  SCH --> PG
  SCH --> RD
  RUN --> S3
  AS --> POL
```

### 1.2 分层说明

| 层 | 组件 | 部署位置 | 职责 |
|---|---|---|---|
| 接入层 | Console / OpenAPI / CLI / 平台 MCP | 控制面 + 用户浏览器/IDE | 用户提交/审核/配置；AI 经 MCP 接入 |
| 控制面 | apiserver/scheduler/runner/watchdog/model-gateway/mcp-gateway/distributor/notifier/policy | **独立 CPU 节点池 `tidal-system`**（不占 GPU 节点） | 任务治理、潮汐调度、SLO 门禁、模型/系统代理、分发、通知、ABAC |
| 调度底座 | Kueue + Koordinator + kube-scheduler | GPU 集群 | 配额准入、CPU QoS 抑制、优先级抢占 |
| 数据面 | 推理/训练 Pod + **Agent Pod** | **H800 GPU 节点** | 推理/训练用 GPU；Agent 仅用节点闲置 CPU/内存（gVisor 沙箱） |
| 数据/可观测 | PG/Redis/MinIO/Prometheus/Grafana/Loki | 控制面节点池 + 集群 | 状态/队列/产物/审计/监控 |

**核心思想**：控制面与数据面物理分离。Agent 任务**不申请 GPU**，只消费 GPU 节点上推理/训练 Pod 剩余的 CPU/内存；白天为推理/训练让路，夜间/周末批量执行。

## 2. 如何与 K8s GPU 集群配合

### 2.1 前提
- 现有自研 K8s ML 平台（K8s ≥1.29），H800 节点（256 vCPU / 2 TiB / 8 GPU / 16 TB SSD）。
- TidalAgent 以**非侵入**方式叠加：装 Kueue/Koordinator + 平台控制面，不改现有推理/训练负载。

### 2.2 集成步骤（helm 安装顺序，见 runbook）
1. **节点标记**：给可承载 Agent 的 GPU 节点打标签 `tidal.io/agent-allowed=true`（推理/训练节点均可，空闲 CPU 足够）。
   ```bash
   kubectl label node <gpu-node> tidal.io/agent-allowed=true
   ```
2. **装 CRD 与调度组件**：Kueue（配额准入）、Koordinator（CPU QoS）、gVisor RuntimeClass（runsc）、cert-manager（webhook TLS）。
3. **PriorityClass**（helm 自动创建，值见 §3.3）：training/inference/tidal-control-plane/tidal-agent/tidal-agent-spot。
4. **装平台控制面**：`helm install tidal deploy/helm/tidal-agent -n tidal-system --create-namespace -f values-prod.yaml`
   （含 PG CNPG/Redis Sentinel/MinIO/控制面 9 服务/ingress/NetworkPolicy/egress/RPZ/准入 webhook）。
5. **租户 provisioning**：provisioning-job 按组织层级创建租户 namespace + ResourceQuota + LocalQueue + NetworkPolicy + SA。
6. **接内部推理**：`modelGateway.endpoints` 填 GPU 上已部署模型（OpenAI 兼容 base_url），Agent 经 model-gateway 远程调用，**不本地占 GPU**。
7. **接内部系统**：mcp-gateway 注册 GitLab/CI/PLM/MES/QMS/知识库/存储/IM，凭据服务端注入。

### 2.3 与现有负载共存
- 推理/训练 Pod 保持原样（高 PriorityClass），TidalAgent 不改动它们。
- Agent Pod 低优先级 + BE QoS，资源紧张时被抑制/抢占，**保障推理/训练 SLO**。

## 3. 如何调度 GPU 集群里的 CPU/内存（核心机制）

### 3.1 Agent Pod 只申请 CPU/内存，不占 GPU
runner 渲染的 Agent Pod（契约 §10）：
```yaml
spec:
  priorityClassName: tidal-agent          # value=100, 可被抢占
  runtimeClassName: gvisor                # 不可信代码沙箱 (runsc)
  nodeSelector:
    tidal.io/agent-allowed: "true"        # 仅调度到标记的 GPU 节点
  tolerations:                            # 容忍 GPU 节点污点
    - key: nvidia.com/gpu
      operator: Exists
      effect: NoSchedule
  containers:
    - resources:
        requests: { cpu: "2", memory: 4Gi }   # 仅 CPU/内存
        limits:   { cpu: "2", memory: 4Gi }   # 无 nvidia.com/gpu
```
**关键**：`resources` 不含 `nvidia.com/gpu`，故 Agent 不占 GPU 卡，只用节点 CPU/内存。GPU 仍归推理/训练。

### 3.2 Kueue 配额：只管 cpu/memory/pods
`ClusterQueue tidal-cq`（values 默认）：
```yaml
resourceGroups:
  - coveredResources: ["cpu", "memory", "pods"]   # 不含 gpu
    flavors:
      - name: tidal-default
        nodeLabels: { tidal.io/agent-allowed: "true" }
        resources:
          - { name: cpu,    nominalQuota: "20000", borrowingLimit: "60000" }
          - { name: memory, nominalQuota: 40Ti }
          - { name: pods,   nominalQuota: "12000" }
cohort: tidal                 # 可与其他队列借调空闲配额
queueingStrategy: BestEffortFIFO
stopPolicy: HoldAndDrain      # 潮汐窗口开关：关窗=暂停准入+排水
preemption: { withinClusterQueue: LowerPriority }
```
- 每租户 namespace 一个 `LocalQueue tidal-lq` → 指向 tidal-cq。
- **窗口开关 = 改 stopPolicy**（HoldAndDrain↔None），毫秒级、可回滚、无需 drain 节点。
- 10k 并发 × 2C4G = 20000 CPU / 40Ti，恰好 nominalQuota；borrowingLimit 60000 允许借调集群空闲。

### 3.3 优先级抢占链（保障在线业务）
| PriorityClass | value | 说明 |
|---|---|---|
| training | 1000000 | 训练最高（Q-008） |
| inference | 500000 | 推理次之 |
| tidal-control-plane | 200 | 平台控制面 |
| tidal-agent | 100 | Agent，可被抢占 |
| tidal-agent-spot | 50 | 低价值任务，preemptionPolicy=Never |

资源紧张时 kube-scheduler 按优先级抢占 tidal-agent Pod 保推理/训练；平台主动 checkpoint→requeue（exit75），恢复≈分钟级。

### 3.4 Koordinator CPU QoS 抑制（防干扰）
```yaml
koordinator:
  qosClass: BE                      # Agent 标记为 Best-Effort
  cpuSuppressThresholdPercent: 78   # 节点 CPU 利用率>78% 时抑制 BE Pod
```
- Agent Pod 标 BE QoS；节点 CPU 紧张（>78%）时 Koordinator 抑制/驱逐 BE，**保护推理/训练的 CPU**（dataloader/tokenizer/NCCL 线程）。
- 这是「容量不是瓶颈、干扰才是」的关键防护（research/02）。

### 3.5 密度上限 + headroom 门禁（平台层）
- `TIDAL_DENSITY_CAP_PER_NODE=96`：每节点 Agent Pod ≤96（256c 节点，保护在线 CPU）。
- watchdog 每 30s 算 `headroom = min(TTFT/TPOT/队列深度/KV缓存/CPU/PSI 裕量)`，**fail-closed**；
  scheduler 准入名额 = `min(headroom×容量, global_cap-running, admission_rate, batch_max)`，跳过超配额/暂停租户。
- 训练池信号用 CPU PSI/dataloader 停顿/吞吐（无 TTFT/TPOT），按池独立 min 合成。

### 3.6 调度全链路
```
提交→QUEUED→[窗口开(日历18:00-08:00 OR 低水位) AND headroom≥θ]
→Kueue 配额准入(cpu/mem/pods)→scheduler DRF公平出队→runner 渲染 Pod(仅CPU/mem,gVisor,agent-allowed)
→kube-scheduler 按优先级落节点→Koordinator BE QoS 运行时抑制→执行→检查点
→[SLO击穿/关窗]→抢占/排水→checkpoint→requeue→恢复
```

## 4. 部署与运行

### 4.1 生产（K8s GPU 集群）
```bash
kubectl label node <gpu-nodes> tidal.io/agent-allowed=true
helm install tidal deploy/helm/tidal-agent -n tidal-system --create-namespace \
  -f deploy/helm/tidal-agent/values.yaml --set modelGateway.endpoints[0].base_url=<内部推理>
# 详见 plans/specs/07-runbook.md（安装顺序/灰度1%→10%→全量/回滚/HA-DR）
```

### 4.2 本地开发（内存模式，无需集群/PG/Redis）
```bash
./scripts/run_dev.sh          # 6 服务单进程 :8080，fake K8s + mock 模型
cd console && npm run dev     # 控制台 :5173（MSW mock 全流程）
```

### 4.3 本地完整栈（Docker）
```bash
./scripts/bootstrap.sh
docker compose -f deploy/compose/docker-compose.yml up   # PG/Redis/MinIO+服务+LGTM
```

## 5. 关键默认值速查
- 节点：256 vCPU / 2 TiB / 8 H800 / 16 TB SSD；密度上限 96/节点。
- 窗口：工作日 18:00–08:00 + 周末/节假日 + 低水位触发；θ_start 0.25 / θ_stop 0.15（TP8 0.35）。
- 优先级：training 1e6 > inference 5e5 > control-plane 200 > agent 100 > spot 50。
- Kueue：cpu 20000 / mem 40Ti / pods 12000，借调 cpu 60000，HoldAndDrain。
- Koordinator：BE QoS，CPU 抑制阈值 78%。
- 沙箱：gVisor(runsc)；不可信类型强制，无容量准入拒绝绝不降级 runc。
