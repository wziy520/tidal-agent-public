# 第三章 机器学习平台架构与万卡推理监控体系

> 本章服务于一个具体目标：让 TidalAgent 的 `tidal-watchdog` 能够在一个**已经存在**的机器学习平台之上，用可解释、可复现的信号判断"现在还能不能再塞 Agent"，并让这个判断与推理 SLO 形成闭环。
>
> 全章围绕三个问题展开：
> 1. 现有万卡集群大概率跑着某一类 ML 平台，TidalAgent 应插在哪一层、以什么方式插，才能既不侵入又拿得到控制权？
> 2. 推理服务栈（vLLM / SGLang / TensorRT-LLM）的调度行为，决定了哪些指标**真正**反映剩余容量？
> 3. 如何把 DCGM 的硬件信号、vLLM 的业务信号、Kubernetes 的资源信号合成为一个可执行的 `headroom ∈ [0,1]` 标量？
>
> 文中所有外部事实标注了来源；标注"（内部知识）"的条目为工程经验推断，需在真实集群上复核。

---

## 3.0 结论先行

在展开论证之前，先给出本章的六条结论，后续小节逐条支撑：

1. **TidalAgent 不是 ML 平台的替代品，而是"时间维度的调度器"。** ML 平台解决的是"放到哪台机器、用几张卡"（空间调度），TidalAgent 解决的是"什么时候放、放多少"（时间调度）。两者正交，因此集成方式应当是**旁路**而非**替换**。

2. **推理 SLO 的第一主导变量不是 GPU 利用率，而是排队时间。** 连续批处理（continuous batching）把 GPU 利用率长期钉在 90% 以上，利用率对负载几乎不敏感；而等待队列长度在越过拐点后会让 TTFT 近似线性恶化。容量信号必须来自队列与延迟，不能来自利用率。

3. **`DCGM_FI_DEV_GPU_UTIL` 是一个"有没有 kernel 在跑"的布尔量，不是"算力用了多少"。** 解码阶段的访存密集型 kernel 可以让该指标长期显示 100%，而 Tensor Core 实际上大半空闲。必须改用 `DCGM_FI_PROF_*` 系列并配合功耗交叉验证。

4. **万卡监控必须分层：node-agent → 分区 Prometheus → 全局查询层。** 10,000 张 GPU 的 DCGM 指标在默认采集集下约产生 150 万条活跃序列，加上 node_exporter 与 kube-state-metrics 后总量在 400–500 万条量级，单实例 Prometheus 无法从容承载。

5. **`headroom` 必须是多资源取最小值 + 滞回，而不是加权平均。** 加权平均会让"CPU 很空但 TTFT 已经贴线"的节点被误判为可准入；取最小值虽然保守，但正确。默认 `θ_start=0.35 / θ_stop=0.20` 的滞回带是合理的工程起点。

6. **推理侧的弹性伸缩救不了潮汐，需求侧弹性才能。** 671B 级 MoE 模型冷启动需要数分钟到十几分钟（权重加载 + CUDA Graph 捕获 + KV 缓存预热），远慢于潮汐窗口的小时级变化。因此 TidalAgent 的价值不在于"帮推理扩容"，而在于"帮推理**减负**"——把可延迟的 Agent 负载整体移出高峰。

---

## 3.1 机器学习平台形态：谱系、边界与集成位置

### 3.1.1 四条技术路线

截至 2025–2026 年，支撑万卡集群的软件栈大致收敛为四条路线。它们的差异不在"能不能跑分布式训练"，而在**作业抽象、队列语义、服务化能力、多租户治理**这四件事上的取舍。

**路线一：Kubeflow 生态（云原生模块化）。**
Kubeflow 官方定位是"Cloud Native AI platform"，其本质不是一个单体平台，而是一组可组合项目的集合：Trainer（训练作业抽象）、Katib（超参搜索与 NAS）、KServe（推理服务，已独立为 CNCF 项目）、Pipelines（DAG 编排，v2 后端为 Argo Workflows）、Notebooks。2025 年的关键变化是 **Trainer v2** 引入统一的 `TrainJob` API，把 PyTorchJob / TFJob / XGBoostJob 等多种 CRD 收敛为一个入口，并在路线图中明确把 **Kueue 集成、拓扑感知调度、多集群分发**作为一等公民（Kubeflow 1.11 随附 Trainer v2.1）。Katib 继续承担超参调优与早停。

Kubeflow 的优势是"每一块都能换"；劣势同样来自此——它把**集成责任推给了使用方**。一个真实的万卡集群若采用 Kubeflow，往往还要自建：配额与计费、租户隔离、镜像治理、故障自愈、监控大盘。这些恰好是 TidalAgent 要补的那一层，因此二者天然互补而非竞争。

**路线二：Ray / KubeRay（Python 原生分布式）。**
Ray 的核心抽象是 task / actor / placement group，KubeRay 把它落到 Kubernetes 上，提供 `RayCluster`、`RayJob`、`RayService` 三个 CRD。2025 年 Ray 在推理侧的最大进展是 **Ray Serve LLM**：把 vLLM 引擎封装为 Serve deployment，由 Serve 负责副本编排、请求路由、per-deployment 自动扩缩（`target_ongoing_requests` 而非并发数），并支持跨节点的 pipeline parallelism 与前缀缓存亲和路由。

Ray 对 **Agent 负载**的适配度是所有方案里最高的：Agent 的每一步（规划、工具调用、代码执行、评审）天然是一个 Python 函数调用，actor 模型可以直接承载有状态会话；Ray Serve 允许把 LLM、tool、agent 三层各自独立扩缩——LLM 层按 GPU 扩，tool 层按 QPS 扩，agent 层按会话数扩。Anyscale 与 Apple 在 Ray Summit 2025 上都给出了这类单 Agent → 多 Agent 的演进路径。Google Cloud 则宣称 Ray Serve LLM 在 GKE 上取得 5 倍吞吐、8 倍延迟改善（厂商口径，需按自身模型复核）。

代价是：Ray 是一个**自带资源语义的第二调度器**。Ray 的 placement group 与 K8s 的 request/limit 是两套账本，混用容易出现"K8s 认为节点已满、Ray 认为还有余量"的认知分裂。这一点对 TidalAgent 尤其重要——如果集群里已有 KubeRay，TidalAgent 必须明确"只调度 K8s 层，不去动 Ray 的 placement group"。

**路线三：Slurm（HPC 血统）。**
Slurm 在万卡训练上的优势是结构性的：原生 gang 调度（all-or-nothing，不会出现半个作业占着卡等另一半）、拓扑感知的 block/ring 分配、`--switches` 约束交换机跳数、成熟的 fair-share 与 QOS 抢占。多份 2025–2026 年的对比文章给出的共识是：**大规模预训练仍以 Slurm 为默认选择**，有 benchmark 称其 GPU 中位利用率可达 97%（该数字来自特定工作负载，不宜泛化）。

Slurm 的短板在服务化：没有原生的副本编排、滚动发布、健康检查、服务发现。因此现实中大量集群采用**混合形态**：Slurm 管训练分区，Kubernetes 管推理与 MLOps，中间用一个 meta-scheduler 或统一提交入口做路由。ClearML 的 "Managing Across Schedulers" 就是这一模式的典型产品化表达。

**路线四：商业/自研一体化平台。**
Determined 以 master-agent 架构提供实验管理 + 分布式训练 + 超参搜索，体验紧凑但服务化能力弱，通常被当作"训练控制面"而非"集群操作系统"。ClearML 覆盖实验追踪、数据版本、流水线、模型注册，且明确支持 K8s 与 Slurm 双后端，是少数把"跨调度器"作为卖点的产品。

国内三家的形态更接近"云厂商级 AI 操作系统"：

