# 第 2 章　K8s 万卡集群调度与潮汐混部技术

> 版本：v1.0 ｜ 日期：2026-11-22 ｜ 状态：调研完成
> 对齐基准：`plans/specs/00-architecture-brief.md` v1.0（D-002 / D-003 / D-005）
> 范围：1250 台 8 卡 H800 节点（合计 10,000 GPU）之上的**批量调度、在离线混部、潮汐切换、
> 万级规模调优、GPU 共享、H800 硬件约束**六类问题。
>
> 阅读提示：本文中标注「（内部经验）」的结论来自工程实践而非公开文档，需在 P0 压测中复核；
> 其余结论均可在 §2.10 的公开来源中追溯。

---

## 2.1 结论摘要（先给答案）

本章的核心判断可以用一句话概括：**TidalAgent 的调度底座不是"一个调度器"，而是"准入层 + 放置层 + 内核 QoS 层"的三层结构，任何试图用单一组件解决全部问题的方案都会在万级规模下失效。**

| 编号 | 结论 | 依据章节 |
|---|---|---|
| C-1 | 准入层锁定 **Kueue**，用 ClusterQueue + Cohort + `stopPolicy` 表达"潮汐窗口"，不自己写配额引擎 | §2.2 |
| C-2 | 放置层保留 **kube-scheduler**，Agent Pod 不需要 gang；仅当 gang 需求成为常态时才引入 Volcano 作为**第二调度器**，而非整体替换 | §2.2.8 |
| C-3 | 混部安全不能依赖调度器放置，必须依赖**内核级 QoS**（cpuset 隔离 + CPU Suppress + cgroup v2 限额），首选 **Koordinator**，Katalyst 作为"物理节点池翻转"的进阶备选 | §2.3 |
| C-4 | 潮汐切换的第一手段是**改配额**（毫秒级、无中断），第二手段是**优雅驱逐**（分钟级），`drain` 节点是最后手段且基本不该用 | §2.4 |
| C-5 | 万级 Pod 对控制面的真实压力不在"对象总数"，而在**每分钟的写放大**；瓶颈依次是 apiserver 写 QPS → etcd fsync → Job 控制器并发度 | §2.5 |
| C-6 | 10,000 并发 Agent 只占夜间闲置 CPU 的约 16%，**容量不是约束，干扰才是约束**；因此密度上限应由 SLO 反馈动态调节，而非固定 48 | §2.5.1 |
| C-7 | H800 的 NVLink 从 900 GB/s 砍到 400 GB/s，**不影响 Agent 主链路**（Agent 不跑集合通信），但会显著影响同节点推理的 TP 布局，进而影响"让路"的粒度 | §2.7 |
| C-8 | GPU 共享（MIG/时间切片/HAMi）在 P2 才需要；**MIG 与 NVLink 互斥**这一硬件事实决定了不能在全集群无差别开启 MIG | §2.6 |

一个容易被忽略的结构性洞察：**在"同一批物理节点白天跑推理、夜间跑 Agent"的场景里，根本不存在真正的"节点池昼夜切换"**。物理节点不换，换的是"这块容量归谁"的账本。因此潮汐调度本质上是一次**配额所有权的转让**，而不是一次**工作负载的迁移**。把这一点想清楚，后面 80% 的复杂度都会消失：不需要重新打标签、不需要重新拉起节点、不需要跨池迁移镜像，只需要在 Kueue 的 ClusterQueue 上做一次 patch。

---

## 2.2 批量调度器全景与选型

### 2.2.1 先把问题拆成两层

Kubernetes 原生调度链路是"**kube-scheduler 逐个 Pod 决策**"：它看到的是一个已经存在、`spec.nodeName` 为空的 Pod，为它挑一个节点。这条链路天然缺少两个能力：

1. **准入控制（Admission）**——"这个作业现在该不该被放进来"。原生调度器只能对已经创建的 Pod 说"暂不调度"（Pending），而不能阻止 Pod 被创建，于是队列深度、配额、公平性全部无处表达。
2. **全有或全无（Gang）**——"这 8 个 Pod 要么一起起来，要么都不起来"。逐个调度会导致分布式训练互相占坑死锁。

所有批量调度器都在回答这两个问题，区别只在于**在哪一层回答**：

- **Kueue**：只做第 1 层（准入），把第 2 层交给 JobSet / 原生 gang / 外部调度器。它不替换 kube-scheduler。
- **Volcano**：两层都做，自带 `PodGroup` 与 `Queue`，替换或并列于 kube-scheduler。
- **YuniKorn**：两层都做，强调层级队列与多租户，源自 Hadoop 调度器思路。
- **KAI Scheduler**：两层都做，且额外做 GPU 分数化。
- **scheduler-plugins / 原生 Workload API**：只做第 2 层的一个插件。

这个分层决定了它们的**运维成本**与**故障半径**：替换调度器意味着集群里多了一个"必须高可用、必须能处理全部 Pod"的关键组件；而 Kueue 挂掉只是"新作业不进队列"，已经在跑的 Pod 不受影响。对于 TidalAgent 这种"白天不能出事、夜间才发力"的系统，这个差异是决定性的。

### 2.2.2 Kueue：准入层的对象模型

Kueue 的核心抽象只有五个，理解它们的关系就理解了全部：

| 对象 | 作用域 | 职责 |
|---|---|---|
| `ResourceFlavor` | Cluster | 描述"哪一类资源"（用 nodeLabels / taints / topologyName 圈定节点集合） |
| `ClusterQueue`（CQ） | Cluster | 一个配额池：nominalQuota、borrowing/lending 上限、抢占策略、公平份额权重 |
| `LocalQueue`（LQ） | Namespace | 租户侧的"队列入口"，指向某个 CQ；Pod 通过 label 声明自己进哪个 LQ |
| `Workload` | Namespace | Kueue 为每个 Job 自动生成的准入单元，承载配额记账与状态机 |
| `Cohort` | 逻辑分组 | 一组 CQ 的"共享池"，允许互相借调空闲配额 |

提交侧只需要两行：

```yaml
metadata:
  labels:
    kueue.x-k8s.io/queue-name: lq-u-1024   # 指向 LocalQueue
spec:
  suspend: true                             # 必须；Kueue 准入后才置 false
```

`suspend: true` 是整个模型的关键：Job 先以"挂起"形态存在，Kueue 判断配额足够后把它改成 `suspend: false`，Job 控制器这时才创建 Pod，Pod 才进入 kube-scheduler。**准入与放置因此彻底解耦**——Kueue 不需要知道节点长什么样，kube-scheduler 不需要知道配额是什么。

一个贴近本项目的 CQ 定义：

```yaml
apiVersion: kueue.x-k8s.io/v1beta2
kind: ResourceFlavor
metadata:
  name: h800-cpu-idle
spec:
  nodeLabels:
    tidal.k8s.io/pool: h800
---
apiVersion: kueue.x-k8s.io/v1beta2
kind: ClusterQueue
metadata:
  name: cq-tidal-agent
spec:
  namespaceSelector: {}          # 匹配所有租户 namespace
  cohort: tidal-shared           # 与推理/训练同池，可借调
  resourceGroups:
  - coveredResources: ["cpu", "memory", "pods"]
    flavors:
    - name: h800-cpu-idle
      resources:
      - name: cpu
        nominalQuota: 20000       # 夜间 20k vCPU 起配，由控制器动态 patch
        borrowingLimit: 60000     # 最多借到 80k
        lendingLimit: 0           # 自己不外借（Agent 是 Lowest 优先级）
      - name: memory
        nominalQuota: 40Ti
        borrowingLimit: 100Ti
      - name: pods
        nominalQuota: 12000
  preemption:
    withinClusterQueue: LowerPriority
    reclaimWithinCohort: LowerPriority
    borrowWithinCohort:
      policy: LowerPriority
      maxPriorityThreshold: 500
  stopPolicy: None                # 潮汐窗口开关就改这个字段
```

几个必须掌握的语义细节：

**（1）nominalQuota 不是硬上限，borrowingLimit 才是。** CQ 的实际可用量 = `min(nominalQuota + 从 cohort 借到的量, nominalQuota + borrowingLimit)`。把 `borrowingLimit` 设为 0 的 CQ 是"独占型"；不设的 CQ 可以吃掉整个 cohort 的空闲量。这正是潮汐的抓手：夜间把推理 CQ 的 `lendingLimit` 设为 0，Agent CQ 就再也借不到推理的份额。

**（2）`lendingLimit` 是"闸门"，`reclaimWithinCohort` 是"回收器"。** 二者配合才能实现"窗口关闭即让路"：`lendingLimit=0` 阻止新的借出，`reclaimWithinCohort: LowerPriority` 让推理 CQ 在需要配额时把已借出的份额抢回来。仅设前者会导致"已借出的收不回"，仅设后者会导致"永远在借"，都不完整。

**（3）`stopPolicy` 是潮汐开关的最佳载体。** 它有三个取值：`None`（正常）、`Hold`（停止准入但保留运行中的 Workload）、`HoldAndDrain`（停止准入**并驱逐**运行中的 Workload）。相比"删队列"或"改配额为 0"，`stopPolicy` 的语义最准确，且驱逐过程遵循 Pod 的 `terminationGracePeriodSeconds`，天然是优雅的。

**（4）抢占是一个四元组，不是一个开关。** `withinClusterQueue` 管"同队列内低优先级让路"，`reclaimWithinCohort` 管"同 cohort 内超额借用者让路"，`borrowWithinCohort` 管"自己借额度时能否抢占别人"，`maxPriorityThreshold` 给抢占设一个优先级上限防止误伤。四者组合才能表达"Agent 可以被任何人抢，但 Agent 不能抢任何人"。

**（5）公平分享（Admission Fair Sharing）作用在"准入时刻"，不在"调度时刻"。** 它按 `spec.fairSharing.weight` 计算各 CQ 的加权份额，优先准入低份额队列。这与 TidalAgent 的 DRF 公平调度（brief §5.3）是**两个不同层次**的公平：Kueue 保证"租户之间不互相饿死"，平台侧 DRF 保证"员工之间不互相饿死"。二者不冲突，但必须明确职责边界，否则会出现"双重加权"导致的份额扭曲。

**（6）Topology-Aware Scheduling（TAS）解决的是"Pod 之间的物理距离"。** 它在 Kueue v0.14 起为 beta 且默认开启，通过 `Topology` 对象 + 节点标签定义层级（block/rack/host），再用 PodTemplate 注解表达约束：

```yaml
# PodTemplate 注解：一组 Pod 必须落在同一个 rack 内
annotations:
  kueue.x-k8s.io/podset-required-topology: topology.kubernetes.io/zone
  kueue.x-k8s.io/podset-group-name: tp-group
```

TAS 的代价是 Kueue 必须**跟踪全部节点与 Pod**，内存与调度开销随集群规模线性增长。1250 节点 / 60k Pod 的量级下这是可接受的，但必须给它独立的资源配额与独立的 APF 流控（见 §2.5.3）。

**（7）DRA 集成已经可用。** Kueue 从 v0.15 起把 DRA 的 `DeviceClass` 纳入 ClusterQueue 配额记账，可以像 cpu/memory 一样对 GPU、MIG 切片、RDMA 网卡做配额。这意味着未来"Agent 申请 MIG 切片"和"Agent 申请 CPU"可以用同一套配额语言表达。