| 平台 | 训练侧 | 推理侧 | 调度特征 | 备注 |
|---|---|---|---|---|
| 阿里云 PAI + 灵骏 | PAI-DLC、PAI-DSW、AIMaster | PAI-EAS（弹性推理服务） | 灵骏提供十万卡级集群与自研 ACCL 通信库、拓扑感知无拥塞网络；PAI 已支持原生 Ray 调度 | 官方称单任务可万卡扩展、分钟级故障自愈 |
| 字节 MLP / MegaScale | 自研训练框架 | 内部 Serving | 12,288 GPU 训练 175B 模型，MFU 55.2%；强调静默故障检测与快速自愈 | 公开论文是万卡工程最重要的参考之一 |
| 腾讯 TI-ONE（太极 Angel） | TI-ONE 训练作业 | TI-ONE 推理服务 | 底层可对接 CVM/CPM/黑石，提供队列与配额（内部知识，细节需核实） | 与腾讯云 TKE 有较深整合 |

这三家的共性值得单独提炼，因为它们代表了"真正跑过万卡"的工程共识：

1. **故障是常态，不是异常。** 平台的第一设计目标不是"不出错"，而是"出错后 1 分钟内恢复训练"。检查点、弹性训练、故障域隔离是必备件。
2. **网络是命门。** 自研通信库（ACCL）、拓扑感知调度、Rail-optimized 布线，其重要性不亚于 GPU 本身。
3. **可观测性内建。** 不是外挂 Prometheus 看板，而是把"作业健康度"作为平台一等指标，直接驱动自动重启与节点隔离。

### 3.1.2 平台能力对比

| 维度 | Kubeflow | Ray/KubeRay | Slurm | Determined/ClearML | 国内一体化平台 |
|---|---|---|---|---|---|
| 作业抽象 | TrainJob / Pipeline | task/actor/Serve | sbatch + GRES | Experiment | 作业 + 服务 |
| Gang 调度 | 需 Kueue/Volcano | 需 placement group | 原生 | 部分 | 原生 |
| 推理服务化 | KServe（独立） | Ray Serve（最强） | 无 | 弱 | 强（EAS/TI-ONE） |
| 多租户配额 | 需自建 | 弱 | 强（QOS/账户） | 中 | 强 |
| Agent 负载适配 | 弱 | 最强 | 无 | 弱 | 中 |
| 运维复杂度 | 高（拼装） | 中高 | 中 | 低 | 低（托管） |
| 可扩展/可替换 | 最强 | 强 | 弱 | 中 | 最弱（厂商锁定） |

### 3.1.3 Slurm 与 Kubernetes：不是二选一

社区在 2025 年已基本停止"谁取代谁"的争论，转向"如何共存"。一个务实的判断标准是**作业的生命周期形态**：

- 生命周期以"小时–天"计、需要 gang 分配、对拓扑敏感、失败后整体重启 → Slurm 或 K8s + Kueue/Volcano。
- 生命周期以"秒–小时"计、需要副本编排、滚动发布、按请求扩缩 → Kubernetes。
- 生命周期以"分钟–小时"计、突发、可中断、可检查点恢复 → **这正是 TidalAgent 的 Agent 任务**，Kubernetes Job + Kueue 是最合适的落点。

因此 TidalAgent 的技术选型（Kueue + kube-scheduler + Koordinator）与"集群里可能存在的 Slurm 训练分区"并不冲突——只要约定：**TidalAgent 永不着陆在 Slurm 管理的节点上**。这条边界应通过节点 taint/label 硬隔离，而不是靠调度器自觉。

### 3.1.4 TidalAgent 的集成位置：时间维度调度器

把调度问题拆成两个正交维度，TidalAgent 的定位就清楚了：

```
空间维度（放哪）：节点选择、GPU 拓扑、NUMA、机架亲和  → ML 平台 / K8s / Slurm
时间维度（何时放）：窗口、峰谷、SLO 门禁、抢占与恢复    → TidalAgent
配额维度（给谁放）：租户、队列、公平性、借用            → Kueue + TidalAgent DRF
```

这个拆分带来一个重要推论：**TidalAgent 不需要、也不应该知道模型是怎么部署的**。它只需要知道三件事——(a) 哪些节点属于"推理节点池"、(b) 这些节点当前的空闲 CPU/内存是多少、(c) 推理业务当前的 SLO 裕量是多少。其余全部交给下层。

### 3.1.5 三种集成模式与选型

| 模式 | 做法 | 侵入性 | 拿到的能力 | 适用阶段 |
|---|---|---|---|---|
| L1 只读观测 | 只读 Prometheus / K8s API / 平台 OpenAPI | 零 | 只能"让路"，不能"提交" | MVP 第一周即可落地 |
| L2 旁路准入 | 通过 Kueue Cohort 借用空闲配额；或调用平台 OpenAPI 提交 Job | 低 | 准入 + 抢占 + 计量 | **推荐主路径** |
| L3 原生 CRD | 定义 `TidalJob` CRD + controller，平台侧只给 RBAC | 中 | 全生命周期控制 | P1 演进 |

L2 的关键设计是 **Kueue 的 Cohort 借用**：把推理节点池的 CPU 配额划为一个 `ClusterQueue`（`nominalQuota` 设为"保证留给推理的 CPU"），TidalAgent 的队列作为同 Cohort 的另一个 `ClusterQueue`，通过 `borrowWithinCohort` 借用闲置部分，并配置 `preemption.reclaimWithinCohort` 使得推理侧一旦需要即可回收。这样"让路"不需要 TidalAgent 主动删除 Pod，而是由 Kueue 的配额语义自动完成——这是最优雅的不侵入方案。

需要提醒的是：Kueue 只管**准入**，不做 Pod 绑定；真正的节点选择仍由 kube-scheduler 完成。因此 `PriorityClass` 必须正确设置（Q-008 后为 `training > inference > tidal-agent`，D-013），否则 Kueue 放行了、kube-scheduler 却可能把 Agent Pod 塞到不该去的节点。

### 对 TidalAgent 的启示

1. **先做 L1，一周内可交付。** watchdog 只依赖 Prometheus 只读查询即可实现完整的 SLO 门禁与暂停/恢复，这是 US-006 与 US-015 的最小闭环，不应等待平台方配合。
2. **L2 是终态，但需要平台方让出 Cohort。** 在与平台团队对接时，谈判筹码不是"我要调度你的资源"，而是"我帮你把夜间闲置 CPU 变现，且随时可回收"。建议以 Kueue `ClusterQueue` 的 YAML 作为接口契约，而不是口头约定。
3. **绝不做 L3 的 `TidalJob` CRD 除非平台明确要求。** CRD 意味着 TidalAgent 要承担 controller 的可用性责任（leader election、informer 缓存、版本迁移），与"控制面轻量"的定位冲突。
4. **节点池必须硬隔离。** 用 label `tidal.example.com/pool=inference|training|mixed` + taint 标记，TidalAgent 的 Pod 模板只允许 `inference` 与 `mixed`，从根上避免污染训练。
5. **不要把 Ray 当作调度底座。** 若集群已有 KubeRay，把它视为"高优先级租户"，TidalAgent 只在 K8s 层操作；Agent 运行时内部可以用 Ray 做单任务内的并行，但不参与集群级调度。

---

## 3.2 推理服务栈：调度、批处理与弹性

### 3.2.1 三个引擎的定位差异

| 引擎 | 核心优势 | 主要约束 | 适合场景 |
|---|---|---|---|
| **vLLM** | 生态最广、迭代最快、OpenAI 兼容完善、PagedAttention 与自动前缀缓存成熟 | 极端吞吐略逊于专用引擎；V1 调度器仍在快速演进 | 通用在线服务、Agent 后端（首选） |
| **SGLang** | RadixAttention 前缀树缓存、结构化输出（xgrammar）性能强、PD 分离与大规模 EP 实践领先 | 生态与算子覆盖略窄于 vLLM | 高前缀复用（Agent/多轮）、DeepSeek 类 MoE |
| **TensorRT-LLM** | 极致单卡性能、in-flight batching、FP8/FP4 算子最优 | 编译期固化 engine，模型/形状变更需重建；版本与 CUDA 强耦合 | 模型稳定、流量可预测的核心服务 |

对 Agent 场景，**前缀缓存命中率**往往比峰值吞吐更值钱。原因很直接：同类 Agent 任务的 system prompt、工具 schema、仓库摘要高度重复，一个 8k token 的公共前缀若被缓存，TTFT 可下降一个数量级。SGLang 的 RadixAttention 与 vLLM 的 automatic prefix caching 都在做这件事，第三方 benchmark 显示重复前缀负载下 SGLang 约有 4% 以上优势（差异随负载而变，不宜当作定论）。TidalAgent 的 `model-gateway` 应当把"同一模板的任务路由到同一副本"作为一条显式策略——这是零成本的性能优化。