**（8）Kueue 的短板必须说清楚。** 它不做 gang（依赖 JobSet 或 K8s 1.35+ 原生 Workload API）、不做 bin-packing、不做 NUMA/LLC 感知、不做 GPU 共享、不做碎片整理。这些都不是"没做完"，而是**架构上就不属于它**。选 Kueue 的前提是承认这些能力由别的层补齐。

### 2.2.3 Volcano：完整批调度器

Volcano 是 CNCF 毕业项目，2025 年 9 月发布 v1.13，核心能力是**gang scheduling + 队列 + 抢占回收 + 拓扑感知**。

它的对象模型是 `Queue`（带 `weight`、`capability`、`reclaimable`）与 `Job`（`minAvailable` 表达 gang 规模，`tasks` 表达角色）。调度时 Volcano 会"攒够 `minAvailable` 个 Pod 才一起绑定"，否则整组等待。

```yaml
apiVersion: scheduling.volcano.sh/v1beta1
kind: Queue
metadata:
  name: tidal
spec:
  weight: 1
  capability:
    cpu: "100"
    memory: 200Gi
  reclaimable: true          # 允许其他队列回收本队列空闲资源
---
apiVersion: batch.volcano.sh/v1alpha1
kind: Job
metadata:
  name: agent-gang
spec:
  minAvailable: 8
  schedulerName: volcano
  queue: tidal
  policies:
  - event: PodEvicted
    action: Requeue
  tasks:
  - name: worker
    replicas: 8
    template:
      spec:
        containers:
        - name: c
          image: busybox
          resources:
            requests: {cpu: "2", memory: 4Gi}
```

Volcano 的优势在于"一站式"：配额、公平、gang、拓扑、回收全在调度循环里完成，语义一致、延迟低。代价是它是一个**全量调度器**——集群里所有 Pod 都要经过它（或至少所有它接管的 Pod），它的一次 GC 停顿、一次 leader 选举都会影响全集群。

已知的工程坑：GitHub issue #5805（2026-07）报告"gang PodGroup 可能永久卡死"——当 gang 依赖的节点被 cordon/drain 后恢复，容量计算可能不一致，导致 PodGroup 永久 Pending。这类问题在"节点频繁打标签/驱逐"的潮汐场景里被放大，是需要重点评估的风险。

### 2.2.4 YuniKorn

Apache 顶级项目，源自 Hadoop YARN 的调度思想。核心是**层级队列（queue hierarchy）+ 队列内 DRF + gang**，对 Spark、Flink 这类"多租户、长作业、按队列分额"的场景非常成熟（EMR on EKS、Cloudera 均有生产案例）。

它的定位与 Volcano 重叠但侧重点不同：Volcano 偏 AI/HPC（拓扑、gang、GPU），YuniKorn 偏大数据（层级队列、预留、弹性队列）。对 TidalAgent 而言，YuniKorn 的层级队列模型其实与"平台→团队→员工"的三级配额很契合，但它的生态在 AI 方向明显弱于 Volcano 和 Kueue，且需要替换调度器。**结论：不作为候选。**

### 2.2.5 NVIDIA KAI Scheduler

2025 年 4 月 NVIDIA 把 Run:ai 的调度器开源为 KAI Scheduler（前身 CHI Scheduler）。它的差异化在**GPU 分数化 + gang + 队列**三者一体：

- 分数 GPU：一个 Pod 可以申请 `0.5` 张卡，多个 Pod 共享一张物理卡；
- gang scheduling：保证分布式作业整组启动；
- 层级队列与配额：类似 Volcano 的 Queue；
- 2026-06 起集成 **HAMi-core**，获得 GPU 显存硬隔离能力；
- 2026-10 与 CUDA 13.4 的 GPU-fractioning 集成（v0.18.0），成为首个支持显存强制隔离的调度器。

KAI 的问题在于"绑定 NVIDIA 生态 + 绑定 GPU 场景"。TidalAgent 的主链路是 CPU 批处理，GPU 只是 P2 的可选扩展；为了一个 P2 能力引入一个全量调度器，性价比极低。**结论：仅作为 P2 GPU 共享路线的参考实现，不引入。**

### 2.2.6 kube-scheduler 插件与原生 gang

**scheduler-plugins/coscheduling**：通过 `PodGroup` CRD + `Permit` 阶段的等待机制实现 gang。它的优点是"不动 kube-scheduler 主体"，缺点是 PodGroup 是外部 CRD、与 Job 控制器无协同、超时后的回滚语义弱。项目维护活跃度在 2024 年后明显下降，社区方向已转向原生 API。

**原生 Workload API（K8s 1.35 → 1.37）**：这是 2025-2026 年最重要的变化。1.35 引入 `Workload` API 与 gang scheduling 的 alpha 实现（`GangScheduling` feature gate，默认关闭），1.36 继续推进，到 1.37（2026-08 发布）Workload/PodGroup API 与 gang scheduling 进入 **beta**。其语义是"kube-scheduler 等到同组 Pod 都到达同一调度阶段后再一起决策，超时则整组回退"。

对 TidalAgent 的意义：**如果 2027 年需要 gang，优先用原生 API 而不是引入 Volcano**。原生方案不增加调度器数量，故障半径最小。当前（2026-11）建议在测试集群验证 1.37 的 beta 行为，生产暂不依赖。

### 2.2.7 横向对比

| 维度 | Kueue | Volcano | YuniKorn | KAI Scheduler | scheduler-plugins | 原生 Workload API |
|---|---|---|---|---|---|---|
| 定位 | 准入层 | 全量批调度器 | 全量批调度器 | 全量 GPU 调度器 | 调度器插件 | 调度器内置 |
| 是否替换 kube-scheduler | 否 | 是/并列 | 是 | 是/并列 | 否 | 否 |
| 配额模型 | CQ + Cohort + 借调 | Queue + capability | 层级队列 | 层级队列 | 无 | 无 |
| 公平性 | 准入时加权公平 | 队列 DRF | 队列 DRF | 队列公平 | 无 | 无 |
| Gang | 需 JobSet/原生 | 原生 `minAvailable` | 原生 | 原生 | 插件 | 原生（1.37 beta） |
| 拓扑感知 | TAS（block/rack/host） | NVLink/rack 域 | 弱 | 强（GPU 拓扑） | 弱 | 无 |
| GPU 共享 | 仅配额记账 | 依赖 device plugin | 依赖 device plugin | 分数 GPU + 显存隔离 | 无 | DRA |
| DRA | 已集成（v0.15+） | 部分 | 无 | 部分 | 无 | 原生 |
| 故障半径 | 小（只挡准入） | 大（全集群） | 大 | 大 | 中 | 无 |
| 运维复杂度 | 低 | 高 | 高 | 高 | 中 | 低 |
| 与本项目契合度 | **高** | 中 | 低 | 低 | 低 | 观察 |

### 2.2.8 选型结论与 Volcano 切换条件

**结论：Kueue 作为唯一准入层，kube-scheduler 作为唯一放置层。** 理由按权重排序：

1. **故障半径**。Kueue 不可用时，已运行的 10,000 个 Agent Pod 与全部推理 Pod 不受影响，只是新任务排队；Volcano 不可用时，全集群调度停摆。对于一个"夜间批处理、白天让路"的系统，前者的最坏情况是"今晚少跑一批"，后者是"明早推理起不来"。
2. **职责单一**。TidalAgent 的潮汐逻辑（窗口、headroom、DRF、抢占）已经在 `tidal-scheduler` 里用 Python 实现了（brief §5）。Kueue 只需要承接"配额记账 + 原子准入"这一件事，二者边界清晰。若用 Volcano，平台侧队列与 Volcano Queue 会出现**两套队列语义**，任何一次配额变更都要双写，长期必然不一致。
3. **演进路径**。Kueue 的 TAS、DRA、Hierarchical Cohort、Fair Sharing 都在快速补齐，且与 K8s 上游（DRA、Workload API）同向演进。Volcano 的能力更"完成"，但演进方向是独立的。
4. **可逆性**。Kueue 是"加法"，可以随时摘掉（把 Job 的 `suspend` 置 false 即可绕过）；Volcano 是"替换"，迁移成本高得多。

**Volcano 切换条件（满足任意两条即启动评估）：**

| 触发条件 | 量化阈值 | 说明 |
|---|---|---|
| T-1 gang 需求常态化 | 需要 gang 的任务占比 > 5%，且原生 1.37 gang 无法覆盖（如需跨 Job 的复合 gang） | 当前 Agent 任务均为单 Pod，不满足 |
| T-2 需要调度时刻的队列公平 | Kueue 的准入时公平无法满足（例如需要"运行中动态调整份额"） | 当前 DRF 在平台侧，不满足 |
| T-3 需要调度器级 bin-packing / 碎片整理 | 节点碎片率 > 15%，且 descheduler 无法收敛 | 需先在 P0 压测中测量 |
| T-4 准入吞吐不足 | Kueue 准入延迟 p99 > 5s（在 500 workload/s 下） | 需压测验证 |
| T-5 需要 MPI/HPC 原生语义 | 出现 MPIJob、TensorFlowJob 等 Volcano 原生 CRD 需求 | 当前无 |

**中间路线（推荐预留）**：Kueue + Volcano **并存**——Volcano 只接管带 `schedulerName: volcano` 的 gang 队列，其余 Pod 仍走 default-scheduler。这样 gang 能力是"按需启用"而非"全局替换"，故障半径可控。此方案需要自研一层"Kueue 准入 → Volcano 放置"的适配（Kueue 设置 `suspend=false` 后由 Volcano 接管），工程量约 2-3 人周，建议在 P1 评估。

### 2.2.9 对 TidalAgent 的启示

1. **`tidal-scheduler` 不要重复实现配额**。brief §5.3 的 DRF 是"员工间公平"，Kueue 的 ClusterQueue 是"租户间配额"。实现时应让 `tidal-scheduler` 输出"这个任务该进哪个 LocalQueue"，把"能不能进"交给 Kueue。否则两套配额系统必然打架。
2. **潮汐开关做成 ClusterQueue 的一次 patch**，而不是删除/重建队列。`stopPolicy: HoldAndDrain` 是天然的实现，且驱逐是优雅的。
3. **Cohort 设计要预留"训练"这个第三方**。训练任务白天也要跑，且优先级高于 Agent。建议三个 CQ：`cq-inference`（不借出）、`cq-training`（可借出、可回收）、`cq-tidal-agent`（只借入）。Agent 永远只能吃"两者都不用的部分"。
4. **给 Kueue 单独的 APF 流控与资源配额**。Kueue 的 TAS 会 watch 全部 Pod，在 60k Pod 规模下它的 LIST/WATCH 是 apiserver 的显著负载，必须与业务流量隔离（见 §2.5.3）。
5. **不要在 P0 引入 gang**。Agent 任务是单 Pod 的代码执行，gang 是伪需求。等到出现"多机代码评测/分布式仿真"再评估。

---

## 2.3 在离线混部：把 GPU 节点的 CPU 榨出来

### 2.3.1 为什么 GPU 节点的 CPU 混部比普通混部更难

普通在离线混部（电商大促那种）的在线业务是**无状态 Web 服务**，延迟容忍度在百毫秒级，被干扰了顶多 P99 抖一下。GPU 节点的"在线业务"是**推理服务**，它的延迟容忍度是**毫秒级**，而且干扰路径更隐蔽：

- 推理的 prefill 阶段是**计算密集 + 内存带宽密集**，decode 阶段是**访存密集 + 极低 CPU 占用**；
- 一旦 Agent 的编译任务把 LLC（末级缓存）打满，decode 的 token 间隔（TPOT）会直接从 20ms 抖到 80ms；
- 一旦 Agent 的内存分配触发 kswapd，整个节点的推理进程会同时卡顿（内核态全局锁）；
- 一旦 Agent 把 CPU 频率拉满导致全核降频（turbo 回落），单线程的 tokenizer 会成为新瓶颈。

所以**"CPU 用了多少"不是关键指标，"CPU 怎么用"才是**。一个 40% CPU 利用率的编译任务，对推理的伤害可能大于一个 80% 利用率的 sleep 循环。

### 2.3.2 Koordinator：QoS 分级 + 动态压制

Koordinator（阿里开源，CNCF Sandbox）的核心是**把 Pod 分成 QoS 等级，用内核机制保证高等级不被低等级拖累**。

**QoS 等级**（按优先级从高到低）：

| 等级 | 含义 | 典型负载 | 资源保障方式 |
|---|---|---|---|
| LSE | Latency Sensitive Exclusive | 独占核的推理/数据库 | cpuset 独占 + 绑核 |
| LSR | Latency Sensitive Reserved | 需要预留的在线服务 | cpuset 预留 |
| LS | Latency Sensitive | 普通在线服务 | cgroup 权重 + 压制 BE |
| BE | Best Effort | 离线批处理 | 仅用"回收资源"，随时被压 |

Agent Pod 应标记为 `BE`：

```yaml
metadata:
  labels:
    koordinator.sh/qosClass: BE
```

**CPU Suppress** 是核心机制：koordlet 在每个节点上监控 CPU 利用率，超过阈值就**收缩 BE 的 cpuset**（不是限流，是直接把核从 BE 的可用集合里拿掉），让 BE 让出物理核给 LS。

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: slo-controller-config
  namespace: koordinator-system
data:
  resource-threshold-config: |
    {
      "clusterStrategy": {
        "enable": true,
        "cpuSuppressThresholdPercent": 65
      }
    }
```

配置项很克制：只有一个 `cpuSuppressThresholdPercent`（默认 65）。它的语义是"节点 CPU 利用率超过 65% 就开始压 BE"，压的方式是改 `/sys/fs/cgroup/cpuset/kubepods.slice/kubepods-besteffort.slice/cpuset.cpus`。这个设计的精妙之处在于**压制是"减核"而非"限流"**：限流（cpu.max）会让 BE 的线程被 throttle，产生调度延迟；减核会让 BE 自然地在更少的核上排队，对 LS 的缓存/内存带宽干扰更小。

**干扰检测**：Koordinator 的 `performance-collector` 采集容器的 CPI（Cycles Per Instruction）、PSI、cache miss 等指标，用 CPI 相对基线（"单独运行时的 CPI"）的比值判断干扰程度。2025 年 7 月的 C-Koordinator 论文（arXiv 2507.18005）进一步提出**预测式 CPI 检测**——因为实时 CPI 在短窗口内噪声很大，直接阈值判断会误报，改为用历史序列预测"接下来是否会劣化"，提前压制而不是事后补救。这个思路对 TidalAgent 很有价值：Agent 任务是**突发的**（一次 `go build` 几秒钟打满），事后检测永远慢半拍。

**Koordinator 的局限**：它的强项是 CPU/内存混部，对 GPU 本身无感知；`Batch` CRD 的 gang 能力弱于 Volcano；大规模（>1000 节点）下 koordlet 的心跳与指标上报需要调优（内部经验：默认 15s 心跳在 1250 节点时会给 apiserver 带来约 80 QPS 的额外写压力）。

### 2.3.3 Katalyst：潮汐节点池的"另一条路"

Katalyst（字节开源，CNCF Sandbox）的抽象与 Koordinator 不同：它不强调"QoS 等级"，而强调**"资源池"与"超卖"**。

| 概念 | 含义 |
|---|---|
| `shared_cores` | 在线负载，使用普通 cpu/memory request |
| `reclaimed_cores` | 离线负载，使用扩展资源 `resource.katalyst.kubewharf.io/reclaimed_millicpu` |
| 动态超卖 | `reclaim = allocatable - ceil(reserve + max(usage, load1m, load5m))` |
| 潮汐节点池 | 整节点在"在线模式"与"离线模式"之间翻转 |

Agent Pod 的写法：

```yaml
metadata:
  annotations:
    katalyst.kubewharf.io/qos_level: reclaimed_cores
spec:
  containers:
  - name: agent
    resources:
      requests:
        resource.katalyst.kubewharf.io/reclaimed_millicpu: "2k"
        resource.katalyst.kubewharf.io/reclaimed_memory: 4Gi
```

Katalyst 的**潮汐节点池**（v0.4.0 引入）是本章最值得关注的概念之一：它不是"在每台机器上混部"，而是**把一批节点整体切换到离线模式**——在线 Pod 被迁走，节点打上 `NoScheduleForReclaimedTasks` 的反向 taint 被移除，整机交给离线。这与 TidalAgent 的"夜间批量"在语义上高度一致。

但它有一个致命前提：**节点上不能有不能迁走的在线负载**。H800 节点上的推理 Pod 是常驻的、有状态的（加载了 80GB 模型权重），迁移一次要几分钟。因此"整机翻转"在 TidalAgent 场景里只适用于**专门的 Agent 节点池**（如果未来扩容），而不适用于现有推理节点。

Katalyst 的驱逐体系比 Koordinator 更细：`reclaimed-resource-pressure-eviction-plugin`（超卖比超过阈值，默认 5）、`memoryEvictionPlugin`（NUMA 级 + 系统级 kswapd 检测）、load 插件（软阈值打 `CPUPressure` taint、硬阈值驱逐线程最多的 Pod）、以及"集中式兜底"（约 10 分钟未 Ready 打 `NoScheduleForReclaimedTasks`，约 20 分钟驱逐全部 reclaimed Pod）。这套"分级熔断"设计值得 TidalAgent 在自己的 watchdog 里借鉴。

### 2.3.4 Crane

Crane（腾讯开源，CNCF Sandbox）的定位是 **FinOps + 弹性**，核心能力是 EHPA（Effective Horizontal Pod Autoscaler，基于预测的弹性）、QoS（基于负载的离线任务压制）、Recommendation（资源推荐）。它的混部能力与 Koordinator 同源但更轻量，缺少 cpuset 级别的精细编排。

对 TidalAgent 的价值主要在 **EHPA 的预测式伸缩**：如果未来 Agent 任务有明显的"波峰波谷"（比如每晚 20:00 的提交洪峰），可以用预测式伸缩提前预热镜像/节点。但 MVP 阶段不需要。**结论：不引入，仅借鉴其预测思路。**

### 2.3.5 干扰机理与防护清单

把干扰拆成六条路径，逐条给防护手段：

| 干扰路径 | 机理 | 对推理的影响 | 防护手段 |
|---|---|---|---|
| LLC 争抢 | Agent 的大内存遍历冲刷 L3 | TPOT 抖动 2-4 倍 | cpuset 隔离 + Intel CAT/RDT 划分 L3 way（Xeon 8480+ 支持） |
| 内存带宽 | Agent 的 memcpy/编译打满 DDR5 通道 | prefill 变慢、decode 抖动 | MBA（Memory Bandwidth Allocation）限流 + NUMA 绑定 |
| 跨 NUMA 访问 | Agent Pod 的 CPU 与内存不在同一 node | 延迟翻倍 | Topology Manager `single-numa-node` 策略（仅对 LS 生效） |
| kswapd / 内存回收 | Agent 内存超卖触发全局回收 | 全节点停顿（最严重） | `memory.high` 软限 + Katalyst memory eviction + 禁用 swap |
| 中断/软中断 | Agent 的网络流量打到推理的网卡队列 | 尾延迟尖刺 | IRQ affinity 绑到预留核 + `isolcpus` |
| 频率/功耗墙 | 全核满载导致 turbo 回落 | 单线程 tokenizer 变慢 | 限制 BE 的并发核数（减核而非限流） |

**GPU 节点的特殊约束**：H800 节点的 CPU 通常与 GPU 共享 PCIe switch 与 NUMA 域。8 张 GPU 分属 2 个 NUMA node（每 node 4 卡），推理进程的 dataloader/tokenizer 线程必须与 GPU 在**同一 NUMA**，否则 PCIe 传输延迟会吃掉混部收益。这意味着 Agent Pod 不能无差别地散布在所有核上，必须避开"GPU 亲和核"。

**一个必须做的实测**：在真实 H800 节点上跑基线——(a) 仅推理；(b) 推理 + 40% CPU 的编译负载（无防护）；(c) 推理 + 同样负载（Koordinator BE + cpuset 隔离）。测量 TTFT p99、TPOT p99、GPU SM 利用率、节点 CPI。这三组数据决定了 `headroom` 函数的系数（brief §5.2），不能拍脑袋。

### 2.3.6 对 TidalAgent 的启示

1. **MVP 必须上 Koordinator，不是"可选"**。brief §4 把 Koordinator 标为"MVP 可选"，这是一个风险判断错误：没有内核级压制，10,000 个 Agent Pod 在 1250 个节点上跑，推理 SLO 必然击穿。建议提升为 P0 必选。
2. **Agent Pod 一律标 `koordinator.sh/qosClass: BE`**，并在 LimitRange 里强制。BE 的语义是"可被无条件牺牲"，与 Agent 的"可抢占"定位完全一致。
3. **`cpuSuppressThresholdPercent` 不要用默认 65**。H800 节点的推理本身就会吃掉 20-30% CPU，65% 的阈值意味着 Agent 只能用到 35%，过于保守。建议按 headroom 模型反推：若目标 TPOT p99 允许 10% 劣化，阈值可设到 75-80%，需实测标定。
4. **用"减核"而非"限流"**。这是 Koordinator 的核心设计，也是 TidalAgent 在自研任何压制逻辑时应遵循的原则：`cpuset` 变更比 `cpu.max` 对缓存友好得多。
5. **干扰检测要"预测"而非"反应"**。借鉴 C-Koordinator 的思路，watchdog 不应等 SLO 击穿才动作，而应用 Agent 任务的**提交速率 + 历史 CPI 曲线**预测未来 5 分钟的干扰，提前降速。
6. **Katalyst 的"分级熔断"值得抄**：软阈值打 taint（阻止新 Pod）、硬阈值驱逐（减少现有 Pod）、超时兜底（整节点隔离）。TidalAgent 的 watchdog 应该实现同样的三级。

---

## 2.4 潮汐调度模式

### 2.4.1 三种实现路径的对比

"夜间跑批、白天让路"有三种实现方式，成本与风险差异巨大：

| 路径 | 机制 | 切换延迟 | 中断风险 | 适用性 |
|---|---|---|---|---|
| A. 改配额 | patch ClusterQueue 的 nominalQuota / lendingLimit / stopPolicy | 毫秒级 | 无（已运行的不受影响） | **首选** |
| B. 优雅驱逐 | Kueue `HoldAndDrain` / 平台主动 checkpoint + 删 Pod | 分钟级 | 低（有 grace period） | 窗口关闭时 |
| C. 节点 drain | `kubectl drain` + PDB | 十分钟级 | 中（PDB 可能阻塞） | 仅维护场景 |

**关键结论：A 是常态，B 是收尾，C 基本不该用。** 因为物理节点不换（§2.1），drain 节点只会把 Agent Pod 赶到别的节点，而别的节点同样要在早上让路——这是一次纯粹的无效搬迁，还会引发镜像重拉、PVC 重挂、启动风暴。

### 2.4.2 窗口状态机

把 brief §5.1 的窗口引擎落成 Kueue 上的具体动作：

| 时刻 | 动作 | 实现 |
|---|---|---|
| 19:55 | 预热：把 `cq-tidal-agent.nominalQuota` 从 0 调到 20k | patch CQ |
| 20:00 | 开闸：`stopPolicy: None`，`lendingLimit` of `cq-inference` 设为 60k | patch 两个 CQ |
| 20:00–08:00 | 动态调节：watchdog 按 headroom 调整 nominalQuota（0.35 开、0.20 停） | 每 30s patch |
| 07:45 | 收尾：`stopPolicy: HoldAndDrain`，停止准入并优雅驱逐 | patch CQ |
| 08:00 | 关闸：`cq-inference.lendingLimit: 0`，`cq-tidal-agent.nominalQuota: 0` | patch 两个 CQ |

注意 07:45 与 08:00 的**错位**：先停止准入（15 分钟缓冲），再关闭借出。这个顺序保证了"不会有一批任务在 07:59 被准入、08:00 立刻被驱逐"。

### 2.4.3 PriorityClass 抢占链

K8s 原生抢占是"最后一道防线"，它的语义是：高优先级 Pod 无法调度时，驱逐低优先级 Pod 腾出资源。设计要点：

```yaml
apiVersion: scheduling.k8s.io/v1
kind: PriorityClass
metadata:
  name: tidal-inference