### 3.2.2 连续批处理与分页注意力

vLLM 的调度循环可以概括为"每一步都重新组批"：

- 异步引擎在**每个 step** 都尝试把等待队列中的新请求插入当前批次，而不是等整批结束；
- 所有序列被展平为一条拼接序列，用位置索引与 attention mask 隔离，因此不需要 right-padding；
- KV 缓存按 16 token 的 block 切分，由 free-block 池管理；显存不足时按优先级**抢占**（V1 采用 recompute 方式，丢弃 KV 后重算）；
- 调度器维护 `waiting` 与 `running` 两个队列，优先服务 decode（因为 decode 每步只产 1 token，延迟敏感），再用剩余 token 预算接纳 prefill；
- `chunked prefill` 限制单步接纳的 prefill token 数，避免一个超长 prompt 阻塞整个批次。

这套机制的直接后果是：**GPU 在稳态下几乎总是"忙"的**。批处理把空闲间隙填满了，所以 `GPU_UTIL=100%` 不携带任何"还有余量"的信息。真正携带信息的是：

- `waiting` 队列长度（有多少请求在等）；
- KV 缓存占用率（还能不能接纳新序列）；
- 抢占次数（显存已经紧张到要丢弃上下文了）；
- TTFT 的 p99 及其斜率。

一个可用的经验判据：当 `gpu_cache_usage_perc` 超过 0.9 且 `num_preemptions_total` 开始增长时，系统已进入"吞吐换延迟"区间，此时任何新增负载都会以非线性方式推高 TTFT。

### 3.2.3 PD 分离：把两种相反的负载拆开

Prefill 是**计算密集型**（大矩阵乘，打满 Tensor Core），Decode 是**访存密集型**（每 token 要把权重读一遍，受 HBM 带宽限制）。把两者放在同一张卡上，会产生两个问题：一是相互干扰导致尾延迟抖动；二是无法为两种阶段分别选择最优并行策略。

PD 分离（Disaggregated Prefill/Decode，源自 DistServe 一脉）把两个阶段放到不同的副本组，KV 缓存通过 NIXL / LMCache / Mooncake 等通道传输。收益是 TTFT 与 TPOT 可以独立调优，代价是多了一次 KV 传输与额外的显存占用。

对 MoE 模型，PD 分离还有一个不那么直观的好处：在 Wide-EP 部署下，一个 compute-heavy 的 prefill 会让整个 EP 组同步等待，未被路由到的 rank 空转；拆开之后，prefill 池与 decode 池可以各自固定使用适合自己负载的 DeepEP kernel 变体（吞吐型 vs 低延迟型）。

llm-d 已经把 `pd-disagg-vllm` / `pd-disagg-sglang` 做成了可复用的部署路径，vLLM 生产栈与 Ray Serve LLM 也都支持按阶段独立扩缩。这意味着"PD 分离"在 2026 年已从论文走向工程默认选项，不再是超大规模集群的专属。

### 3.2.4 DeepSeek 类 MoE 的部署特点

以 DeepSeek-R1/V3 为例：总参数 671B，每 token 仅激活约 37B（约 5.5%）。这个稀疏度决定了部署形态：

- **权重放不下单卡。** FP8 下 671GB 权重，80GB H800 至少需要 9 张卡仅用于存放，实际部署通常 16–32 卡一个副本。
- **MLA 压缩 KV 缓存。** Multi-head Latent Attention 用低秩投影把 KV 压到每 token 数十 KB 量级，使得长上下文的经济性显著优于 MHA 模型——这对 Agent 的长对话尤为重要。
- **Wide-EP 是当前最佳实践。** 专家并行（EP）把不同专家分散到不同 rank，配合 DP attention（每个 rank 各自持有 latent 投影）扩大有效批。vLLM 2025 年 12 月的实测在 H200 上达到 2.2k tokens/s/卡（较早版本约 1.5k），并明确 MoE 推理常是**通信 + KV 缓存双重受限**。
- **EPLB 是必需品而非优化项。** 专家路由天然倾斜，热专家所在 rank 会成为木桶短板。EPLB 通过滑动窗口统计每专家负载，周期性重算 logical→physical 映射并在线搬移权重，无需重启。
- **DBO（Dual-Batch Overlap）** 让两个 microbatch 的 all-to-all 相互掩盖：一个 worker 在等 GPU 时让出，另一个 worker 接着 dispatch。trace 显示不开 DBO 时 MoE Dispatch/Combine 区域会主导整步耗时。

这些细节对 TidalAgent 的意义是**间接但重要**的：MoE 推理对**网络**极度敏感。如果 Agent 的大规模产物上传、日志写入、镜像拉取挤占了同一张 IB 网卡或同一套存储后端，表现出的症状是"推理 TPOT 莫名抖动"，而 GPU 指标完全正常。因此网络与存储的 QoS 必须与 GPU 监控并列。

### 3.2.5 弹性伸缩：为什么"扩容"救不了潮汐

Kubernetes 上做推理扩缩有三条路：

1. **HPA on GPU util** —— 基本不可用。如 3.2.2 所述，util 在低负载时就已接近饱和，HPA 永远不会触发；即使触发，也只是在系统已经过载之后。
2. **HPA/KEDA on 队列深度** —— 当前主流。KEDA 的 Prometheus scaler 直接查询 `vllm:num_requests_waiting`，按"每副本可承受的排队数"折算副本数。vLLM 生产栈、AWS EKS、Red Hat OpenShift AI 都给出了完整配方，KServe 甚至提供 SLO 驱动的扩缩策略。这是正确的方向。
3. **按并发/ongoing requests** —— Ray Serve 的 `target_ongoing_requests` 属于此类，对多阶段 Agent 流水线更自然。

但 Kubernetes 扩容有一个物理上限：**冷启动时间**。一个 671B MoE 副本的启动包含：拉取/映射数百 GB 权重（即便有本地缓存与 RDMA，也是分钟级）、初始化 NCCL/DeepEP 通信组、捕获 CUDA Graph、预热 KV 缓存。保守估计 5–15 分钟。而潮汐窗口的切换是小时级的，工作日上午 9 点的负载爬升可能在 30 分钟内完成——扩容永远追不上。

由此得到本章最重要的一条工程判断：**推理容量的规划必须按"峰值 + 安全裕量"静态预留，弹性只能削峰填谷，不能替代预留。** 反过来说，TidalAgent 的杠杆在需求侧：把 10,000 个可延迟的 Agent 任务整体挪到 20:00 之后，等价于凭空多出一大块推理容量，且成本为零、无冷启动。

### 对 TidalAgent 的启示

1. **`model-gateway` 必须做前缀亲和路由。** 路由键取 `hash(template_id + system_prompt_version + repo_id)`，把同模板请求打到同副本，直接提升 prefix cache 命中率。这是一个几十行代码、收益立竿见影的优化。
2. **在线与离线 Agent 走不同端点。** 交互式（IDE 内）走在线 vLLM 池，受 SLO 保护；批量（代码评测、文档处理）走 offline batch 端点或低优先级池，允许排队、允许被抢占。这一分层应在 `model-gateway` 的路由表中体现，而不是靠调用方自觉。
3. **不要在 TidalAgent 里做推理扩缩。** 扩缩是推理平台/KServe 的职责。TidalAgent 只提供"需求侧信号"（未来 1 小时将有多少 Agent 任务需要调用模型），供推理团队做容量规划——这是一个跨团队的数据契约，而不是控制回路。
4. **把"KV 缓存占用率"纳入 watchdog 的观测面。** 它比 GPU util 更早、更准地预示推理即将进入过载区。
5. **网络与存储 QoS 与 GPU 同级。** Agent 的产物上传、日志刷盘必须限速（`tc` + 对象存储客户端限流），否则会以"推理抖动"的形式反噬 SLO，且极难定位。

---

## 3.3 GPU 监控：从 DCGM 到业务指标

### 3.3.1 DCGM-exporter 指标全集