value: 100000
globalDefault: false
preemptionPolicy: PreemptLowerPriority
description: "在线推理，绝不可被抢占"
---
apiVersion: scheduling.k8s.io/v1
kind: PriorityClass
metadata:
  name: tidal-training
value: 10000
preemptionPolicy: PreemptLowerPriority
description: "训练任务，可抢占 Agent"
---
apiVersion: scheduling.k8s.io/v1
kind: PriorityClass
metadata:
  name: tidal-agent
value: 1000
preemptionPolicy: PreemptLowerPriority
description: "潮汐 Agent，可被任何高优先级抢占"
---
apiVersion: scheduling.k8s.io/v1
kind: PriorityClass
metadata:
  name: tidal-agent-spot
value: 100
preemptionPolicy: Never
description: "尽力而为型 Agent，不抢占任何人"
```

设计原则：

1. **优先级数值要拉开量级**（100k / 10k / 1k / 100），避免"多加一个业务就撞车"。K8s 保留 1e9 以上给系统组件，不要碰。
2. **Agent 内部再分两档**：`tidal-agent`（可被抢）与 `tidal-agent-spot`（`preemptionPolicy: Never`，绝不抢别人）。后者用于"用户明确接受可能跑不完"的低价值任务。
3. **不要让 Agent 抢占 Agent**。`withinClusterQueue: LowerPriority` 在 Kueue 层面已经禁止了同队列抢占；PriorityClass 层面也要保证 Agent 之间不互相触发原生抢占，否则会产生"抢占风暴"（一批 Pod 互相驱逐，谁也没跑成）。
4. **原生抢占与 Kueue 抢占是两套机制，必须避免叠加**。Kueue 的 `stopPolicy` 已经能优雅驱逐；如果同时让 kube-scheduler 做 PriorityClass 抢占，会出现"Kueue 正在优雅终止 Pod，scheduler 又把它强杀"的双重动作。建议：**Agent 的 PriorityClass 全部设 `preemptionPolicy: Never`，把抢占权收归 Kueue 与 watchdog**，原生抢占只保留给推理/训练。

### 2.4.4 优雅排水与 PDB

`kubectl drain` 的正确用法（仅在节点维护时）：

```bash
kubectl drain node-1234 \
  --ignore-daemonsets \
  --delete-emptydir-data \
  --grace-period=120 \
  --timeout=600s
```

PDB 是排水不卡死的关键：

```yaml
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: vllm-inference
  namespace: inference
spec:
  minAvailable: 90%
  unhealthyPodEvictionPolicy: AlwaysAllow   # 关键：允许驱逐不健康的 Pod
  selector:
    matchLabels: {app: vllm}
```

`unhealthyPodEvictionPolicy: AlwaysAllow` 是 2026 年的必备项：默认策略下，一个 `CrashLoopBackOff` 的 Pod 会永久阻塞 drain，导致维护窗口无限延长。这个坑在生产中被反复踩到。

**Agent 侧不需要 PDB**。Agent 是可牺牲的，给它设 PDB 只会让排水变慢。正确做法是**让 Agent 的 `terminationGracePeriodSeconds` 足够短**（60-120s），并在收到 SIGTERM 时快速 checkpoint 退出。

### 2.4.5 descheduler

descheduler 的作用是"把放错位置的 Pod 赶走"，常用插件：

- `RemoveDuplicates`：同一 ReplicaSet 的多个 Pod 挤在同一节点；
- `LowNodeUtilization`：节点利用率不均；
- `RemovePodsViolatingTopologySpreadConstraint`：违反拓扑分布。

对 TidalAgent 的适用性判断：

- **不需要 `LowNodeUtilization`**。Agent Pod 的放置由 kube-scheduler 的 `NodeResourcesFit`（LeastAllocated 打分）天然打散，不需要额外整理。
- **需要 `RemovePodsViolatingTopologySpreadConstraint`**。10,000 个 Pod 在 1250 节点上，如果某些节点被推理占满 CPU，Agent 会挤在剩余节点上，形成"热点"。用 `topologySpreadConstraints` + descheduler 兜底可以缓解。
- **绝对不要用 `RemovePodsHavingTooManyRestarts`**。Agent 任务失败重试是常态，这个插件会把正在重试的 Pod 反复驱逐。

```yaml
apiVersion: descheduler/v1alpha2
kind: DeschedulerPolicy
profiles:
- name: tidal-balance
  pluginConfig:
  - name: DefaultEvictor
    args:
      evictLocalStoragePods: false
      maxNoOfPodsToEvictPerNamespace: 200    # 防止驱逐风暴
      nodeFit: true
  plugins:
    balance:
      enabled: [RemovePodsViolatingTopologySpreadConstraint]
    evict:
      enabled: []
```

`maxNoOfPodsToEvictPerNamespace` 必须设，否则一次 deschedule 周期可能驱逐上千 Pod，直接把 apiserver 打挂。

### 2.4.6 检查点与恢复

Agent 任务的检查点协议（brief §5.4）在 K8s 侧的落地：

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: agent-7f3c9a
  namespace: tidal-u-1024
  labels:
    kueue.x-k8s.io/queue-name: lq-u-1024
    tidal.io/task-id: "7f3c9a"
spec:
  suspend: true
  backoffLimit: 3
  activeDeadlineSeconds: 21600
  ttlSecondsAfterFinished: 3600
  podFailurePolicy:
    rules:
    - action: Ignore                    # 被抢占不算失败，不计入 backoffLimit
      onPodConditions:
      - type: DisruptionTarget
        status: "True"
    - action: FailJob                   # 业务码 42 = 不可重试
      onExitCodes:
        containerName: agent-runtime
        operator: In
        values: [42]
  template:
    spec:
      priorityClassName: tidal-agent
      restartPolicy: Never
      terminationGracePeriodSeconds: 120
      runtimeClassName: gvisor
      containers:
      - name: agent-runtime
        image: registry/tidal/agent-runtime:1.0
        resources:
          requests: {cpu: "2", memory: 4Gi}
          limits:   {cpu: "2", memory: 4Gi}
```

三个关键点：

1. **`podFailurePolicy` 的 `DisruptionTarget` 规则**是抢占场景的核心。K8s 会给因驱逐/抢占而终止的 Pod 打上 `DisruptionTarget=True` 条件；用 `action: Ignore` 可以让这类终止不消耗 `backoffLimit`，否则一次潮汐收尾就会把任务的重试次数耗光。
2. **`ttlSecondsAfterFinished: 3600`** 是必须的。10,000 个 Job 如果永久保留，etcd 会持续膨胀，Job 控制器的 LIST 也会变慢（见 §2.5.6）。
3. **检查点存对象存储，不存 PVC**。Pod 被驱逐后 PVC 可能被重新挂到别的节点，跨可用区的 PVC 重挂是分钟级的；对象存储是秒级的。Agent 运行时应实现"每 N 步或每 M 秒写一次 checkpoint"，并在 SIGTERM 时做最后一次 flush。

**恢复路径**：Pod 被驱逐 → Job 控制器重建 Pod（`backoffLimit` 未耗尽）→ 新 Pod 启动 → 运行时从对象存储读 `checkpoint/{task_id}/latest` → 从断点继续。整个过程对用户不可见，只需保证 checkpoint 的写入是**幂等 + 原子**的（先写临时 key，再 rename）。

### 2.4.7 对 TidalAgent 的启示

1. **`tidal-scheduler` 的核心输出是"patch 哪个 ClusterQueue 的哪个字段"**，而不是"删哪个 Pod"。把潮汐实现为配额变更，系统的可观测性与可回滚性都会好一个数量级。
2. **窗口关闭用 `HoldAndDrain`，不要用 drain 节点**。前者只影响 Agent，后者会影响同节点的推理（哪怕有 PDB，也会触发 reschedule 风暴）。
3. **Agent 的 PriorityClass 全部 `preemptionPolicy: Never`**，抢占权收归平台。这是避免"双重抢占"的唯一办法。
4. **`podFailurePolicy` 必须处理 `DisruptionTarget`**，否则抢占会把重试预算吃光——这是一个非常容易漏掉、又必然踩到的坑。
5. **descheduler 只开一个插件**，且必须限流。它是"锦上添花"，不是"雪中送炭"，配错了会变成故障源。
6. **检查点写对象存储而非 PVC**，且必须幂等原子。这决定了"被抢占后能否真的恢复"，而不是"重新跑一遍"。

---

## 2.5 万级规模的瓶颈与调优

### 2.5.1 先算清楚账

brief §7 的容量模型需要修正一处：**"10,000 并发 × 2 vCPU = 20,000 vCPU"是申请量，不是使用量**。Agent 任务的实际 CPU 使用是**尖峰型**的（编译时打满，等 LLM 响应时接近 0），平均利用率约 15-25%。这意味着：

- 申请量 20,000 vCPU，实际占用约 4,000-5,000 vCPU；
- 1250 节点夜间闲置 125,000 vCPU，Agent 只用了 4%；
- 密度上限 48 Pod/节点 × 1250 = 60,000，10,000 并发只用到 17%。

**所以容量完全不是约束，真正的约束是"干扰"与"控制面写放大"。** 这个判断很重要，因为它改变了优化方向：不要去优化"如何塞下更多 Pod"，而要去优化"如何让 10,000 个 Pod 的创建/删除不把 apiserver 打挂"。

**写放大估算**（这是本章最需要实测的数字）：

| 环节 | 每任务写次数 | 10,000 任务合计 |
|---|---|---|
| 创建 Job | 1 | 10,000 |
| Kueue 创建/更新 Workload | 3-5 | 30,000-50,000 |
| Job 控制器创建 Pod | 1 | 10,000 |
| kubelet 更新 Pod status | 3-5 | 30,000-50,000 |
| Job 控制器更新 Job status | 2-3 | 20,000-30,000 |
| 删除 Pod / Job（含 GC） | 2-3 | 20,000-30,000 |
| **合计** | **12-18** | **120,000-180,000** |

如果这 10,000 个任务集中在 2 小时内完成（潮汐窗口的典型形态），平均写 QPS 是 17-25，看起来很低。但**峰值**才是问题：如果准入是 500 任务/5s 的批量，那么 Pod 创建速率是 100 Pod/s，对应的写 QPS 峰值约 **600-900**。这个数字必须在 apiserver 的 `--max-mutating-requests-inflight` 预算内。

### 2.5.2 etcd

官方支持的规模上限是 **5,000 节点 / 150,000 Pod / 300,000 容器**（K8s v1.37 文档，2026-02 更新）。本项目 1,250 节点 / 峰值 60,000 Pod，在"对象数量"维度是安全的，但 etcd 的性能取决于**写入速率**与**存储延迟**，不是对象数。

关键调优：

| 参数 | 建议值 | 说明 |
|---|---|---|
| `--quota-backend-bytes` | `8589934592`（8 GiB） | 默认 2 GiB 太小，10k Job 场景容易触发 alarm |
| `--auto-compaction-retention` | `1h` | 潮汐场景写入集中，1 小时压缩一次 |
| `--snapshot-count` | `10000` | 默认 100k 会导致 WAL 过大 |
| `--heartbeat-interval` | `100` | 默认 100ms，跨 AZ 部署时可到 200 |
| `--election-timeout` | `1000` | 必须是 heartbeat 的 10 倍 |
| 存储 | 本地 NVMe，`fsync` 延迟 < 1ms | **这是最关键的一项**，云盘/网络盘必然不达标 |

**必须监控的指标**：`etcd_disk_wal_fsync_duration_seconds` 的 p99（应 < 10ms）、`etcd_server_leader_changes_seen_total`（应长期为 0）、`etcd_mvcc_db_total_size_in_bytes`（应 < quota 的 60%）。

**不要在潮汐窗口内做 etcd 备份**。etcd 的 snapshot 会持有读锁，在写入高峰时做备份会直接导致 apiserver 超时。备份应放在白天推理高峰（写入低谷）——这与"备份要避开业务高峰"的直觉相反，因为这里的"业务高峰"是夜间。

### 2.5.3 apiserver

apiserver 是万级规模下最先撑不住的组件，调优分四层：

**（1）并发与限流**

```
--max-requests-inflight=3000
--max-mutating-requests-inflight=1000
--watch-cache-sizes=pods#5000,jobs#2000
--default-watch-cache-size=200
--event-ttl=1h
--audit-log-maxbackup=3
```

`--max-mutating-requests-inflight=1000` 是写 QPS 的上限。按 §2.5.1 的峰值 600-900，这个值需要留 30% 余量；如果实测不够，优先**降低准入速率**（把 `500 任务/5s` 改成 `300 任务/3s`），而不是无限加并发——apiserver 的写能力最终受限于 etcd 的 fsync。

**（2）API Priority and Fairness（APF）**

APF 是隔离"谁在打 apiserver"的唯一正确工具。必须为以下客户端建独立 FlowSchema：

```yaml
apiVersion: flowcontrol.apiserver.k8s.io/v1
kind: FlowSchema
metadata:
  name: kueue-controller
spec:
  priorityLevelConfiguration:
    name: workload-low
  matchingPrecedence: 900
  rules:
  - subjects:
    - kind: ServiceAccount
      serviceAccount:
        name: kueue-controller-manager
        namespace: kueue-system
    resourceRules:
    - verbs: ["*"]
      apiGroups: ["*"]
      resources: ["*"]
```

必配的四条流：`kube-controller-manager`（Job 控制器）、`kueue-controller-manager`、`kube-scheduler`、`tidal-runner`。**不给它们建 FlowSchema 的后果是**：Agent 的 Pod 创建洪峰会把 `system:authenticated` 的默认流打满，导致运维 `kubectl` 都连不上——这是万级集群最常见的"雪崩"形态。

**（3）watch cache**

`--watch-cache-sizes=pods#5000` 让 apiserver 为 pods 保留 5,000 个对象的缓存。10k Pod 场景下这能显著降低 etcd 的读压力。但注意：watch cache 越大，apiserver 内存越高（约 1-2 KB/对象），5,000 个 Pod 约 10 MB，可接受。

**（4）数量与副本**

大规模集群建议 **3 个 apiserver 实例 + 前置 LB**，且 `--advertise-address` 必须指向 LB 而非实例 IP（否则 watch 会绕过 LB）。etcd 3 节点起步，5 节点更稳（容忍 2 个故障）。

### 2.5.4 kubelet / controller-manager / scheduler

**kube-controller-manager**：

```
--concurrent-job-syncs=50          # 默认 5，10k Job 场景必须提高
--concurrent-gc-syncs=30
--terminated-pod-gc-threshold=5000 # 默认 12500，降低以减少 etcd 压力
--kube-api-qps=100
--kube-api-burst=200
```

`--concurrent-job-syncs` 是最容易被忽略的一项。默认 5 意味着每秒最多处理 5 个 Job 的状态变更；10,000 个 Job 的创建/完成/删除会严重排队，表现为"任务跑完了但状态半小时没更新"。建议 50，并在压测中验证。

**kube-scheduler**：

```
--kube-api-qps=200
--kube-api-burst=400
profiles:
- schedulerName: default-scheduler
  pluginConfig:
  - name: NodeResourcesFit
    args:
      scoringStrategy:
        type: LeastAllocated
  plugins:
    score:
      enabled:
      - name: NodeResourcesFit
        weight: 2
      - name: PodTopologySpread
        weight: 2
```

`percentageOfNodesToScore` 在 1,250 节点时默认会自动降到约 30%（K8s 会根据集群规模自动计算），不需要手工设。若调度延迟 p99 > 1s，可显式设为 20%。

**kubelet**：

```
--max-pods=64                       # 默认 110，但混部场景要压低
--node-status-update-frequency=30s  # 默认 10s，降低写压力
--kube-api-qps=50
--kube-api-burst=100
--serialize-image-pulls=true
--eviction-hard=memory.available<5%,nodefs.available<10%
--system-reserved=cpu=4,memory=8Gi
--kube-reserved=cpu=2,memory=4Gi
```

`--max-pods=64` 是关键：brief 定的 48 Pod/节点是**业务密度**，kubelet 的 `max-pods` 要留出 DaemonSet（CNI、CSI、DCGM、koordlet、日志采集）的位置。1250 节点 × 64 = 80,000 的硬上限，留足余量。

`--system-reserved` 与 `--kube-reserved` 必须显式设置。默认值在 128 核的机器上严重不足，会导致系统进程与 Agent 争抢，进而影响推理（因为推理也在这台机器上）。

### 2.5.5 informer 与 watch 的压力

`tidal-runner` 用 informer watch Job 状态（brief §7），这是正确的。但要注意：

1. **不要 watch 全集群的 Pod**。`tidal-runner` 只需要 watch 自己创建的 Job（用 label selector），不需要 Pod。watch 全部 Pod 会让 runner 的内存随集群规模线性增长（10k Pod ≈ 200-500 MB）。
2. **用 `metadata.name` 索引而非全量遍历**。informer 的 `Indexer` 要建 `by-task-id` 索引，否则每次状态回写都要 O(n) 遍历。
3. **relist 的代价**。informer 的 resync 周期默认 10 小时，但 watch 断连会触发 relist。10k Job 的 LIST 是 MB 级响应，频繁 relist 会打爆 apiserver。建议 `resyncPeriod` 设为 0（禁用定期 resync），依赖 watch 事件。
4. **不要用多个 informer 监听同一资源**。`tidal-runner`、`tidal-watchdog`、`tidal-apiserver` 如果需要同一份 Job 数据，应该共享一个 informer（或通过一个内部 gRPC 缓存层），而不是各建一个。每个 informer 都是一份独立的 watch 连接与一份独立的内存副本。
5. **watch 的连接数上限**。apiserver 的 `--max-requests-inflight` 包含 watch；1250 个 kubelet 各有一个 Pod watch，加上控制器，总 watch 数约 1,500-2,000。这在 apiserver 的承受范围内，但每个 watch 都占一个 goroutine 与缓冲区，需要监控 `apiserver_longrunning_requests`。

### 2.5.6 Pod churn 与 Job 生命周期

**Pod churn（Pod 创建/删除速率）是万级集群的第一杀手**，比对象总数影响大得多。每一个 Pod 的生命周期涉及：调度（1 次 bind 写）、kubelet 创建（1 次 status 写）、容器启动（多次 status 写）、终止（多次 status 写 + 1 次删除）、GC。10,000 个 Pod 一夜间完成，churn rate 约 1.4 Pod/s（平均），峰值 100 Pod/s。

**Job 生命周期管理**：

| 配置 | 值 | 原因 |
|---|---|---|
| `ttlSecondsAfterFinished` | 3600 | 完成后 1 小时清理，避免 etcd 膨胀 |
| `backoffLimit` | 3 | 与 brief §5.4 一致 |
| `activeDeadlineSeconds` | 21600（6h） | 必须小于潮汐窗口，防止跨窗口残留 |
| `podReplacementPolicy` | `Failed` | 仅在 Pod 失败时替换，不在删除时替换（减少 churn） |
| `completions` / `parallelism` | 1 / 1 | Agent 任务单 Pod，不用 IndexedJob |

**IndexedJob 的坑**：如果未来用 IndexedJob 跑批量任务，必须知道 **k8s issue #116159**——高 completion 数的 IndexedJob 会让 kubelet 性能崩溃，因为已完成的 Pod 会累积在节点上，kubelet 的 Pod 管理循环变成 O(n²)。缓解手段是 `ttlSecondsAfterFinished` + 及时清理，或改用"工作队列模式"（一个 Job 多个 Pod 抢任务）而非"索引模式"。

**Pod GC**：`--terminated-pod-gc-threshold=5000` 让 kube-controller-manager 在终止 Pod 超过 5,000 时开始回收。这个值不能设太大（etcd 膨胀），也不能太小（频繁 GC 本身是写操作）。

### 2.5.7 大规模 namespace 的开销

brief §6 定的是 **Namespace per tenant（员工级）**，即 10,000 个 namespace。这个决策需要正视其代价：