NVIDIA DCGM Exporter 以 DaemonSet 形式部署在每台 GPU 节点，暴露 `:9400/metrics`。其默认采集集（`dcp-metrics-included.csv`）覆盖以下族。注意 2025 年后的版本把许多指标从裸数值改为 `_RATIO` 后缀，做 PromQL 时必须先确认版本。

| 类别 | 代表指标 | 含义 | 采集成本 |
|---|---|---|---|
| 设备利用率 | `DCGM_FI_DEV_GPU_UTIL_RATIO` | 采样窗口内是否有 kernel 在跑（**不是**算力占用） | 低 |
| | `DCGM_FI_DEV_MEMORY_UTIL_RATIO` | 显存控制器忙时间占比 | 低 |
| 计算管线（Profiling） | `DCGM_FI_PROF_SM_ACTIVE_RATIO` | SM 上有至少一个 warp 存活的周期占比 | 中（需开 profiling） |
| | `DCGM_FI_PROF_SM_OCCUPANCY_RATIO` | 常驻 warp 数 / 硬件上限 | 中 |
| | `DCGM_FI_PROF_TENSOR_UTIL_RATIO` | Tensor Core 管线活跃周期占比 | 中 |
| | `DCGM_FI_PROF_DRAM_UTIL_RATIO` | HBM 带宽利用率 | 中 |
| | `DCGM_FI_PROF_PIPE_FP16_ACTIVE` 等 | 各计算管线细粒度占用 | 中 |
| 显存 | `DCGM_FI_DEV_FB_USED_BYTES` / `FB_FREE_BYTES` / `FB_CAPACITY_BYTES` | Framebuffer 使用/空闲/总量 | 低 |
| 功耗/温度 | `DCGM_FI_DEV_BOARD_POWER_WATTS` | 整卡功耗（H800 SXM 上限 700W） | 低 |
| | `DCGM_FI_DEV_GPU_TEMP_CELSIUS` / `MEMORY_TEMP_CELSIUS` | 核心/显存温度 | 低 |
| | `DCGM_FI_DEV_GPU_THERMAL_THROTTLE_SECONDS_TOTAL` | 热降频累计时长 | 低 |
| | `DCGM_FI_DEV_GPU_POWER_THROTTLE_SECONDS_TOTAL` | 功耗墙降频累计时长 | 低 |
| ECC/可靠性 | `DCGM_FI_DEV_ECC_SBE_VOL_TOTAL` / `DBE_VOL_TOTAL` | 易失性单/双比特错误 | 低 |
| | `DCGM_FI_DEV_ROW_REMAP_UNCORRECTABLE_TOTAL` | 行重映射失败（**换卡信号**） | 低 |
| | `DCGM_FI_DEV_PAGE_RETIRED_PENDING` | 待退休页（显存劣化前兆） | 低 |
| NVLink | `DCGM_FI_DEV_NVLINK_THROUGHPUT_BYTES_PER_SECOND` | 链路吞吐 | 低 |
| | `DCGM_FI_DEV_NVLINK_CRC_FLIT_ERROR_TOTAL` / `REPLAY_ERROR_TOTAL` | 链路误码/重放（**慢节点信号**） | 低 |
| PCIe | `DCGM_FI_DEV_PCIE_REPLAY_TOTAL` | PCIe 重放次数 | 低 |
| XID | `DCGM_FI_DEV_XID_ERROR` | XID 错误码（79/48/63 等有明确语义） | 低 |

部署要点：

- 必须开启 Kubernetes 集成（`DCGM_EXPORTER_KUBERNETES=true`），否则指标里没有 `exported_pod` / `exported_namespace` / `exported_container`，无法做租户级归因与计费。
- `DCGM_FI_PROF_*` 需要显式启用 profiling，会带来约 1–3% 的额外开销（内部知识，需实测）。建议只在推理节点池开启，训练节点用 DEV 系列即可。
- MIG 场景下每个 GPU 实例是独立 target，label 里会带 `gpu` 与 `GPU_I_ID`；TidalAgent 的 P2 能力（MIG 1g.10gb）必须按实例维度聚合，不能按物理卡聚合。

### 3.3.2 GPU util 为什么骗人

`DCGM_FI_DEV_GPU_UTIL`（nvidia-smi 的 `GPU-Util`）的定义是：在采样周期内，**是否至少有一个 kernel 在 GPU 上执行**。它是一个时间维度的布尔统计，不是空间维度的占用率。

三种典型失真：

1. **访存受限的解码阶段显示 100%。** LLM decode 每生成一个 token 要读一遍权重，SM 的 math pipe 大半空闲，但 kernel 确实一直在跑。此时 100% 的 util 对应的可能是 15% 的 MFU。
2. **多进程共享显示 100%。** 5 个推理服务共享一张卡时，任意时刻总有一个在跑，util 恒为 100%（阿里云 DCGM 文档也指出了这一现象），但每个服务的实际配额可能都远未饱和。
3. **空转 kernel 显示 100%。** 某些框架的 polling/keep-alive kernel 会让卡"看起来在忙"。

正确的口径是**分层**的：

- **第一层：算力占用** —— `DCGM_FI_PROF_TENSOR_UTIL_RATIO`（Tensor Core 活跃周期占比），这是最接近"算力用了多少"的公开指标。
- **第二层：SM 占用** —— `SM_ACTIVE`（有时间维度的"忙"）与 `SM_OCCUPANCY`（空间维度的"挤"）结合看。两者都低 = 真空闲；都高 = 真饱和；一高一低 = 典型的内存墙或调度间隙。
- **第三层：能效交叉验证** —— 功耗是最难伪造的信号。H800 SXM 的 TDP 约 700W，若 `BOARD_POWER_WATTS` 长期在 300W 以下而 util 显示 100%，几乎可以断定是访存受限或通信等待。**"功耗 / TDP" 与 "util" 的背离程度，是判断指标可信度的最快启发式。**
- **第四层：MFU** —— 用 `tokens/s × 每 token FLOPs / 峰值 FLOPS` 计算。训练侧 MFU 30–55% 属正常（MegaScale 报 55.2%），推理侧因批次小、序列短，通常更低，不宜直接对标。

### 3.3.3 常用 PromQL 示例

以下查询假定 DCGM exporter 已带 K8s 标签，vLLM 暴露标准指标。这些查询可直接作为 `tidal-watchdog` 的采集模板。

**（1）节点级真实算力占用（推荐主信号）**

```promql
# 每节点的 Tensor Core 平均活跃度（0-1）
avg by (node) (
  DCGM_FI_PROF_TENSOR_UTIL_RATIO{gpu_pool="inference"}
)

# SM 有时间维度忙、但空间维度不挤 —— 典型的内存墙/通信等待
avg by (node) (DCGM_FI_PROF_SM_ACTIVE_RATIO)
  - avg by (node) (DCGM_FI_PROF_SM_OCCUPANCY_RATIO)
```

**（2）功耗交叉验证（识别"假忙"）**

```promql
# 功耗占 TDP 比例；长期 < 0.45 而 util≈1 时判定为访存受限
avg by (node) (DCGM_FI_DEV_BOARD_POWER_WATTS) / 700

# 降频事件速率（>0 说明热/功耗墙已生效，性能不可信）
sum by (node) (rate(DCGM_FI_DEV_GPU_THERMAL_THROTTLE_SECONDS_TOTAL[5m])) > 0
```

**（3）显存与 KV 缓存压力**

```promql
# 物理显存占用率
avg by (node) (
  1 - DCGM_FI_DEV_FB_FREE_BYTES / DCGM_FI_DEV_FB_CAPACITY_BYTES
)

# vLLM KV 缓存块占用率（比显存更贴近"还能不能接新请求"）
max by (model_name) (vllm:gpu_cache_usage_perc)
```

**（4）硬件健康（用于节点隔离，不用于容量）**

```promql
# 任意不可纠正 ECC / 行重映射失败 → 立即 drain
increase(DCGM_FI_DEV_ECC_DBE_VOL_TOTAL[10m]) > 0
  or DCGM_FI_DEV_ROW_REMAP_UNCORRECTABLE_TOTAL > 0

# NVLink 误码速率（慢节点的早期信号）
sum by (node, gpu) (rate(DCGM_FI_DEV_NVLINK_CRC_FLIT_ERROR_TOTAL[5m])) > 0.1

# XID 非零（79=GPU 掉卡, 48=DBE, 63=行重映射）
DCGM_FI_DEV_XID_ERROR != 0
```