| 开销 | 量级 | 缓解 |
|---|---|---|
| namespace 对象本身 | 10k × ~2KB = 20MB | 可忽略 |
| 每个 namespace 的默认 ServiceAccount + RoleBinding | 10k × 3 对象 = 30k 对象 | 可接受 |
| ResourceQuota 控制器的计算 | 每个 quota 每秒重算一次 | **这是主要开销**，10k quota 会产生持续 CPU 占用 |
| informer 缓存 | 每个控制器都缓存全部 namespace | 内存增加约 200-400MB |
| `kubectl get ns` 类操作 | 响应体 MB 级 | 运维体验下降 |

**建议**：MVP 阶段用 **Namespace per team（约 200-500 个）**，员工级隔离用 `ResourceQuota` 的 `scopeSelector` 或平台侧的 PG 配额表实现。等规模真的到 10,000 员工时再拆。brief §6 的"员工级 namespace"在 10k 量级下是可行的，但**不是最优**，需要一次决策记录（建议提 D-006）。

**如果坚持员工级 namespace**，必须做三件事：(a) 用 `Namespace` 的 `--concurrent-namespace-syncs` 提高控制器并发；(b) 关闭不必要的 admission webhook（每个 webhook 对每次 namespace 创建都有一次网络调用）；(c) 用 `ResourceQuota` 的 `scopeSelector` 而非为每个 namespace 建独立 quota 对象。

### 2.5.8 单集群 vs 多集群

**官方上限 5,000 节点 / 150k Pod**，本项目 1,250 节点 / 60k Pod，**单集群足够**。但这不意味着永远不需要多集群。边界条件：

| 触发多集群的条件 | 本项目现状 | 判断 |
|---|---|---|
| 节点数 > 3,000 | 1,250 | 不需要 |
| Pod 数 > 100k | 峰值 60k（实际上限），稳态 10k | 不需要 |
| 跨地域/跨可用区容灾 | 单机房（假设） | 不需要 |
| 强隔离合规（不同业务不同集群） | 单租户（公司内部） | 不需要 |
| 升级窗口不能停机 | 需要 | **可能需要** |

最后一条是真实需求：K8s 大版本升级（如 1.34 → 1.37）需要 drain 全部节点，1250 节点的滚动升级窗口是小时级。如果推理不能停，就需要"蓝绿集群"——这可以用 **Cluster API** 管理集群生命周期 + **Karmada**（2026-09 已 CNCF 毕业）做工作负载分发。

但要注意二者的分工：**Cluster API 管"造集群"，Karmada 管"发工作负载"**，它们不是竞品。Karmada 的 `PropagationPolicy` 可以把一个 Deployment 的副本分散到多个集群，但对**有状态推理**（模型权重固定在某个集群的 GPU 上）意义有限。

**结论：P0/P1 单集群，P2 再评估蓝绿集群。** 现在就把 `tidal-runner` 的 K8s 客户端抽象成"可指向多个集群"的接口即可，不需要真的部署多集群。

### 2.5.9 对 TidalAgent 的启示

1. **优化的优先级是：apiserver 写 QPS > Job 控制器并发 > etcd fsync > 对象数量**。很多人一上来就调 etcd，其实瓶颈常在 `--concurrent-job-syncs=5` 这种默认值上。
2. **APF 是必选项，不是可选项**。没有 APF，一次 Agent 洪峰就能让运维失去对集群的控制权。
3. **`ttlSecondsAfterFinished` 必须设**，且要小于潮汐窗口。否则第二天早上 etcd 里躺着 10,000 个已完成的 Job。
4. **`podFailurePolicy` 处理 `DisruptionTarget`**（已在 §2.4.6 强调），这是抢占场景的必配。
5. **namespace 策略要重新评估**。员工级 10k namespace 的开销主要在 ResourceQuota 控制器，建议提 D-006 改为团队级。
6. **`--concurrent-job-syncs=50` 与 `--max-mutating-requests-inflight=1000` 是第一批要调的两个参数**，压测时先动这两个。
7. **不要 watch 全量 Pod**。`tidal-runner` 只 watch 自己的 Job，用 label selector 收敛。

---

## 2.6 GPU 共享技术（备选路线）

brief D-003 已明确 Agent 默认不申请 GPU。本节覆盖"若用户本意是共享 GPU 算力"（Q-003）的备选路线，作为 P2 能力储备。

### 2.6.1 MIG（Multi-Instance GPU）

MIG 是**硬件级分区**：把一张 GPU 切成最多 7 个独立实例，每个实例有独立的 SM、L2 cache、显存控制器、DRAM 带宽。隔离性最好（一个实例 OOM 不影响另一个），但灵活性最差（切分方案是静态的，改配置要重建）。

H800 基于 GH100 die，与 H100 同源，支持 MIG。80GB 版本的标准 profile 包括：

| Profile | 显存 | SM 占比 | 典型用途 |
|---|---|---|---|
| `1g.10gb` | 10 GB | 1/7 | 小模型推理、嵌入服务 |
| `2g.20gb` | 20 GB | 2/7 | 7B 模型推理 |
| `3g.40gb` | 40 GB | 3/7 | 13B-30B 模型 |
| `7g.80gb` | 80 GB | 7/7 | 独占整卡 |

**关键约束（必须写进决策记录）**：**启用 MIG 后，NVLink P2P 不可用**。MIG 实例被视为独立的 GPU，实例之间不能通过 NVLink 通信。这对 TidalAgent 的直接影响是：**不能在全集群无差别开启 MIG**，否则所有依赖 TP=8 的推理服务会瞬间失去 NVLink，性能断崖式下跌。

正确做法是**划分专用 MIG 节点池**：从 1250 节点中划出 10-20 台，开启 MIG，只跑 Agent 的小模型/嵌入任务，与主推理池物理隔离。这 10-20 台节点的 NVLink 损失可以接受（它们本来就不跑大模型）。

另一个约束：MIG 实例的显存是**硬切分**的，`1g.10gb` 就是 10GB，不能弹性伸缩。Agent 任务如果显存需求波动大（有时 2GB 有时 12GB），MIG 会造成严重浪费。

### 2.6.2 时间切片（Time-Slicing）

NVIDIA device plugin 支持 `time-slicing` 配置：多个 Pod 共享同一张 GPU，通过时间片轮转。配置方式：

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: time-slicing-config
  namespace: nvidia-device-plugin
data:
  any: |-
    version: v1
    flags:
      migStrategy: none
    sharing:
      timeSlicing:
        resources:
        - name: nvidia.com/gpu
          replicas: 4
```

优点：零成本、任意比例、不改硬件。缺点：**没有显存隔离**——4 个 Pod 各以为自己有 80GB，实际任何一个 OOM 都会拖垮整卡；**没有故障隔离**——一个 Pod 的 CUDA 错误会让整卡进入不可用状态；**没有性能隔离**——一个 Pod 打满 SM，其他 Pod 全部饿死。

**结论：时间切片只适合"开发调试/低优先级批处理"，不适合生产多租户。** 对 TidalAgent 而言，它可以用在"Agent 需要临时跑一次本地小模型"的场景，但必须配合"失败即重试"的容错。

### 2.6.3 HAMi

HAMi（CNCF Sandbox，前身 k8s-vGPU-scheduler）是**软件级 GPU 虚拟化**：通过拦截 CUDA API（HAMi-core）实现显存与算力的软隔离。

- 显存：Pod 申请 `nvidia.com/gpumem: 4096`（MB），HAMi 在 CUDA 层拦截 `cudaMalloc`，超过配额直接返回 OOM；
- 算力：`nvidia.com/gpucores: 30` 表示占 30% 的 SM 时间；
- 兼容性：不挑显卡、不挑调度器，可与 Kueue/Volcano/KAI 共存。

2026 年的两个重要进展：HAMi-core 被 NVIDIA KAI Scheduler 采纳（2026-06），以及 CUDA 13.4 的 GPU-fractioning 与 KAI v0.18 集成（2026-10）。这说明"软件级显存隔离"正在从"社区方案"变成"厂商认可的标准能力"。

HAMi 的局限：软隔离不是硬隔离，恶意代码可以绕过（比如直接用 `cuMemAlloc` 的底层接口）；对 MIG 场景无意义（MIG 已经是硬隔离）；大规模下 HAMi 的 scheduler extender 会成为调度延迟的瓶颈。

### 2.6.4 DRA（Dynamic Resource Allocation）

**DRA 在 K8s 1.34（2025-09）GA**，是 device plugin 的继任者。它把"设备"从"整数计数"变成"结构化对象"：

```yaml
apiVersion: resource.k8s.io/v1
kind: ResourceClaim
metadata:
  name: agent-gpu
spec:
  devices:
    requests:
    - name: gpu
      exactly:
        deviceClassName: nvidia-h800-mig
        count: 1
        selectors:
        - cel:
            expression: device.attributes["nvidia.com"].profile == "1g.10gb"