**（5）推理业务 SLO 信号**

```promql
# TTFT p99（按模型）
histogram_quantile(0.99,
  sum by (le, model_name) (rate(vllm:time_to_first_token_seconds_bucket[5m]))
)

# TPOT p99
histogram_quantile(0.99,
  sum by (le, model_name) (rate(vllm:inter_token_latency_seconds_bucket[5m]))
)

# 排队深度（扩缩与门禁的核心信号）
sum by (model_name) (vllm:num_requests_waiting)

# 抢占速率（>0 表示 KV 缓存已不足）
sum by (model_name) (rate(vllm:num_preemptions_total[5m]))

# 前缀缓存命中率
sum(rate(vllm:prefix_cache_hits_total[5m]))
  / sum(rate(vllm:prefix_cache_queries_total[5m]))

# 拒绝率（429 / 总请求）
sum(rate(http_requests_total{code="429"}[5m]))
  / sum(rate(http_requests_total[5m]))
```

**（6）Token 吞吐（计费与容量规划）**

```promql
sum by (model_name) (rate(vllm:generation_tokens_total[1m]))
sum by (model_name) (rate(vllm:prompt_tokens_total[1m]))
```

### 3.3.4 万卡采集架构

**容量估算。** 1,250 节点 × 8 卡 = 10,000 GPU。按默认采集集约 150 条/卡计，DCGM 侧约 150 万活跃序列；node_exporter 每节点约 800–1,200 条，合计约 125 万；kube-state-metrics 在 6 万 Pod 规模下（每 Pod 约 20 条）约 120 万。总计 **400–500 万活跃序列**。

单实例 Prometheus 的经验上限在 100–200 万活跃序列、采样率 50–100 万 samples/s 量级；超过后内存与 WAL 会成为瓶颈，一次高基数查询就可能 OOM。因此必须分层。

**推荐拓扑（三层）：**

```
每节点 dcgm-exporter / node_exporter
        │ (scrape 15s, 本地)
        ▼
分区 Prometheus（每 200–300 节点一个，约 60–80 万序列）
        │ remote_write (压缩 + 队列)
        ▼
全局层：Thanos（对象存储 + Querier/Store）或 VictoriaMetrics Cluster
        │
        ├─→ Grafana（长周期大盘）
        ├─→ Alertmanager（人看的告警）
        └─→ tidal-watchdog（机器读的 SLO 信号）
```

关键设计决策：

| 决策点 | 选项 | 建议 | 理由 |
|---|---|---|---|
| 长期存储 | Thanos vs VictoriaMetrics vs Mimir | 已有 S3/OSS 选 Thanos；追求写入性能与低运维选 VM | Thanos 查询联邦能力成熟；VM 单机写入吞吐更高、压缩比更好 |
| 采集器 | Prometheus vs vmagent | 与存储选型一致 | vmagent 更省内存、支持更激进的 remote write 重试 |
| 分片键 | 按节点池 / 按机架 | **按节点池**（推理/训练/混合） | 与故障域、查询模式一致，便于单池降级 |
| GPU 指标降基数 | 保留 `node/gpu/modelName`，丢弃 `pod_uid`、`container_id` | 必做 | 60k Pod churn 会让 `pod` 标签爆炸 |
| 采集间隔 | GPU 15s；业务 10s；SLO 聚合 30s | 分级 | watchdog 周期 30s，无需更细 |
| 保留期 | 原始 15d；5m 降采样 90d；1h 降采样 2y | 分级 | 容量规划需要年同比 |

**高基数陷阱。** 最常见的错误是给 DCGM 指标打上 `pod` 或 `container` 标签。GPU 指标本应是节点级、低频变化的；一旦绑定到短生命周期 Pod，序列数会随 Pod churn 线性增长，且历史序列永远无法回收。正确做法是：DCGM 只保留 `node/gpu/UUID/modelName`，Pod 归因通过 kube-state-metrics 的 `kube_pod_container_resource_requests{resource="nvidia_com_gpu"}` 做 join，且只在查询时 join、不写入时序库。

### 3.3.5 推理业务指标埋点

硬件指标回答"卡忙不忙"，业务指标回答"用户爽不爽"。后者才是 SLO 的定义域。

| 指标 | 定义 | 采集方式 | 建议分位 |
|---|---|---|---|
| TTFT | 请求提交 → 首 token 返回 | vLLM 原生 histogram / 网关侧 OTel span | p50/p95/p99 |
| TPOT / ITL | 相邻 token 间隔均值 | vLLM 原生 histogram | p95/p99 |
| E2E | 提交 → 末 token | 网关侧计算 | p99 |
| 队列深度 | waiting 请求数 | `vllm:num_requests_waiting` | 瞬时 + 1m max |
| 拒绝率 | 429/503 占比 | 网关 `http_requests_total` | 5m 窗口 |
| Goodput | 满足 SLO 的请求数/秒 | 网关侧按 SLO 判定后计数 | 派生 |
| 前缀命中率 | hits/queries | vLLM 原生 | 5m 均值 |

**为什么要有 Goodput。** 吞吐（tokens/s）可以在违反 SLO 的前提下无限增长——只要把批次开大、让所有人多等一会儿。Goodput 只统计"在 SLO 预算内完成"的请求，是唯一同时反映"快"与"多"的指标（DistServe 一脉的核心论点）。TidalAgent 的容量规划应以 Goodput 为基准，而不是 tokens/s。

**埋点层次。** 建议三层同时存在：

1. **引擎层**（vLLM/SGLang 原生）：零成本，但只有引擎视角，看不到网关限流与路由。
2. **网关层**（`model-gateway`）：能算端到端 E2E、拒绝率、按租户归因，是 SLO 的权威口径。
3. **调用方层**（agent-runtime）：能算"Agent 任务级"的模型调用耗时占比，用于回答"Agent 变慢是模型慢还是工具慢"。

三层通过 OpenTelemetry trace 关联：网关生成 `trace_id`，透传给推理服务（vLLM 支持 OTel），agent-runtime 在 span 中记录 `task_id`。这样一次 Agent 任务的所有模型调用可以串起来看。

### 对 TidalAgent 的启示

1. **watchdog 的主信号应是"队列深度 + TTFT p99 + KV 占用率"三元组，而非 GPU util。** 把 GPU 指标降级为"健康检查"与"归因"用途，这是本章最需要落实到代码的一条。
2. **必须做指标新鲜度检查。** 若 Prometheus 查询返回的时间戳超过 90s，或序列数骤降超过 30%，应判定为"监控失明"并**停止准入**（fail-closed），而不是把缺失当作 0。这是 `headroom` 计算里最容易漏掉、后果最严重的一环。
3. **GPU 指标只保留节点级标签。** 在 `deploy/prometheus/` 的 relabel 配置中显式 drop `pod`、`pod_uid`、`container_id`，否则万卡规模下时序库会在两周内被撑爆。
4. **功耗是低成本的"假忙"检测器。** 在 watchdog 里加一条规则：`util > 0.9 AND power/tdp < 0.45` 持续 10 分钟 → 标记该节点"疑似假忙"，暂不据此判断容量。
5. **把 prefix cache 命中率做成 Agent 侧 KPI。** 它同时反映路由策略好坏与成本高低，且能直接换算成 token 成本节省，是向管理层证明平台价值的好指标。

---

## 3.4 SLO 体系与 headroom 量化

### 3.4.1 SLO 分层

不同调用方对延迟的容忍度差两个数量级，用一套 SLO 覆盖所有人必然导致"要么过度预留、要么批量任务被误杀"。建议三层：

| 层级 | 典型调用方 | TTFT SLO | TPOT SLO | 可用性 SLO | 违约后果 |
|---|---|---|---|---|---|
| **交互式** | IDE 内代码补全、Review 助手 | p99 < 1.5s | p99 < 80ms | 99.9% | 用户可感知卡顿，立即告警 |
| **会话式** | 控制台对话、Agent 多轮 | p99 < 3s | p99 < 120ms | 99.5% | 体验下降，进入燃烧率告警 |
| **批处理** | 夜间代码评测、文档处理 | p99 < 60s | 不限 | 99.0% | 可重试，仅记录 |

注意批处理的 TTFT 可以放宽到分钟级——因为 Agent 任务本身就是异步的，用户第二天才看结果。**把批处理的 SLO 定得和交互式一样严，是容量浪费的主要来源之一**，也是 TidalAgent 存在的经济学基础。

### 3.4.2 错误预算与燃烧率

以 30 天滚动窗口、99.5% 可用性为例：预算 = 0.5% × 43,200 分钟 = **216 分钟**（3.6 小时）。99.9% 则是 43.2 分钟。

采用 Google SRE Workbook 的多窗口多燃烧率告警：

| 燃烧率 | 窗口 | 预算消耗 | 告警级别 | 动作 |
|---|---|---|---|---|
| 14.4× | 1h | 2% | P0（page） | 立即暂停 Agent 准入 + 紧急抢占 |
| 6× | 6h | 5% | P1（page） | 暂停准入，人工介入 |
| 1× | 3d | 10% | P2（ticket） | 降低准入速率，排查 |

对 TidalAgent 而言，错误预算提供了一种**优雅的降级许可**：只要预算充足，就可以容忍短时的 SLO 抖动以换取更高的 Agent 吞吐；预算见底时则无条件保守。这比"固定阈值"更符合业务实际。

一个具体的策略表达：

```
if burn_rate_1h > 14.4:  stop_admission()  + preempt_all()
elif burn_rate_6h > 6:   stop_admission()
elif budget_remaining < 0.2: halve_admission_rate()
else:                    normal()
```

这与 architecture brief 中的 `θ_start/θ_stop` 并不冲突——燃烧率管"事后"，滞回阈值管"事前"，两者是粗调与细调的关系。

### 3.4.3 headroom 的三种量化方法

"还能塞多少"本质上是一个**容量反演**问题。有三种可行方法，精度与成本递增。

**方法 A：资源水位法（最简单，MVP 必做）。**

直接看节点上未被申请的 CPU/内存，扣除安全垫：

```
H_cpu = (C_alloc - C_system_reserve - C_inference_p95 - C_safety) / C_alloc
```

其中 `C_inference_p95` 是推理 Pod 的**实际** CPU 使用 p95（不是 request），因为推理 Pod 往往 request 远大于实际。`C_safety` 取 10–15%，用于吸收突发（tokenizer 峰值、日志刷盘、NCCL 线程抖动）。

优点：实现简单、可解释、不依赖推理内部指标。缺点：无法感知"CPU 还很多但推理已经在排队"的情况。

**方法 B：SLO 裕量法（推荐主用）。**

用当前延迟距 SLO 红线的距离做归一化：

```
H_slo = clamp01( (L_budget - L_p99_now) / (L_budget - L_baseline) )
```

`L_baseline` 是空载或低载时的 p99（例如 300ms），`L_budget` 是 SLO 红线（1500ms）。当 p99 = 300ms 时 H=1；p99 = 1500ms 时 H=0；p99 = 900ms 时 H=0.5。

这个公式的好处是把"延迟"翻译成了"百分比容量"，且天然带有非线性——延迟越接近红线，headroom 衰减越快，符合排队系统的实际行为（M/M/c 在 ρ→1 时延迟发散）。

**方法 C：压力测试曲线法（最准，需离线标定）。**

在受控条件下做阶梯加压，测出 `TTFT_p99 = f(QPS)` 曲线，找到拐点 `QPS_knee`（曲线斜率突增处）：

```
H_load = (QPS_knee × safety_factor - QPS_now) / (QPS_knee × safety_factor)
```

`QPS_knee` 应随模型、序列长度分布、批次配置变化而重新标定，建议每周一次或每次模型更新后一次。AWS EKS 的 HPA/KEDA 指南与 OneSourceCloud 的"TTFT 作为容量测试"都采用了类似思路。

实践建议：**A 做兜底、B 做主信号、C 做季度校准**。三者不一致时取最小值，并记录分歧用于事后分析。

### 3.4.4 从 headroom 到"还能塞多少 Agent"

`headroom` 是归一化标量，调度器需要的是**整数名额**。转换公式：

```
slots = floor( min over r∈{cpu, mem, net, slo} ( (capacity_r - used_r - safety_r) / per_agent_r ) )
```

以 architecture brief 的规模假设做一次完整演算（单节点，192 vCPU / 1.5 TiB）：

| 资源 | 容量 | 已用（推理 p95） | 安全垫 | 单 Agent 需求 | 可容纳 |
|---|---|---|---|---|---|
| CPU | 192 vCPU | 48 vCPU | 16 vCPU | 2 vCPU（实际约 1.2） | (192-48-16)/2 = **64** |
| 内存 | 1536 GiB | 400 GiB | 128 GiB | 4 GiB（实际约 2.5） | (1536-400-128)/4 = **252** |
| 网络 | 25 Gbps | 8 Gbps | 4 Gbps | 0.2 Gbps | **65** |
| 密度上限 | — | — | — | — | **48**（brief 硬约束） |

结论：CPU 与网络是双约束，最终由**密度上限 48** 兜底。这与 brief 中"每节点 48 Pod"的设定自洽——说明该数字不是拍脑袋，而是 CPU 侧的合理产物。

但注意：上面的算法用的是 request 而非实际使用。若 Agent 实际只用 1.2 vCPU，理论上可塞 106 个；限制到 48 是为了保护推理的**尾延迟**（CPU 争抢会影响 tokenizer 与前端）。**这是一个典型的"用 request 换稳定性"的取舍，应当在文档中显式记录，而不是埋在代码里。**

**合成 headroom 的实现（不可变风格）：**

```python
from dataclasses import dataclass
from datetime import datetime

@dataclass(frozen=True)
class ResourceMargin:
    name: str
    capacity: float
    used: float
    safety: float

    @property
    def ratio(self) -> float:
        if self.capacity <= 0:
            return 0.0
        return max(0.0, min(1.0, (self.capacity - self.used - self.safety) / self.capacity))

@dataclass(frozen=True)
class HeadroomSnapshot:
    ts: datetime
    margins: tuple[ResourceMargin, ...]
    slo_ratio: float
    stale: bool

    @property
    def value(self) -> float:
        if self.stale:
            return 0.0                      # fail-closed
        return min([m.ratio for m in self.margins] + [self.slo_ratio])
```

`min()` 而非加权平均是关键：加权平均会让"CPU 空但 SLO 贴线"的节点得到高分，从而误准入。`min()` 保守但正确，且解释成本低——运维一眼能看出是哪个资源卡住了。

**滞回与去抖。** 单点采样噪声极大（GC、日志轮转、批处理抖动都会造成毛刺）。建议：

- 对 `value` 做 EWMA（α≈0.3），半衰期约 2 个采样周期；
- 启动需连续 3 个周期 `≥ θ_start`，暂停需连续 2 个周期 `< θ_stop`；
- 增加"最小驻留时间"（启动后 10 分钟内不因小幅波动暂停），避免抖动导致的反复扩缩。

### 3.4.5 告警分级

| 级别 | 触发条件 | 通知渠道 | 自动动作 | 人工 SLA |
|---|---|---|---|---|
| **P0** | TTFT p99 > 2× SLO 且持续 5min；或推理 5xx > 5% | 电话 + IM | 立即暂停准入、按优先级逆序抢占全部 tidal Pod | 15 分钟 |
| **P1** | 燃烧率 6× / 6h；或队列深度 > 阈值 10min | IM + 邮件 | 暂停准入、通知 on-call | 1 小时 |
| **P2** | 燃烧率 1× / 3d；单节点 XID/ECC 异常 | 工单 | 隔离节点、降低该节点权重 | 1 个工作日 |
| **P3** | 容量预警（headroom < 0.3 持续 1h）；前缀命中率下降 | 日报 | 无 | 下个迭代 |

告警设计的两条原则：