```

DRA 的价值在于**表达力**：可以按"显存 ≥ 10GB 且 在同一 NVLink 域"筛选设备，而 device plugin 只能按"卡数"计数。1.34 还引入了 **Consumable Capacity**，允许把一张 GPU 的容量切成多份共享（类似 CPU 的 millicore）。

对 TidalAgent 的意义：如果 P2 要做"MIG 切片按需申请"，DRA 是唯一优雅的表达方式。Kueue 已集成 DRA 配额记账（v0.15+），二者可以无缝配合。但 DRA 需要设备驱动支持（NVIDIA GPU Operator 从 2025 年起提供 DRA driver），且生态仍在早期，**建议 P2 评估，P0 不用**。

### 2.6.5 vGPU

NVIDIA vGPU 是**虚拟化层**方案（需要在 hypervisor 上跑，把 GPU 切给虚拟机），不是容器方案。它的目标场景是 VDI/云桌面，不是 K8s 裸金属。H800 不在 vGPU 的官方支持列表里（vGPU 主要支持 A40/L40/RTX 系列）。**结论：不适用，不评估。**

### 2.6.6 对比与启示

| 方案 | 隔离级别 | 显存隔离 | 灵活性 | 对 NVLink 影响 | 适用场景 |
|---|---|---|---|---|---|
| MIG | 硬件 | 硬 | 低（静态切分） | **禁用 P2P** | 专用小模型池 |
| 时间切片 | 无 | 无 | 高 | 无 | 开发调试 |
| HAMi | 软件 | 软（可绕过） | 高 | 无 | 多租户共享 |
| KAI + CUDA 13.4 | 软件+驱动 | 硬（驱动强制） | 高 | 无 | 生产共享 |
| DRA | 取决于驱动 | 取决于驱动 | 高 | 无 | 标准化方向 |
| vGPU | 硬件虚拟化 | 硬 | 中 | 不适用 | 不适用 |

**对 TidalAgent 的启示**：

1. **P0 不做 GPU 共享**。Agent 主链路是"远程调模型网关"，本地 GPU 是伪需求。把工程资源投入到 §2.3 的 CPU 混部，收益高一个数量级。
2. **P2 若要做，选 MIG + 专用节点池**，不要在全集群开 MIG。10-20 台专用节点足够支撑"需要本地小模型"的少数场景。
3. **MIG 与 NVLink 互斥是硬约束**，必须写进架构决策。任何"全集群开 MIG 提升利用率"的方案都是错的。
4. **DRA 是未来，但现在不是**。等到 2027 年 GPU Operator 的 DRA driver 成熟、Kueue 的 DRA 配额稳定后再切换。
5. **HAMi 可以作为过渡**：如果 P2 需要"多租户共享少量 GPU"且不想改硬件，HAMi 的软隔离 + Kueue 配额是成本最低的方案。

---

## 2.7 H800 特性及其影响

### 2.7.1 规格与"阉割"的实质

H800 是 H100 的中国特供版，二者的差异**不在算力，在互联**：

| 指标 | H100 SXM | H800 SXM | 差异 |
|---|---|---|---|
| FP16/BF16 稠密算力 | ~990 TFLOPS | ~990 TFLOPS | 相同 |
| FP8 算力 | ~1,979 TFLOPS | ~1,979 TFLOPS | 相同 |
| 显存 | 80 GB HBM3 | 80 GB HBM3 | 相同 |
| 显存带宽 | 3.35 TB/s | 3.35 TB/s | 相同 |
| **NVLink 带宽** | **900 GB/s** | **400 GB/s** | **-56%** |
| FP64 | 34 TFLOPS | ~1 TFLOPS | -97% |
| 跨节点 IB | 400 Gb/s | 400 Gb/s | 相同 |

**关键认知：H800 不是"算力阉割卡"，是"互联阉割卡"。** 单卡算力、显存、带宽与 H100 完全一致，被砍的是 GPU 之间的通信。这个区分极其重要，因为它决定了"什么负载受影响、什么不受"。

需要说明一个实测差异：DeepSeek-V3 的工程记录中提到 H800 的实际 NVLink 有效带宽约 160 GB/s（单向、每链路），远低于 400 GB/s 的标称聚合值。标称值是**双向聚合**，实际可用带宽受协议开销、拓扑、消息大小影响。做容量规划时应按 **200 GB/s 单向**估算，而不是 400。

### 2.7.2 对训练布局的影响

- **张量并行（TP）受重创**。TP 的 all-reduce 在每层都要做，通信量与层数成正比。TP=8 时，H800 的 all-reduce 时间约是 H100 的 2.25 倍。对于中小模型（7B-13B）的 TP=8 训练，H800 的 MFU 会明显低于 H100。
- **流水并行（PP）/ ZeRO-3 影响小**。这两者的通信是跨节点的 IB（400 Gb/s = 50 GB/s），与 NVLink 无关。H800 的 IB 没有被砍，所以"跨节点扩展"的性价比反而更高。
- **专家并行（EP，MoE）影响中等**。EP 的 all-to-all 主要走 IB，但节点内也需要 NVLink 做局部交换。
- **结论**：H800 集群适合"**少 TP、多 PP/EP、大集群**"的训练布局。这也解释了为什么国内的大模型训练普遍采用"PP + EP + ZeRO"而非"纯 TP"。

### 2.7.3 对推理布局的影响（对 TidalAgent 最关键）

推理的通信模式与训练不同：

- **Prefill 阶段**：计算密集，TP 的 all-reduce 占比低，受 NVLink 影响小；
- **Decode 阶段**：访存密集，每生成一个 token 都要做一次 TP all-reduce，**对 NVLink 延迟极其敏感**。

对于 H800：
- **TP=8 的大模型推理（如 70B）**：decode 的每 token 通信开销显著，TPOT 会比 H100 高 30-50%。缓解手段是**增大 batch**（用吞吐换延迟），或改用 **TP=4 + 2 副本**（牺牲单卡效率换通信域减半）。
- **TP=2/4 的中小模型**：影响可接受，因为通信域小、all-reduce 的数据量小。
- **MoE 模型（如 DeepSeek 系列）**：EP 走 IB，节点内 NVLink 只做局部交换，H800 的劣势被稀释。这是 H800 集群跑 MoE 推理反而"性价比高"的原因。

**对 TidalAgent 的直接影响**：推理服务的 TP 布局决定了它的 **CPU 占用形态**。TP=8 的服务，每个 GPU 对应一个进程，CPU 主要用于 tokenizer 与调度，占用低但**延迟敏感**；TP=4 + 多副本的服务，CPU 占用高（更多 tokenizer 实例）但**单点敏感度低**。这直接影响 `headroom` 的计算：前者需要更保守的 CPU 阈值，后者可以更激进。

### 2.7.4 CPU/内存配比

H800 节点的典型配置（内部经验 + 公开资料）：

| 组件 | 配置 | 说明 |
|---|---|---|
| CPU | 2 × Intel Xeon Platinum 8480+（56C/112T，共 112C/224T） | 或 8558（48C） |
| 内存 | 2 TiB DDR5-4800 | 16 × 128GB |
| GPU | 8 × H800 80GB | 4 卡 / NUMA node |
| 本地盘 | 2 × 1.92TB NVMe（RAID1）+ 4 × 3.84TB NVMe（数据） | 镜像缓存 + 临时数据 |
| 网络 | 8 × 400G IB（GPU 直连）+ 2 × 25G 以太（管理） | |

**配比经验值**：

| 场景 | vCPU : GPU | 内存 : GPU | 说明 |
|---|---|---|---|
| 训练 | 14-28 : 1 | 128-256 GB : 1 | dataloader 需要大量 CPU |
| 推理（TP=8） | 8-14 : 1 | 64-128 GB : 1 | tokenizer + 调度 |
| 推理（TP=4 多副本） | 14-20 : 1 | 96-160 GB : 1 | 更多 tokenizer 实例 |
| **Agent 混部** | **按剩余量** | **按剩余量** | 不预留，用 BE QoS 抢 |

本项目 112C/224T + 2TiB 的配置，单节点在推理稳态下的 CPU 占用约 20-30%（约 25-35 vCPU），**夜间可释放约 80-100 vCPU**，与 brief §7 的"~100 vCPU/节点"假设吻合。

一个必须注意的细节：**224 个逻辑核里，有 8-16 个核被 GPU 直连的 IB 中断、NVMe 中断、内核线程占用**。这些核不能被 Agent 使用，否则会与 GPU 通信争抢。建议用 `--system-reserved` + `isolcpus` 把这部分核隔离出来，剩余约 190-200 核可用于调度。

### 2.7.5 对 TidalAgent 的启示

1. **H800 的阉割不影响 Agent 主链路**。Agent 不跑集合通信，NVLink 是 400 还是 900 与它无关。这再次印证了 D-003 的决策是正确的。
2. **但它影响"让路"的粒度**。TP=8 的推理服务对 CPU 干扰更敏感（因为 decode 的每个 token 都在等 all-reduce，任何 CPU 抖动都会放大），所以对这类服务所在的节点，`headroom` 阈值要更保守（θ_start 更高）。
3. **按服务类型分层设置 headroom**。建议在 watchdog 里维护"节点 → 推理服务 → TP 布局"的映射，对 TP=8 节点用 θ_start=0.45，对 TP≤4 节点用 0.35。这是一条 brief 里没有的细化。
4. **容量规划按 200 GB/s 单向估算 NVLink**，不要用 400 GB/s 的标称值。这个差异在规划大规模 TP 时会差出一倍。
5. **CPU 配比按 112C/224T 计算，但要扣掉 16-24 核的系统预留**，实际可调度约 190-200 核。brief 的"100 vCPU 闲置"是保守估计，实际闲置可能更多（120-140），这意味着 Agent 的密度上限可以更激进。

---

## 2.8 落地蓝图：TidalAgent 的调度参数清单

把前七节的结论收敛成一份可直接实现的配置清单。

### 2.8.1 组件与职责边界

| 组件 | 职责 | 不做什么 |
|---|---|---|
| `tidal-scheduler`（Python） | 窗口判断、DRF 公平、headroom 计算、决定"进哪个 LQ" | 不做配额记账、不做 Pod 放置 |
| Kueue | 配额记账、原子准入、Cohort 借调、`stopPolicy` 潮汐开关 | 不做 Pod 放置、不做 gang |
| kube-scheduler | Pod → Node 放置、拓扑打散 | 不做配额 |
| Koordinator | BE QoS、CPU Suppress、cpuset 隔离、干扰检测 | 不做准入 |
| `tidal-runner` | Job 渲染、状态回写、重试、检查点 | 不 watch 全量 Pod |
| `tidal-watchdog` | SLO 采集、headroom 信号、patch ClusterQueue | 不直接删 Pod（除紧急抢占） |

### 2.8.2 关键参数速查

| 参数 | 建议值 | 依据 |
|---|---|---|
| `ClusterQueue.nominalQuota`（Agent，夜间） | 20,000 vCPU / 40 TiB / 12,000 pods | §2.5.1 |
| `ClusterQueue.borrowingLimit` | 60,000 vCPU | §2.2.2 |
| `ClusterQueue.stopPolicy` | 窗口内 `None`，窗口外 `HoldAndDrain` | §2.4.2 |
| Agent `PriorityClass` | 1000，`preemptionPolicy: Never` | §2.4.3 |
| `terminationGracePeriodSeconds` | 120 | §2.4.4 |
| `ttlSecondsAfterFinished` | 3600 | §2.5.6 |
| `activeDeadlineSeconds` | 21600 | §2.5.6 |
| `backoffLimit` | 3 | §2.5.6 |
| `podFailurePolicy` | `DisruptionTarget` → Ignore | §2.4.6 |
| Pod 密度上限 | 48（kubelet `--max-pods=64`） | §2.5.4 |
| `cpuSuppressThresholdPercent` | 75-80（实测标定） | §2.3.6 |
| `--concurrent-job-syncs` | 50 | §2.5.4 |
| `--max-mutating-requests-inflight` | 1000 | §2.5.3 |
| `--max-requests-inflight` | 3000 | §2.5.3 |
| etcd `--quota-backend-bytes` | 8 GiB | §2.5.2 |
| etcd `--auto-compaction-retention` | 1h | §2.5.2 |
| `headroom` θ_start / θ_stop | 0.35 / 0.20（TP=8 节点 0.45/0.25） | §2.7.5 |
| 准入批量 | 500 / 5s（可降到 300/3s） | §2.5.1 |
| namespace 粒度 | 团队级（200-500），非员工级 | §2.5.7 |

### 2.8.3 P0 压测必须回答的五个问题

1. **apiserver 在 100 Pod/s 创建速率下的 p99 延迟是多少？** 若 > 1s，降低准入批量。
2. **`--concurrent-job-syncs=50` 时，10,000 个 Job 的状态回写延迟 p95 是多少？** 若 > 30s，继续提高。
3. **开启 Koordinator BE 压制后，推理 TPOT p99 的劣化是多少？** 若 > 10%，降低 `cpuSuppressThresholdPercent` 或减少密度。
4. **etcd 在潮汐窗口的 fsync p99 是否 < 10ms？** 若超标，换本地 NVMe 或降低写入速率。
5. **Kueue 在 500 workload/s 准入下的延迟 p99 是否 < 5s？** 若超标，触发 Volcano 评估条件 T-4。

---

## 2.9 风险与未决问题

| ID | 风险 | 影响 | 缓解 | 建议决策 |
|---|---|---|---|---|
| R-01 | Koordinator 被标为"MVP 可选" | 推理 SLO 必然击穿 | 提升为 P0 必选 | 提 D-006 |
| R-02 | 员工级 namespace（10k 个） | ResourceQuota 控制器开销大 | 改团队级 | 提 D-006 |
| R-03 | Kueue TAS 在 60k Pod 下的内存/延迟未验证 | 控制面不稳定 | 压测；必要时关闭 TAS | P0 验证 |
| R-04 | H800 实际 NVLink 带宽（~160 GB/s）低于标称 | 训练/推理容量规划偏差 | 按 200 GB/s 单向估算 | 已纳入 §2.7 |
| R-05 | Volcano gang 卡死（issue #5805） | 若切换 Volcano 会踩坑 | 暂不切换；切换前评估 | 观察 |
| R-06 | 原生 gang scheduling（1.37 beta）尚不稳定 | 未来 gang 需求无解 | 跟踪社区；备选 Volcano | P1 评估 |
| R-07 | 抢占与 Kueue 驱逐叠加 | 双重终止、任务丢失检查点 | Agent 全部 `preemptionPolicy: Never` | 已纳入 §2.4.3 |
| R-08 | MIG 与 NVLink 互斥 | 全集群开 MIG 会毁掉 TP 推理 | 仅专用节点池开 MIG | 已纳入 §2.6.1 |

**未决问题**：

- Q-A：`headroom` 函数的具体形式（线性？分段？）需要实测数据标定，brief §5.2 只给了阈值。
- Q-B：是否需要在 P0 就支持"Agent 任务的多 Pod 并行"（如并行代码评测）？若需要，gang 需求提前。
- Q-C：潮汐窗口的"节假日表"由谁维护？平台侧硬编码还是对接企业日历系统？
- Q-D：是否允许用户指定"只跑在特定节点池"（如 MIG 节点）？这会影响 ResourceFlavor 的设计。

---

## 2.10 参考来源

### 2.10.1 批量调度器

1. Kueue 概念总览 — https://kueue.sigs.k8s.io/docs/concepts/
2. Kueue ClusterQueue — https://kueue.sigs.k8s.io/docs/concepts/cluster_queue/
3. Kueue Cohort — https://kueue.sigs.k8s.io/docs/concepts/cohort/
4. Kueue 抢占 — https://kueue.sigs.k8s.io/docs/concepts/preemption/
5. Kueue 可配置抢占（alpha） — https://kueue.sigs.k8s.io/docs/concepts/preemption/configurable_preemption/
6. Kueue 拓扑感知调度 — https://kueue.sigs.k8s.io/docs/concepts/topology_aware_scheduling/
7. Kueue DRA 集成 — https://kueue.sigs.k8s.io/docs/concepts/dynamic_resource_allocation/
8. Kueue 层级 Cohort + 公平分享 issue — https://github.com/kubernetes-sigs/kueue/issues/3759
9. Kueue 安装与版本（v0.19 文档） — https://kueue.sigs.k8s.io/v0.19/docs/getting-started/installation/
10. Kueue vs Volcano 实验对比 — https://aik8s.run/en/ai-k8s/practices/kueue-vs-volcano/
11. Kueue / Volcano / Slinky 基准测试 — https://radiant.co/blog/benchmarking-kueue-volcano-and-slinky-on-radiant
12. Kueue vs Volcano 评分对比 — https://faun.dev/toolbox/kueue-vs-volcano/
13. Volcano v1.13 发布 — https://volcano.sh/blog/volcano-1.13.0-release/
14. Volcano gang 卡死 issue #5805 — https://github.com/volcano-sh/volcano/issues/5805
15. Volcano 负载感知驱逐 — https://volcano.sh/docs/keyfeatures/loadawaredescheduling/
16. Volcano Job minAvailable 示例 — https://kubernetes.recipes/recipes/ai/ai-batch-processing-volcano/
17. Apache YuniKorn gang scheduling — https://yunikorn.apache.org/docs/1.0.0/user_guide/gang_scheduling/
18. YuniKorn 发布页 — https://apache.github.io/yunikorn-release/
19. KAI Scheduler GitHub — https://github.com/kai-scheduler/KAI-scheduler
20. NVIDIA 开源 Run:ai 调度器 — https://developer.nvidia.com/blog/nvidia-open-sources-runai-scheduler-to-foster-community-collaboration/
21. KAI Scheduler 官方站 — https://kai-scheduler.dev/
22. Kubernetes v1.37 CHANGELOG（含 Workload/gang beta） — https://github.com/kubernetes/kubernetes/blob/master/CHANGELOG/CHANGELOG-1.37.md

### 2.10.2 在离线混部

23. Koordinator CPU Suppress — https://koordinator.sh/docs/user-manuals/cpu-suppress
24. Koordinator CPU QoS — https://koordinator.sh/docs/user-manuals/cpu-qos
25. Koordinator Performance Collector — https://koordinator.sh/docs/user-manuals/performance-collector
26. Koordinator 批处理混部快速开始 — https://koordinator.sh/docs/best-practices/batch-colocation-quick-start
27. Koordinator 细粒度 CPU 编排 — https://koordinator.sh/docs/best-practices/fine-grained-cpu-orchestration
28. C-Koordinator：预测式 CPI 干扰检测（arXiv 2507.18005, 2025-07） — https://arxiv.org/html/2507.18005v1
29. Koordinator v1.1 负载感知调度与干扰检测 — https://www.alibabacloud.com/blog/599837
30. Katalyst 混部快速开始 — https://gokatalyst.io/docs/getting-started/colocation-quick-start/
31. Katalyst 混部教程（GitHub） — https://github.com/kubewharf/katalyst-core/blob/main/docs/tutorial/colocation.md
32. Katalyst v0.4.0：潮汐混部与资源超分 — https://developer.volcengine.com/articles/7326866259076153371
33. Katalyst 内存 QoS（CNCF Blog） — https://www.cncf.io/blog/2024/04/25/how-katalyst-guarantees-memory-qos-for-colocated-applications/
34. Katalyst 架构博客 — https://kubewharf.io/blog/2023/12/06/katalyst-a-qos-based-resource-management-system-for-workload-colocation-on-kubernetes/
35. Crane GitHub — https://github.com/gocrane/crane

### 2.10.3 潮汐调度与规模

36. Kubernetes 大规模集群注意事项（v1.37） — https://kubernetes.io/docs/setup/best-practices/cluster-large/
37. 安全 drain 节点 — https://kubernetes.io/docs/tasks/administer-cluster/safely-drain-node/
38. PodDisruptionBudget 配置 — https://kubernetes.io/docs/tasks/run-application/configure-pdb/
39. descheduler 项目 — https://github.com/kubernetes-sigs/descheduler
40. EKS 上用 descheduler 修复分布漂移 — https://aws.amazon.com/blogs/containers/fix-pod-distribution-drift-in-amazon-eks-with-the-kubernetes-descheduler/
41. etcd 分片 vs 虚拟集群 — https://www.vcluster.com/blog/kubernetes-etcd-sharding-vs-virtual-clusters
42. etcd 为何在规模下崩溃 — https://learnkube.com/etcd-breaks-at-scale
43. OKD etcd 性能与可靠性 — https://docs.okd.io/4.21/etcd/etcd-performance.html
44. Kubernetes Job 概念（IndexedJob / podFailurePolicy） — https://kubernetes.io/docs/concepts/workloads/controllers/job/
45. TTL-after-finished 控制器 — https://kubernetes.io/docs/concepts/workloads/controllers/ttlafterfinished/
46. IndexedJob 高完成数拖垮 kubelet（issue #116159） — https://github.com/kubernetes/kubernetes/issues/116159
47. Karmada CNCF 毕业（InfoQ, 2026-09） — https://www.infoq.com/news/2026/09/karmada-kubernetes-cncf/
48. Karmada 官网 — https://karmada.io/
49. 多集群 Kubernetes 2026 概览 — https://www.peterindia.net/MultiClusterKubernetes.html

### 2.10.4 GPU 共享与硬件

50. Kubernetes v1.34：DRA GA — https://kubernetes.io/blog/2025/09/01/kubernetes-v1-34-dra-updates/
51. Kubernetes v1.34：DRA Consumable Capacity — https://kubernetes.io/blog/2025/09/18/kubernetes-v1-34-dra-consumable-capacity/
52. DRA 官方文档 — https://kubernetes.io/docs/concepts/resource-management/dynamic-resource-allocation/
53. NVIDIA 支持的 MIG Profile — https://docs.nvidia.com/datacenter/tesla/mig-user-guide/latest/supported-mig-profiles.html
54. HAMi GitHub — https://github.com/project-hami/hami
55. HAMi GPU 虚拟化原理 — https://project-hami.io/docs/v2.8.0/core-concepts/gpu-virtualization
56. HAMi-core 被 KAI Scheduler 采纳（2026-06） — https://project-hami.io/blog/hami-core-adopted-by-nvidia-kai-scheduler
57. CUDA 13.4 显存强制隔离（NVIDIA, 2026-10） — https://developer.nvidia.com/blog/memory-enforced-gpu-sharing-in-kubernetes-with-nvidia-cuda-13-4/
58. HAMi 案例研究 — https://project-hami.io/case-studies
59. NVIDIA H100 数据手册 — https://images.nvidia.cn/aem-dam/en-zz/Solutions/data-center/h100/nvidia-h100-datasheet-nvidia-a4-2287922-r7-zhCN.pdf
60. H800 NVLink 带宽讨论（DeepSeek-V3 issue #28） — https://github.com/deepseek-ai/DeepSeek-V3/issues/28
61. GPU 服务器硬件拓扑与集群组网 — https://arthurchiao.art/blog/gpu-advanced-notes-1-zh/
62. A100/A800/H100/H800 版本差异 — https://zhuanlan.zhihu.com/p/650583966

### 2.10.5 沙箱与运行时

63. gVisor 性能指南 — https://gvisor.dev/docs/architecture_guide/performance/
64. Kubernetes Agent Sandbox：gVisor 隔离 — https://agent-sandbox.sigs.k8s.io/docs/use-cases/gvisor-isolation/
65. AI Agent 沙箱隔离对比（2026-04） — https://zylos.ai/research/2026-04-04-ai-agent-sandboxing-security-isolation/
66. AI 代码沙箱安全对比研究（arXiv 2606.08433, 2026-06） — https://arxiv.org/html/2606.08433v1

---

## 附录 A：本章与 brief 的差异清单

以下差异需要在 `plans/QUESTIONS.md` 中记录决策：

| 编号 | brief 原文 | 本章建议 | 理由 |
|---|---|---|---|
| D-A | Koordinator "MVP 可选" | 提升为 P0 必选 | 无内核 QoS 则推理 SLO 必破（§2.3.6） |
| D-B | Namespace per tenant（员工级） | 改为团队级（200-500） | 10k namespace 的 ResourceQuota 控制器开销（§2.5.7） |
| D-C | 「Volcano 作为 gang 备选」 | 明确切换条件 T-1..T-5 | 避免"随时可切"导致的技术债（§2.2.8） |
| D-D | headroom 单一阈值 0.35/0.20 | 按 TP 布局分层（TP=8 用 0.45/0.25） | H800 NVLink 阉割放大 CPU 干扰（§2.7.5） |

---

*本章完。下一章建议：Agent 运行时与沙箱隔离（gVisor/Kata 的性能-安全权衡、检查点协议、产物回收）。*