1. **P0 必须自动化。** 等人接电话的 15 分钟里，SLO 已经烧掉 25% 的日预算。TidalAgent 的抢占必须在秒级完成，不能依赖人工确认。
2. **抑制规则要写对。** 节点级告警（XID）应抑制其上所有 Pod 级告警，否则一次掉卡会产生上百条噪声。Alertmanager 的 `inhibit_rules` 按 `node` 匹配即可。

### 对 TidalAgent 的启示

1. **`headroom` 的输入必须是"已校验的新鲜数据"。** 建议 `HeadroomSnapshot` 带 `stale` 字段，任何数据源超过 90s 未更新即置位，`value` 直接归零。这个 fail-closed 设计能在 Prometheus 故障时保住推理 SLO。
2. **用 SLO 裕量法做主信号，资源水位法做兜底。** 前者对负载敏感但依赖推理指标质量；后者粗糙但永远可用。两者取 min 是稳妥的工程折中。
3. **`θ_start=0.35 / θ_stop=0.20` 的滞回带宽度合理，但应做成配置。** 带宽过窄会导致频繁启停（每次启停都有 Pod 创建/销毁成本），过宽则失去调节意义。0.15 的差值对应约 3 个采样周期的缓冲，是经验上的甜点。
4. **错误预算应作为"降级许可"接入调度器。** 预算充足时可以激进一点（θ_start 下调），预算见底时无条件保守。这让平台在"效率"与"稳定"之间有了一个可调的旋钮，而不是二选一。
5. **抢占必须分级。** 不是所有 tidal Pod 都该被同时杀掉：优先杀"未开始执行"和"已 checkpoint"的，最后才杀"运行中且无检查点"的。这要求 agent-runtime 的 checkpoint 协议在任务开始后 N 分钟内必须产生第一个检查点。

---

## 3.5 训练任务监控与潮汐共存

### 3.5.1 万卡训练的故障画像

万卡集群的故障率可以用一个简单模型估算：若单卡 MTBF 为 2 万小时，10,000 张卡的集群 MTBF 约为 **2 小时**。也就是说，一个持续 30 天的训练任务，平均会遭遇约 360 次硬件故障。这不是异常，这是基线。

工业界的实测与之吻合：字节 MegaScale 在 12,288 GPU 上训练 175B 模型，MFU 55.2%，其工程论文的重心不在模型而在**容错**；DLRover（蚂蚁）明确指出"节点故障概率随集群规模线性上升"；腾讯的万卡平台设计文档把"稳定性"与"效率"并列为两大挑战。

故障类型学：

| 类型 | 占比（经验值） | 表现 | 检测手段 |
|---|---|---|---|
| 硬故障（掉卡、掉节点） | 30–40% | 进程退出、XID 79/48 | DCGM XID、kubelet NotReady |
| 静默错误（SDC） | 5–10% | loss 异常但不报错 | loss 曲线突变、梯度范数异常 |
| 慢节点/慢卡 | 30–40% | 步时抖动、all-reduce 拖尾 | 步时 p99/中位数比、NCCL 计时 |
| 网络故障（IB/NVLink） | 10–20% | 通信超时、重传 | IB 端口计数器、NVLink CRC |
| 存储/检查点故障 | 5–10% | checkpoint 写入超时 | 对象存储延迟、写入失败率 |

### 3.5.2 慢节点与静默错误：最难的两类

**慢节点（straggler）** 是万卡训练的头号效率杀手。在同步数据并行中，一个 rank 慢 10%，整个集群就慢 10%——木桶效应被放大了一万倍。检测方法：

- **步时对比**：每 rank 上报 `step_duration`，计算 `p99/median`。超过 1.15 即标记可疑。
- **通信计时**：NCCL 的 all-reduce 耗时应各 rank 接近；若某 rank 显著偏高，问题可能在它的网卡或上游交换机。
- **DCGM 交叉验证**：慢 rank 对应的 GPU 往往有较高的 NVLink CRC 错误率或降频时长。这是"从症状定位到硬件"的关键链路。

**静默数据损坏（SDC）** 更隐蔽：GPU 计算结果是错的，但没有任何错误码。表现为 loss 突然跳变或无法收敛。检测依赖：

- loss 曲线的统计检验（滑动窗口的均值偏移）；
- 梯度范数的异常检测；
- 周期性做"已知输入 → 已知输出"的自检（代价高，通常只在怀疑时做）。

摩尔线程在 GAIR 2025 的分享中有一句准确的总结："万卡训练中最危险的往往是不报错的故障。"这也是为什么 DCGM 的 ECC/行重映射指标必须长期采集——它们是"尚未发作的故障"的唯一前兆。

### 3.5.3 训练监控的关键指标

| 指标 | 来源 | 阈值/用法 |
|---|---|---|
| `step_duration_seconds` | 训练框架埋点 | p99/median > 1.15 告警 |
| `nccl_allreduce_duration` | NCCL/NCCLX 日志解析 | 突增 2× 且持续 3 步 |
| `DCGM_FI_DEV_XID_ERROR` | DCGM | 非零即隔离 |
| `DCGM_FI_DEV_ROW_REMAP_UNCORRECTABLE_TOTAL` | DCGM | >0 立即换卡 |
| `DCGM_FI_DEV_NVLINK_CRC_FLIT_ERROR_TOTAL` | DCGM | 速率 > 0.1/s 标记 |
| GPU 降频时长 | DCGM | 占比 > 5% 标记 |
| checkpoint 写入耗时 | 框架埋点 | > 5min 或失败 |
| `torch_nccl_timeout` 计数 | 框架 | 触发即视为故障 |
| 有效训练时间占比 | 派生 | < 90% 需复盘 |

"有效训练时间占比"（goodput of training）是最值得上墙的单一指标：它把故障、重启、回滚、等待全部折算成一个百分比，直接对应算力浪费。

### 3.5.4 与推理/Agent 的冲突面

TidalAgent 的 Agent Pod 跑在 GPU 节点的 CPU 上，与训练任务的冲突不是"抢 GPU"，而是四条更隐蔽的路径：

1. **CPU 争抢影响 dataloader。** 训练的数据加载、解码、增强都在 CPU 上；CPU 被 BE 任务挤占会导致 GPU 饥饿，表现为"GPU util 掉到 60%"。这类问题在监控上看起来像"训练变慢"，根因却在隔壁的 Agent Pod。
2. **NUMA 与内存带宽。** Agent 的内存访问会占用同 NUMA 节点的带宽，对 all-reduce 的 host-side 路径有影响。
3. **网络与存储。** Agent 的产物上传、日志写入会与 checkpoint 抢带宽。一次 10,000 Pod 的集中产物上传，足以让 checkpoint 写入超时。
4. **整机功耗。** H800 节点 8 卡满载约 5.6kW，加双路 CPU 与风扇接近 7kW。Agent 把 CPU 打满会额外增加 0.5–1kW，可能触发机柜 PDU 上限，导致整柜降频。

因此**结论很明确：TidalAgent 不应与训练任务同节点**。architecture brief 中"PriorityClass: training > inference > tidal-agent"（D-013）的设定隐含了"可以共存"，但从工程实践看，更安全的做法是**节点池物理隔离**：

| 节点池 | 承载 | TidalAgent 可否进入 |
|---|---|---|
| `inference` | 在线推理 | 可（夜间推理降载后） |
| `mixed` | 推理 + 训练分时复用 | 谨慎（需 SLO 门禁 + 训练窗口感知） |
| `training` | 长周期训练 | **禁止**（taint 硬隔离） |

如果集群确实需要"训练/推理分时复用"（这是提升利用率的最有效手段），那也应该由 ML 平台在**作业级**做（训练任务排队等推理低谷），而不是由 TidalAgent 在**Pod 级**插入——两者的粒度差了两个数量级，后者必然引发资源碎片与干扰。

Kimi 的训推混部实践（InfoQ 2025）提供了有价值的参考：他们通过故障隔离、快速恢复、资源超卖与优先级抢占实现混部，但前提是**自己掌控了训练框架与推理框架两侧**。TidalAgent 作为第三方平台，不具备这个前提，因此应选择更保守的边界。

### 对 TidalAgent 的启示

1. **`training` 节点池用 taint 硬隔离，不靠调度器自觉。** 这是本章最"不性感"但最容易被事故教育的一条。
2. **watchdog 应感知训练窗口。** 若平台提供了训练作业的 API 或 K8s CRD，可读取"当前是否有大规模训练在跑"；有则进一步收紧 `θ_start`。这是低成本的上下文增强。
3. **产物上传必须限速与错峰。** 在 `agent-runtime` 侧对对象存储客户端做令牌桶限流（如 50 MB/s/节点），并避免在整点集中上传。checkpoint 窗口期（通常每 N 小时）应进一步降速。
4. **监控"训练 goodput"而非仅"训练是否在跑"。** 若 TidalAgent 上线后训练 goodput 下降超过 2%，应视为回归并回滚——这是一个可量化的共存验收标准。
5. **不要把"训练故障"纳入 TidalAgent 的处置范围。** 训练的重启、检查点、节点隔离是 ML 平台的职责。TidalAgent 只做一件事：不在训练节点上制造干扰。

---

## 3.6 本章小结：监控-调度契约

把上述内容收敛成一个可实现的接口，是本章的最终交付物。

**TidalAgent 与 ML 平台之间的契约应当是"只读观测 + 配额借用"，而不是"双向控制"。**

```
┌──────────────────────────────────────────────────────────┐
│ ML 平台 / 推理平台（不可侵入）                              │
│  · 暴露 Prometheus 指标（DCGM + vLLM + 网关）              │
│  · 提供 Kueue ClusterQueue（可借用的空闲配额）              │
│  · 提供节点池 label/taint                                  │
└───────────────────────┬──────────────────────────────────┘
                        │ 只读查询 + 配额声明
                        ▼
┌──────────────────────────────────────────────────────────┐
│ tidal-watchdog                                           │
│  1. 采集：队列深度 / TTFT p99 / KV 占用 / CPU 空闲 / 功耗   │
│  2. 校验：新鲜度、序列数突变、假忙检测                       │
│  3. 合成：headroom = min(H_slo, H_cpu, H_mem, H_net)      │
│  4. 去抖：EWMA + 滞回 + 最小驻留                            │
│  5. 输出：HeadroomSnapshot（不可变、带 ts 与 stale 标记）   │
└───────────────────────┬──────────────────────────────────┘
                        │ 纯函数式消费
                        ▼
┌──────────────────────────────────────────────────────────┐
│ tidal-scheduler                                          │
│  · 窗口开启 AND headroom ≥ θ_start → 准入                 │
│  · headroom < θ_stop 连续 2 周期 → 暂停                   │
│  · 燃烧率 > 14.4× → 紧急抢占（分级）                       │
└──────────────────────────────────────────────────────────┘
```

三条设计原则，贯穿全章：

1. **可解释优先于精确。** `min()` 合成虽然保守，但运维能一眼看出瓶颈资源；加权评分虽然"更优"，但没人能解释为什么 0.42 而不是 0.38。
2. **失败要朝安全方向失败。** 指标缺失、查询超时、序列断裂，一律视为"没有余量"。宁可少跑几个 Agent，不可击穿推理 SLO。
3. **时间维度的杠杆远大于空间维度。** 把 10,000 个任务从白天挪到夜间，收益是"一整个推理峰值容量"；而在调度算法上优化 5% 的碎片率，收益只是几个百分点。TidalAgent 的价值主张应始终锚定在前者。

---

## 参考资料

**ML 平台与调度**

1. Kubeflow 官网 — https://www.kubeflow.org/
2. Kubeflow Trainer Roadmap（TrainJob API / Kueue 集成）— https://github.com/kubeflow/trainer/blob/master/ROADMAP.md
3. Kubeflow Katib 概览 — https://www.kubeflow.org/docs/components/katib/overview/
4. Ray Serve LLM 架构 — https://docs.ray.io/en/latest/serve/llm/architecture/overview.html
5. Anyscale: AI agents on Ray Serve — https://www.anyscale.com/blog/ai-agents-on-ray-serve-single-to-multi-agent-architecture
6. Google Cloud: Improving Ray Serve LLM on GKE — https://cloud.google.com/blog/products/containers-kubernetes/improving-ray-serve-llm-on-gke-throughput-latency
7. Slurm vs Kubernetes for AI/ML (WhiteFiber, 2026) — https://www.whitefiber.com/blog/slurm-vs-kubernetes
8. Nebius: Slurm vs K8s for model pre-training — https://nebius.com/blog/posts/model-pre-training/slurm-vs-k8s
9. ClearML: Managing Across Schedulers — https://clear.ml/blog/managing-across-schedulers-hpc-meets-kubernetes
10. Koordinator 架构概览 — https://koordinator.sh/docs/architecture/overview
11. Koordinator v1.6.0 Release — https://koordinator.sh/blog/release-v1.6.0
12. Volcano Cloud Native Colocation — https://volcano.sh/docs/keyfeatures/cloudnativecolocation/
13. 阿里云 智能计算灵骏 — https://www.aliyun.com/product/lingjun
14. 腾讯云 MegaScale 万卡集群训练平台设计 — https://developer.cloud.tencent.com/article/2435492

**推理引擎与 MoE**

15. vLLM: Anatomy of a High-Throughput LLM Inference System (2025-09) — https://vllm.ai/blog/2025-09-05-anatomy-of-vllm
16. vLLM: Large Scale Serving, DeepSeek @ 2.2k tok/s/H200 with Wide-EP (2025-12) — https://vllm.ai/blog/2025-12-17-large-scale-serving
17. llm-d: Deploy Prefill/Decode Disaggregation — https://llm-d.ai/docs/well-lit-paths/foundations/pd-disaggregation
18. llm-d: Scale MoE Models with Wide Expert Parallelism — https://llm-d.ai/docs/well-lit-paths/foundations/wide-expert-parallelism
19. vLLM Production Stack: Autoscaling with KEDA — https://docs.vllm.ai/projects/production-stack/en/vllm-stack-0.1.7/use_cases/autoscaling-keda.html
20. AWS EKS: Autoscale AI inference with HPA and KEDA — https://docs.aws.amazon.com/eks/latest/userguide/ml-inference-autoscaling-hpa-keda.html
21. SGLang vs vLLM (TensorMesh, 2026) — https://tensormesh.ai/learn/vllm-vs-sglang/
22. DistServe: Throughput is Not All You Need — https://haoailab.com/blogs/distserve/
23. Modular: Key metrics for LLM inference — https://handbook.modular.com/llm-inference-basics/llm-inference-metrics/

**GPU 监控与可观测性**

24. NVIDIA DCGM Exporter 默认指标集 — https://github.com/NVIDIA/dcgm-exporter/blob/main/etc/dcp-metrics-included.csv
25. NVIDIA DCGM Profiling 文档 — https://docs.nvidia.com/datacenter/dcgm/latest/learn/modules/profiling.html
26. Last9: DCGM Exporter Setup and GPU Metrics Guide — https://last9.io/blog/dcgm-exporter/
27. GMI Cloud: GPU Utilization Monitoring, Finding the 40% You Are Wasting — https://www.gmicloud.ai/en/blog/gpu-utilization-monitoring-finding-the-40-you-are-wasting
28. Exoscale: Scaling Prometheus with Thanos — https://www.exoscale.com/blog/prometheus-limits-at-scale/
29. VictoriaMetrics vmagent 文档 — https://docs.victoriametrics.com/victoriametrics/vmagent/
30. Last9: Thanos vs VictoriaMetrics — https://last9.io/blog/thanos-vs-victoriametrics/

**训练稳定性**

31. DLRover: 千卡级大模型训练稳定性保障实践 — https://github.com/intelligent-machine-learning/dlrover/blob/master/docs/blogs/stabilize_llm_training_cn.md
32. InfoQ: Kimi 大模型训推混部的稳定性与资源优化实战 — https://www.infoq.cn/article/GMbRLSluQqjMvNqgOiWS
33. 大规模 GPU 集群运维实践：假装万卡 — https://zhuanlan.zhihu.com/p/1938552023659284195
34. 摩尔线程 GAIR 2025：万卡训练中最危险的是不报错的故障 — https://m.leiphone.com/category/chips/GzQbwUjfbsaBdJmu.html