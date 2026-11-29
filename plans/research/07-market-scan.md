# 07 市场相似工具深度扫描与能力借鉴矩阵

> 版本：v1.0 ｜ 日期：2026-11-22 ｜ 状态：调研交付（待评审）
> 架构基准：`plans/specs/00-architecture-brief.md`；摘要：`plans/research/00-executive-summary.md`
> 方法：以 2025-2026 公开资料为主（WebSearch/WebFetch 检索，检索时点 2026-11-22），
> 厂商未公开或检索不到的部分以「内部知识」标注；时间敏感结论均给出出处。
> 范围：8 大类、60 余个产品与开源项目；产出 32 条可落地借鉴项与 1 张差异化定位矩阵。

---

## 0. 摘要

### 0.1 为什么需要这份扫描

TidalAgent 的架构已经回答了「怎么做」：Kueue 做准入、Koordinator 做混部 QoS、gVisor 做沙箱、
mcp-gateway 做凭据代理、tidal-scheduler 做潮汐窗口与分层公平。但架构正确不等于产品正确。
本扫描要回答三个问题：

1. **市场上是否已经有同类产品**？如果有，TidalAgent 是重复造轮子还是填补空白？
2. **每一层能力，最成熟的外部实现是什么**？它们的接口、数据模型、失败模式能否直接借用？
3. **哪些能力看似相关、实则不该做**？避免把有限的 P0 工程量投入红海。

扫描不追求穷举，而追求「可借鉴密度的最大化」：每个类别选 5-13 个代表，
重点拆解其**机制**而非营销话术，并统一映射到 TidalAgent 的模块边界。

### 0.2 七条结论

**结论一：没有产品同时覆盖「时间窗口 + 万级公平队列 + 用户托管凭据分发」。**
市场被切成三块：GPU 配额与调度（Run:ai、Kueue、Volcano、KAI）解决「空间上谁能用多少」；
工作流编排（Argo、Flyte、Temporal）解决「任务之间怎么串」；
编码 Agent 平台（Copilot、Devin、GitLab Duo）解决「单个开发者如何异步委托」。
三者之间有一块明显的空白：**以组织为粒度、在时间维度上批量调度、并为每个员工保管和代理凭据**。
TidalAgent 正好落在这块空白上。

**结论二：调度层的正确姿势是「不替换调度器，只做策略层」。**
2026 年的社区共识已经非常清楚：Kueue 负责准入与配额（门卫），kube-scheduler 负责放置，
Volcano/KAI 负责 gang 与队列公平（替换调度器），三者可组合而非互斥。
TidalAgent 选择 Kueue + kube-scheduler 是主流路线；需要补的是 Kueue 的
cohort 借用上限、回收策略、以及面向员工的 ETA 与公平性可视化，而不是自研调度器。

**结论三：Agent 平台的竞争焦点已经从「模型能力」转向「控制平面」。**
GitHub 在 2026-02 将 Enterprise AI Controls 与 agent control plane 转为 GA，
提供 AI 管理员角色、Agent 清单、模型钉住、MCP 允许/拒绝列表；
GitLab 在 2026-01 将 Duo Agent Platform 转为 GA，并支持自托管 AI Gateway 与自托管模型。
这说明「企业 Agent 治理」正在成为独立品类，而 TidalAgent 的 mcp-gateway
在**工具哈希钉住 + 凭据不进沙箱**上比 GitHub 的服务器级 allowlist 更细一层。

**结论四：模型网关的必备能力是「虚拟密钥 + 多维预算 + 故障回退」，且预算必须防绕过。**
LiteLLM 用 virtual key 把「预算、模型白名单、速率」绑定到用户/团队/任务；
但 2026-03 的 issue #24770 暴露了一个真实教训：当模型别名与实际部署名不一致时，
预算可被模型管理接口绕过。TidalAgent 的 model-gateway 若只做「租户限流 + token 计量」，
会在多任务、多端点、多别名场景下重蹈覆辙。预算校验必须放在**别名解析之后、路由之前**。

**结论五：凭据管理的方向是「动态、短时、可吊销」，而不是「加密存储 + 解密使用」。**
Vault 的 dynamic secrets 提供 lease/TTL/续租/吊销的完整生命周期；
Teleport 用短时证书与 access request 把「人访问基础设施」变成可审计的即时授权。
TidalAgent 已有的「信封加密 + JIT scoped token + owner_uid fail-closed」方向正确，
缺的是**租约化**（自动续租、到期吊销、异常吊销）与**审批流**，这决定了几万任务夜间运行时
凭据暴露面能否收敛到分钟级。

**结论六：门户与模板的价值不在 UI，而在「信息架构」。**
Backstage 的 catalog entity 模型（Component/System/API/Resource/Template）与
scaffolder 的「模板 + 参数 schema + 步骤 + dry run」是经过大规模验证的抽象。
TidalAgent 的控制台目前是「表单提交任务」，应升级为「目录 + 模板 + 预览」，
但不必引入 Backstage 的插件运行时（运维成本高、TypeScript 插件门槛高）。

**结论七：混部是唯一不能借、只能自建的部分。**
Koordinator、Katalyst、Crane 都开源且成熟，但它们的默认参数、QoS 类别、干扰指标
都是为「在线微服务 + 离线批处理」设计的，不适用于「推理 TPOT p99 + Agent CPU 突发」。
TidalAgent 必须自己做 headroom 合成、阈值标定与两档让路；可借的是 QoS 机制与干扰检测算法，
不是策略本身。

---

## 1. 市场地图与分类框架

把 60 余个工具放进一个四层模型，可以看清它们各自解决哪一段问题：

```
治理与分发层   目录/模板(Backstage,Port) 批量变更(Sourcegraph) 凭据(Vault,Teleport) 网关(LiteLLM,Kong)
                     ▲
执行与沙箱层   Agent运行时(OpenHands,SWE-agent) 工作流(Argo,Flyte,Temporal) 沙箱(Docker,K8s,VM)
                     ▲
队列与配额层   Kueue,Volcano,YuniKorn,KAI,Run:ai,Armada,Slurm,PAI-DLC
                     ▲
资源供给层     万卡H800 / 推理集群 / 训练集群 / 闲置CPU
```

TidalAgent 的特殊性在于：它在**每一层都加了一个时间轴**。配额层看潮汐窗口，
执行层看可抢占性，治理层看「窗口内才允许分发」。市场上的工具几乎都把时间当作
「cron 触发器」或「保留期」，而不是「一等调度维度」。这是本报告最重要的观察。

### 1.1 GPU/AI 集群调度与配额

| 产品/项目 | 类型与归属 | 核心机制 | 可借鉴点 | 局限或不适用 |
|---|---|---|---|---|
| Run:ai（NVIDIA） | 商业平台，2024-12 被 NVIDIA 收购，2026-10 开源核心（含 KAI Scheduler） | 配额（quota）+ 过度使用（over-quota）+ 公平份额 + 抢占；v2.24 引入 time-based fairshare | 配额仪表盘、超额借用与回收、时间感知公平、抢占事件可视化 | 面向 GPU 与团队，不面向「员工级万级任务」；开源后支持主体转移，长期治理待观察 |
| KAI Scheduler | NVIDIA/Run:ai 开源，CNCF 方向 | gang 调度、队列公平、拓扑感知、bin-packing；GPU 共享借 HAMi-core | gang 准入、拓扑放置、队列公平 | 以 GPU 为中心；CPU-only 场景能力过剩 |
| Volcano | CNCF 孵化，批处理调度器 | Proportion 插件按权重分队列，DRF 插件做多维公平；gang；vGPU；v1.15 gang 粒度抢占 | 队列权重与保底（min）、DRF 多维公平、gang 粒度抢占 | 替换默认调度器，运维与升级成本高；与 Kueue 同时启用需明确分工 |
| Kueue | Kubernetes SIG，准入层 | ClusterQueue/LocalQueue/Cohort；borrowingLimit/lendingLimit；stopPolicy HoldAndDrain；reclaimWithinCohort | 借用上限、队列停排与排水、跨队列回收、与 Job 解耦 | 不做放置；公平性偏「配额公平」，缺时间维度与员工级 ETA |
| YuniKorn | Apache，资源调度器 | 层级队列、fair share、gang、跨队列抢占 | 层级队列（部门→团队→个人）与公平份额 | 生态与 K8s 原生集成弱于 Kueue/Volcano；社区活跃度较低 |
| Domino Data Lab | 商业 MLOps 平台 | 按席位 + GPU 小时计费；工作区、实验、模型 | 工作区即环境、按用量计费、企业治理 | 面向数据科学家交互式工作，不是批量 Agent 队列 |
| Determined AI（HPE） | 开源 + 企业版 | 资源池、实验跟踪、分布式训练、超参搜索 | 资源池抽象、实验可复现 | 训练导向，缺少任务级公平与凭据治理 |
| Anyscale / Ray | 商业 + 开源 | Ray Serve/Train/Data；placement group；autoscaler | 任务级弹性、placement group 表达亲和/反亲和 | 需要改写应用为 Ray 模型；不适合「任意容器任务」 |
| SkyPilot | 开源（UC Berkeley 衍生） | 跨云/跨 K8s 作业队列、spot 自动恢复、Slurm 支持 | CLI 作业队列、失败自动恢复、spot 容错、跨集群 | 偏「提交-运行」体验，缺组织级公平与配额治理 |
| Armada | 开源（G-Research） | 多集群批处理元调度器、公平排队、gang | 多集群统一队列、大规模短任务吞吐 | 需要独立控制面；与 K8s 原生队列并存增加复杂度 |
| Slurm / Slinky | HPC 调度器 / K8s 集成项目 | Slurm 队列与优先级；Slinky 把 Slurm 作为 K8s 一等调度器 | 成熟队列语义、预留（reservation）、公平分享树 | 与 K8s 生态割裂；容器化后运维复杂 |
| 阿里云 PAI-DLC | 商业 | 2026-10 起采用 quota 调度引擎，按任务类型分层、动态优先级触发抢占 | 任务类型分层（训练/推理/开发）、quota 申请流程 | 绑定阿里云；不开放调度内核 |
| 字节跳动 MLP | 内部平台（公开资料有限，内部知识） | 统一训练/推理资源池、队列与配额、任务优先级 | 超大规模内部平台的队列分层与配额审批 | 不对外，无法直接复用 |
| 华为 ModelArts | 商业 | 资源池、训练作业、队列、自动学习 | 资源池与作业模板、企业级权限 | 绑定华为云；调度细节不开放 |

**观察一：配额模型正在从「静态上限」走向「保底 + 借用 + 回收」。**
Kueue 的 cohort、Run:ai 的 over-quota、Volcano 的 proportion 都在表达同一件事：
给每个队列一个保底（nominal/min），允许在空闲时借用，繁忙时按优先级回收。
TidalAgent 的租户配额目前是「并发上限 + 每日 CPU·h + 每日 token」，
缺「保底/借用/回收」三件套。潮汐场景下这尤其重要：夜间应该允许租户大幅超额，
白天窗口关闭时必须能快速回收，而不是等到任务自然结束。

**观察二：公平性有两个时间尺度。**
短尺度是「当前队列谁先出队」（DRF/EDF/回填），长尺度是「过去一个月谁用得多」
（time-based fairshare）。Run:ai v2.24 明确引入时间维度，说明仅靠瞬时公平会让
「每天零点重置」被策略性利用。TidalAgent 已有老化防饥饿，但老化只解决「等太久」，
不解决「长期占用」。建议在 DRF 权重中引入 7/30 天滑动用量，作为 P1 改进。

**观察三：国内平台的共同点是「配额审批 + 任务类型分层」，缺「员工级公平」。**
PAI-DLC 的 quota 引擎按训练/推理/开发分层，ModelArts 以资源池为核心，
字节 MLP 以内部统一资源池为核心。它们的配额是「部门/项目」粒度，审批是人工流程。
TidalAgent 面向 10,000+ 员工，配额必须是自动化的、可解释的、可申诉的，
这是国内平台没有解决、也不打算解决的问题。

### 1.2 批量/工作流编排

| 产品/项目 | 类型 | 核心机制 | 可借鉴点 | 局限 |
|---|---|---|---|---|
| Argo Workflows | CNCF，K8s 原生 | DAG/步骤、artifact、workflow template、exit handler、CronWorkflow、map-reduce | DAG 表达、模板复用、失败退出处理、制品传递 | 大规模工作流对 etcd/apiserver 压力大；无内置公平队列 |
| Flyte | 开源（LF AI） | 强类型、版本化、FlytePropeller、map task、缓存、多租户 | 类型安全的任务契约、版本不可变、任务级缓存 | 学习曲线陡；需要写 Python DSL |
| Kubeflow Pipelines | 开源 | 组件、管线、实验、KFP v2 | 组件市场、实验对比 | 平台重；与 K8s 版本耦合 |
| Metaflow | Netflix 开源 | @flow/@step、卡片、部署到 Argo/AWS | 开发者体验、步骤级人机协作 | 偏数据科学；调度依赖外部 |
| Temporal | 商业 + 开源 | 持久化执行、事件历史、活动重试、确定性重放 | 事件日志、重放恢复、长事务、信号/查询 | 需要 worker 常驻；不适合纯批处理 |
| Airflow 3 | Apache | DAG、资产感知调度、DAG 版本化、任务执行 API | 资产驱动、版本化、成熟的运维生态 | 调度延迟较大；不适合秒级万级任务 |
| Prefect | 商业 + 开源 | flow/deployment、动态工作流、事件驱动 | 动态 DAG、部署即代码 | 公平与配额能力弱 |
| Dagster | 商业 + 开源 | 软件定义资产（asset）、血缘、分区 | 资产血缘、数据质量检查 | 面向数据资产，不面向 Agent 会话 |
| AWS Step Functions | 商业 | 状态机、Standard 最长 1 年、25,000 历史事件、256 KiB 载荷 | 状态机语义、可视化、与 Bedrock AgentCore 分工 | 云绑定；历史与载荷限制；成本随状态转移上升 |

**观察四：DAG 与持久化执行是两种不同的抽象，TidalAgent 两者都需要一点。**
Agent 任务内部是「步骤序列」（clone → 改代码 → 测试 → review → 分发），
适合 DAG；但步骤可能跑几小时、会被抢占、需要从中间恢复，适合持久化执行。
Temporal 的事件历史 + 确定性重放是最干净的模型，但引入 Temporal 集群对 P0 过重。
折中方案：在 tidal-runner 内实现**轻量步骤事件日志**（append-only，步骤 ID + 输入哈希 +
输出引用），恢复时重放未完成步骤；这既借了 Temporal 的语义，又不引入第二个控制面。

**观察五：Flyte 的「强类型 + 版本不可变」对多租户平台是刚需。**
当 10,000 个员工提交任务、模板由平台团队维护时，最大的事故来源不是调度失败，
而是「模板悄悄变了，历史任务无法复现」。Flyte 要求任务定义有类型签名、版本号、
不可变制品，这对 TidalAgent 的任务模板（code_dev/code_eval/review/doc/data）
同样适用：模板版本一旦发布不可修改，任务记录固定引用某个版本。

**观察六：Argo 的 exit handler 与 artifact 机制可以直接借用。**
TidalAgent 需要「任务失败也要回收产物、写审计、通知用户」，这正是 exit handler 的语义；
产物上传到对象存储、下游任务按引用读取，正是 artifact 的语义。
不必引入 Argo CRD，但应在任务状态机中显式建模 `on_exit` 与 `artifacts`。

### 1.3 企业编码 Agent 平台（重点对标）

| 产品 | 形态 | 核心机制 | 可借鉴点 | 数据主权缺口 |
|---|---|---|---|---|
| GitHub Copilot coding agent | SaaS + 自托管 runner | 异步 issue→PR；GitHub Actions 环境；2025-10 支持自托管 runner；2026-02 Enterprise AI Controls GA | Agent 控制平面、模型钉住、MCP allow/deny、自托管 runner | 控制面仍在 GitHub；自托管 runner 需关闭内置防火墙，网络隔离责任转移给企业 |
| GitHub Copilot Enterprise | SaaS | 组织策略、审计、内容排除、知识库 | 企业策略分层、审计事件 | 代码与元数据出境 |
| GitLab Duo Agent Platform | 自托管/ SaaS | 2026-01-15 GA；自托管 AI Gateway；自托管模型；SDLC 各阶段 Agent | 完全内网的 AI Gateway、自托管模型、与代码平台同栈 | 仅覆盖 GitLab 内的工作流；跨系统分发弱 |
| Sourcegraph Cody + Batch Changes | 自托管/ SaaS | 代码搜索与上下文；Batch Changes 多仓批量 PR；2026-07 Agentic Batch Changes 公测、2026-09 GA | 多仓 changeset、batch spec、dry run、状态跟踪 | 主要是「改代码」，不负责运行环境与凭据 |
| Augment Code | SaaS/企业部署 | 大上下文索引、Agent、企业级部署选项 | 代码库上下文引擎、企业部署 | 部署形态与离线能力需逐案确认 |
| Factory.ai | SaaS/企业 | Droids、软件工厂流水线、企业集成 | 「任务流水线」产品化、角色化 Agent | 云端为主 |
| Devin（Cognition） | SaaS/企业 VPC | 并行会话、自主执行、企业部署 | 会话式异步体验、并行 Agent、企业部署 | 核心仍依赖云端模型与控制面 |
| Amazon Q Developer | SaaS | IDE/CLI、代码转换（Java 升级）、Agent | 大规模代码转换工作流、与云资源集成 | AWS 绑定 |
| Tabnine | 自托管/离线 | 可离线部署、按许可代码训练、企业策略 | 完全离线、模型可选、企业许可治理 | 能力偏补全，Agent 化较弱 |
| Poolside | 企业/自托管 | 代码模型与平台，面向企业私有部署（公开资料有限） | 私有模型路线 | 生态与集成较少 |
| Qodo | 商业 + 自托管 | 代码 review、测试生成、CLI Agent | Review/测试专用 Agent、自托管执行 | 主要是单仓、单 PR 场景 |

**观察七：企业 Agent 平台的真正壁垒是「控制平面」，不是「模型」。**
GitHub 在 2026 年做的三件事很能说明问题：给 AI 一个独立管理员角色；
把所有 Agent 的 activity 汇总可见；用 `allowedMcpServers`/`deniedMcpServers`
做企业级 MCP 治理。这三件事与模型能力无关，却决定了企业敢不敢放开使用。
TidalAgent 的 mcp-gateway 已经做了「注册/白名单/工具哈希钉住/凭据代理」，
比 GitHub 的服务器级 allowlist 更细，但缺「Agent 清单 + 模型钉住 + 企业级 activity 视图」，
这三项应补进控制台与 apiserver。

**观察八：自托管 runner 是「数据主权」的必要条件，但不是充分条件。**
Copilot 支持自托管 runner 后，代码可以在企业内执行；但控制面、策略、计费仍在 GitHub，
且官方文档明确「内置防火墙与自托管 runner 不兼容，需关闭」。
GitLab Duo 的自托管 AI Gateway 更彻底：请求与响应都不出企业。
TidalAgent 应该以 GitLab 为对标，做到「模型网关、MCP 网关、调度器、审计全部内网」，
并把「无外部调用」作为可验证的部署验收项（网络策略 + 出口白名单 + 启动自检）。

**观察九：编码 Agent 的计费单位正在从「席位」转向「任务/用量」。**
Devin 的公开讨论常以「每个合并 PR 的模型成本」衡量；Copilot 的 Agent 会话消耗
Actions 月度额度；Domino 按 GPU 小时计费。TidalAgent 的「CPU·h + token」双计量
符合趋势，但需要把「任务」作为第一类计费对象，否则无法向员工解释「这一夜我花了多少」。

### 1.4 自托管/开源 Agent 平台（数据主权重点）

| 产品 | 类型 | 核心机制 | 可借鉴点 | 风险/局限 |
|---|---|---|---|---|
| OpenHands（原 OpenDevin） | 开源（MIT） | Agent Server 与 Sandbox Runtime 解耦；Runtime API；Docker/K8s/VM/Modal 后端；每会话一沙箱 | 运行时抽象、沙箱生命周期、企业部署架构 | docker-in-sandbox 等于给容器内 root，不适合不可信代码；自托管运维成本高 |
| Continue.dev | 开源 + Hub | CLI/IDE 插件；Hub 注册表（模型/规则/MCP）；可离线 | 「配置即注册表」、模型与规则复用、离线部署 | 检索显示其官网称已被 Cursor 收购（2026），产品路线存在不确定性，需持续跟踪 |
| Dify | 开源（Apache 2.0 变体） | 可视化工作流、RAG、插件、模型供应商 | 可视化编排、插件市场、多模型接入 | 面向应用搭建，不是任务队列；多租户隔离弱 |
| Coze Studio | 字节开源 | 可视化 Agent/工作流、插件、知识库 | 低代码 Agent 搭建、插件生态 | 开源版治理能力有限；企业集成需自建 |
| FastGPT | 开源 | RAG + 工作流、知识库、API | 中文 RAG 体验、API 化 | 偏问答应用，不是执行平台 |
| Bisheng | 开源 | RAG + 工作流 + 模型管理，国内企业场景 | 国产化适配、企业知识库 | 社区规模较小 |
| n8n | 开源（fair-code） | 1,100+ 集成、可视化流程、AI Agent 节点 | 连接器生态、自助集成、审批节点 | 许可证限制；企业治理（SSO/审计）需付费版 |
| Activepieces | 开源（MIT + 企业版） | 450+ 集成、可视化、AI 步骤 | 简单易用、MIT 核心 | 治理能力仍在补齐；集成数量少于 n8n |
| SWE-agent | 开源（Princeton） | Agent-Computer Interface（ACI）；SWE-ReX 沙箱执行 | ACI 设计（命令、编辑、搜索的专用接口）、沙箱执行协议 | 研究导向；生产治理缺失 |
| Aider | 开源 | CLI 结对编程、git 原生提交、repo map | git 原生工作流、变更即提交、上下文压缩 | 交互式，不是批量平台 |

**观察十：「开源」不等于「可运营」。**
Dify、n8n、Coze Studio 都能在几分钟内跑起来，但要达到企业可运营状态，
需要补 SSO、RBAC、审计、配额、多租户隔离、升级迁移——这些恰好是开源版最薄的部分。
TidalAgent 不应把「集成 Dify」当作能力，而应把 Dify 的**可视化编排体验**借到控制台，
把执行留给自己的 runner。

**观察十一：OpenHands 的「Agent Server / Runtime 分离」是最值得抄的架构。**
它的 Agent Server 可以部署在 K8s、VM、本地，Runtime 可以在同集群或另一个集群，
通过 Runtime API 解耦。TidalAgent 的 agent-runtime 目前与 Job 生命周期绑定，
建议抽出 `runtime` 接口（create/exec/upload/stop/snapshot），
为未来「沙箱预热池」「远程运行时」「Kata 备选」留出替换点。

**观察十二：Continue 的命运说明「开源 IDE 插件」不是一门独立生意。**
如果检索到的收购信息属实，那么独立的开源编码助手正在被平台方吸收。
这对 TidalAgent 的启示是：不要做 IDE 插件，做**平台**——IDE 只是接入层之一，
真正的价值在队列、凭据、分发与治理。

### 1.5 模型网关

| 产品 | 类型 | 核心机制 | 可借鉴点 | 局限 |
|---|---|---|---|---|
| LiteLLM | 开源 + 企业版 | 140+ 供应商统一 OpenAI 协议；virtual keys；budgets（含 per-model）；fallbacks/retries/load balancing；spend logs；企业版 SSO/SCIM/审计 | 虚拟密钥层级、多维预算、回退、成本日志 | 2026-03 issue #24770：模型别名不匹配可绕过预算；自托管需自己做高可用 |
| Portkey | 商业 + 开源网关 | 路由、guardrails、缓存、可观测、提示管理 | 路由策略、guardrails、可观测 | 企业功能付费；自托管版本功能有差异 |
| Helicone | 商业 + 开源自托管 | 代理式可观测、缓存、成本追踪、提示版本 | 请求级追踪、成本归因、缓存 | 主要是观测，不是治理 |
| Kong AI Gateway | 商业网关 | 在 API 网关内做 token 限流、语义缓存、PII 脱敏、提示防护 | token 级限流、语义缓存、与 API 治理同栈 | 重量级；需要既有 Kong 体系 |
| Cloudflare AI Gateway | 商业边缘 | 边缘缓存、限流、分析、统一计费 | 边缘缓存、统一账单、分析 | 云绑定；AI 特性多在付费层 |

**观察十三：模型网关的能力可以分成四层，TidalAgent 目前只做了第二层。**
第一层是「协议统一」（OpenAI 兼容），第二层是「流量治理」（限流、路由、计量），
第三层是「成本治理」（预算、配额、归因、缓存），第四层是「安全治理」（PII、提示注入、模型白名单）。
TidalAgent 的 model-gateway 已做第一、二层；第三层只有 token 计量，缺预算与缓存；
第四层几乎空白。建议按 B-21 至 B-25 补齐。

**观察十四：预算必须是「多维、可继承、不可绕过」的。**
LiteLLM 的预算维度包括：key 级、user 级、team 级、tag 级、per-model 级、时间窗（budget_duration）。
TidalAgent 至少需要：租户日预算、任务预算、模型白名单预算。
更关键的是**不可绕过**：预算检查必须在模型别名解析之后执行，
且不能允许 Agent 通过请求里的 `model` 字段切换到未受预算约束的部署。
issue #24770 就是反例：管理员通过模型管理把别名指向另一个 deployment，预算失效。

**观察十五：语义缓存对 Agent 场景是双刃剑。**
Kong 与 Cloudflare 都在推语义缓存，能显著降低重复 prompt 的成本。
但 Agent 请求往往携带租户代码与私有上下文，缓存键若不含租户/任务隔离维度，
会造成跨租户信息泄露。TidalAgent 若做缓存，必须「按租户命名空间 + 不缓存含代码的 prompt」，
或者只缓存系统提示与工具描述这类公共前缀。

### 1.6 凭据与即时访问

| 产品 | 类型 | 核心机制 | 可借鉴点 | 局限 |
|---|---|---|---|---|
| HashiCorp Vault | 开源 + 企业 | dynamic secrets（DB/云/SSH）、lease/TTL/续租/吊销、transit 加密、response wrapping、namespaces | 动态凭据生命周期、租约、加密即服务、响应封装 | 运维复杂；自身成为高价值目标；需 seals/HA |
| Teleport | 商业 + 开源 | 短时 X.509 证书、JIT access request、审批、会话录制、DB/K8s 访问 | JIT 申请与审批、短时证书、会话录制 | 偏基础设施访问，不管应用层凭据分发 |
| StrongDM | 商业 | 代理式访问、JIT、审计、无长期凭据 | 代理模式、统一审计 | 商业授权成本高 |
| CyberArk | 商业 PAM | 保险箱为核心；PSM 支持短时 SSH 证书 JIT | 保险箱治理、合规审计 | 重、传统；云原生集成弱 |
| OpenFGA | CNCF 开源 | Zanzibar 风格 ReBAC、关系图、模型 DSL | 关系授权（task-credential-repo） | 需维护关系数据一致性；不是策略引擎 |
| SpiceDB | 开源（Authzed） | Zanzibar ReBAC、一致性令牌 | 大规模关系授权、细粒度 | 与 OpenFGA 类似，选型二选一 |
| OPA / Gatekeeper | CNCF 开源 | Rego 策略即代码、K8s admission、decision logs、bundle 分发、opa test | ABAC 准入、策略单测、决策审计 | 策略语言学习曲线；性能需评估 |

**观察十六：动态凭据的核心不是「生成」，而是「生命周期」。**
Vault 的价值在于 lease：签发时确定 TTL，使用中可续租，到期自动吊销，
异常时可立即 revoke。TidalAgent 的 JIT scoped token 目前是「任务开始时签发、结束时吊销」，
缺「续租」（长任务会过期）、「异常吊销」（窗口外使用、跨 owner 使用）、
「批量吊销」（某用户所有任务）。这三项应在 distributor/vault 中显式建模。

**观察十七：JIT 的完整体验包含「申请-审批-授权-记录」四步。**
Teleport 的 access request 允许用户说明理由、指定时长，由审批人批准后自动签发短时证书，
全程录制。TidalAgent 的凭据注册目前是「用户授权同意」，这是静态同意；
对于敏感 repo（生产配置、财务系统），应增加「每次任务申请 + 审批 + 时限」的 JIT 流程。
这也是 B-27 的来源。

**观察十八：OPA 与 ReBAC 是互补关系，不是替代关系。**
OPA 回答「这个动作是否被策略允许」（如：窗口关闭时禁止提交、镜像必须在白名单内）；
OpenFGA/SpiceDB 回答「这个主体与这个对象是否有关系」（如：这个任务是否属于这个用户、
这个凭据是否绑定这个 repo）。TidalAgent 的 owner_uid fail-closed 本质是 ReBAC 的简化版，
当出现「团队共享租户」「代提交」「审计员只读」时，硬编码判断会迅速腐化，
应引入关系模型或至少把判断集中到一个授权服务。

### 1.7 开发者门户/目录

| 产品 | 类型 | 核心机制 | 可借鉴点 | 局限 |
|---|---|---|---|---|
| Backstage | CNCF 开源 | 软件目录（Component/System/API/Resource/Template）、scaffolder、TechDocs、插件生态 | 目录信息架构、模板参数 schema、dry run、owner 元数据 | 运维成本高；插件需 TypeScript/React；升级频繁 |
| Port | 商业 SaaS | 配置即数据（YAML/JSON）、自助操作、scorecards、无代码建模 | 自助操作与审批、scorecard、快速建模 | SaaS；数据出境；自托管选项有限 |

**观察十九：Backstage 的 catalog 模型可以直接映射到 TidalAgent 的领域对象。**
Template = 任务模板；Component = 任务处理器/连接器；System = 任务类型族；
Resource = 模型端点/凭据/队列；owner = 团队或用户。
一旦用这套模型组织控制台，「提交任务」就变成「从目录选模板 → 填参数 → 预览 → 提交」，
与 Backstage scaffolder 的体验一致，且天然支持「谁能用哪个模板」的权限。

**观察二十：不要自建 Backstage 插件运行时。**
Backstage 的代价在于「每个插件都是一个前端包 + 后端插件 + 配置」，
升级时经常破坏兼容。TidalAgent 的控制台是 React + AntD，
应借用其**信息架构与交互模式**（目录页、模板页、dry run 抽屉、owner 卡片），
而不是把 Backstage 嵌进来。

### 1.8 在离线混部

| 产品 | 归属 | 核心机制 | 可借鉴点 | 局限 |
|---|---|---|---|---|
| Koordinator | 阿里开源 | QoS 类别（LS/BE）、CPU Suppress、resctrl cache 隔离、BE 驱逐、精细化 CPU 编排 | CPU QoS、缓存隔离、BE 压制与驱逐 | 默认面向微服务；Agent 的突发模式需重新标定 |
| Katalyst | 字节（KubeWharf） | 四类 QoS（dedicated/shared/reclaimed/system）、内存 QoS、动态超卖、整机让路 | 整机让路、内存 QoS、超卖 | 与 K8s 版本耦合；策略需调参 |
| Crane | 腾讯开源 | QoS 保障、干扰检测、主动回避、成本优化 | 干扰检测算法、成本视角 | FinOps 导向；实时性一般 |
| Google Borg / Autopilot | 内部（论文） | Cell 架构、资源预估、自动垂直扩缩、优先级与抢占 | 资源预估、自动扩缩、cell 隔离 | 不可直接复用；论文细节有限 |
| Meta MAST | 内部（OSDI'24） | 跨地理分布数据中心的全局调度、减少碎片 | 全局调度范围、碎片管理 | 超大规模场景，TidalAgent 暂不需要 |
| Microsoft Singularity | 内部（论文） | 可预测调度、资源信封、检查点、延迟敏感 | 资源信封、检查点、SLO 感知 | 与 K8s 生态不同 |
| Uber Peloton | 开源 | 统一调度（Mesos + K8s）、混合负载、10K 节点级 | 统一资源视图、混合负载共池 | 项目活跃度下降；架构偏 Mesos |

**观察二十一：混部方案的「机制」可借，「参数」不可借。**
Koordinator 的 CPU Suppress 阈值、Katalyst 的 reclaim 比例、Crane 的干扰判定窗口，
都是为「在线服务 + 离线批处理」调过的。TidalAgent 的负载是「推理（延迟敏感）+
Agent（CPU 突发、IO 密集、可能挖矿）」，必须用自己的 SLO 数据重新标定。
可借的是「分级 QoS + 压制 + 驱逐 + 隔离」这套机制，以及「干扰检测看 PSI 而非利用率」的经验。

**观察二十二：整机让路是「紧急刹车」，不是常规调度。**
Katalyst 的整机让路能在秒级释放节点，但代价是所有 BE Pod 被驱逐。
TidalAgent 的两档让路设计（常态细粒度混部 + 红线整机让路）与业界一致，
关键是「红线判定」不能抖动，必须用滞回与多信号确认（已有设计）。

---

## 2. 横向能力对比矩阵

下表把 TidalAgent 的现状（依据架构简报与 Spec）与市场最佳实践逐项对齐。
「差距」列为：领先（TidalAgent 更细）、持平、部分（有骨架缺能力）、缺失。

| 能力域 | TidalAgent 现状 | 市场最佳实践 | 差距 | 建议动作 |
|---|---|---|---|---|
| 时间窗口调度 | 日历 + 节假日 + 手动开关 + 健康水位触发；Kueue HoldAndDrain | 无同类；仅 cron/保留期 | 领先 | 保持，补「窗口预测」与「用户可见的下一窗口」 |
| 万级公平队列 | PG SKIP LOCKED + 分层 DRF/EDF + 老化 + 回填 | Kueue/Volcano 队列公平（千级租户） | 领先（规模） | 补时间感知公平与公平性可视化 |
| 配额与借用 | 并发/CPU·h/token 上限 | Kueue cohort、Run:ai over-quota | 部分 | 增加保底、借用上限、回收策略 |
| 抢占与恢复 | 步骤级 checkpoint + 重新排队 | Temporal 事件重放、Singularity 检查点 | 部分 | 补事件日志与确定性恢复校验 |
| 任务依赖/DAG | 无显式 DAG，任务内处理器串行 | Argo/Flyte DAG、Temporal 工作流 | 缺失 | P1 引入轻量 DAG |
| 沙箱隔离 | gVisor 默认、Kata 备选、非 root、只读根 | OpenHands Runtime 抽象、Firecracker/E2B | 持平 | 抽 runtime 接口，建预热池 |
| 多租户 | namespace per employee + quota + netpol + RBAC | K8s 多租户、vCluster（成本高） | 领先 | 保持；补租户级网络流量可视化 |
| 凭据管理 | Vault/加密 PG、凭据不进沙箱、JIT scoped token | Vault dynamic secrets、Teleport JIT | 部分 | 租约化、审批、批量吊销 |
| 结果分发 | distributor 代理 git push/文件同步/webhook、owner 绑定 | Sourcegraph Batch Changes | 部分 | changeset 化、dry run、批量多仓 |
| 模型网关 | OpenAI 兼容、租户限流、token 计量、路由 | LiteLLM virtual keys/budgets/fallback | 部分 | 虚拟密钥、预算、回退、成本归因 |
| MCP/工具治理 | 注册、白名单、工具哈希钉住、凭据代理、审计 | GitHub MCP allow/deny、企业 Agent 清单 | 领先（工具级） | 补企业级 activity 视图与模型钉住 |
| 模板与目录 | 控制台表单 + 5 类处理器 | Backstage catalog/scaffolder | 缺失 | 建目录与模板 schema |
| 批量多仓变更 | 单任务单 repo 分发 | Sourcegraph Batch Changes | 缺失 | P0 末/P1 引入 changeset |
| 可观测与计费 | Prometheus/Loki/OTel、token/CPU 计费 | Helicone/Portkey 成本归因 | 部分 | 请求级归因到 task_id |
| 审计与合规 | 哈希链审计、全量操作记录 | Teleport 会话录制、Vault 审计设备 | 持平 | 补「可回放」与「异常自动吊销」 |
| 混部 QoS | Koordinator BE QoS + 两档让路 + PSI | Koordinator/Katalyst/Crane | 持平（场景更难） | 用自身数据标定阈值 |
| 部署形态 | Helm/Kustomize/compose、内网 | GitLab Duo 自托管 AI Gateway | 持平 | 补「无外部调用」验收与离线安装包 |
| 控制台与自助 | 任务列表/详情/大盘/产物 | Backstage/Port 自助操作 | 部分 | 目录、模板、审批、配额申请 |
| 多集群 | 单集群 1250 节点 | Armada/SkyPilot/MAST | 缺失 | P2 评估，不阻塞 P0 |
| 生态与扩展 | MCP 连接器、5 类处理器 | n8n 1,100+ 集成、Backstage 插件 | 部分 | 连接器市场（P2） |

矩阵读法：TidalAgent 在「时间窗口、万级公平、工具级治理」三项领先，
在「DAG、目录、批量变更、多集群」四项缺失，其余为部分。
领先项是差异化，缺失项是「用户会立刻感知的短板」，部分项是「能跑但不够优雅」。

---

## 3. 借鉴清单（32 条）

优先级定义：P0 = MVP 必须，缺失会导致核心场景不可用或不安全；
P1 = 3 个月内补齐，显著提升体验或治理；P2 = 6-12 个月，规模化或成本优化。
「模块」指 `platform/` 下的目标目录或服务。

| ID | 能力 | 来源工具 | 如何适配到 TidalAgent | 优先级 | 对应模块 |
|---|---|---|---|---|---|
| B-01 | 时间感知公平份额 | Run:ai v2.24 time-based fairshare | 在 DRF 权重中加入过去 7/30 天夜间用量因子，抑制长期占用；权重可配置、可解释 | P1 | `tidal/fairshare`、scheduler |
| B-02 | 配额借用上限 | Kueue cohort borrowingLimit/lendingLimit | 部门 Cohort + 租户 LocalQueue；保底 nominal、借用上限、跨队列回收；窗口内放宽、窗口外收紧 | P0 | scheduler、deploy/kueue |
| B-03 | 超额使用与可回收 | Run:ai over-quota | 夜间允许租户超配额运行；headroom 下降或窗口关闭时按 reclaim 策略回收（先低优先级、后超配额） | P0 | scheduler、watchdog |
| B-04 | 队列位置与 ETA | Kueue/Slurm/Peloton | 控制台与 API 返回排队位置、预计开始时间、预计完成时间；ETA 基于历史吞吐与当前 headroom | P0 | apiserver、console |
| B-05 | 准入 dry-run | Kueue、Backstage scaffolder | 提交前模拟：是否在窗口内、配额是否足够、预计等待多久、预计 token 成本；不创建 Job | P0 | apiserver、scheduler |
| B-06 | Gang 准入 | Volcano/KAI gang scheduling | 多步骤任务组（如「改代码 + 测试 + review」）整体准入，避免半启动占资源 | P1 | scheduler |
| B-07 | 抢占策略分级 | Kueue reclaimWithinCohort、Run:ai | 定义 lower/equal/higher 三档回收；同优先级不互抢；超配额任务优先被回收 | P0 | scheduler |
| B-08 | 拓扑与 NUMA 感知 | KAI Scheduler | CPU 密集 Agent 的 NUMA 绑定、同节点拓扑亲和；避免跨 NUMA 内存访问 | P2 | runner |
| B-09 | 多集群联邦队列 | Armada | 训练池/推理池/边缘池统一逻辑队列；按池容量与 SLO 分流 | P2 | scheduler |
| B-10 | Slurm 互通 | Slinky、SkyPilot | 把既有 Slurm 训练任务纳入统一视图；未来支持借用 Slurm 空闲节点 | P2 | scheduler |
| B-11 | CLI 作业队列与自动恢复 | SkyPilot | `tidal run/status/logs/cancel`；网络失败、节点故障自动重试并保留检查点 | P1 | CLI、apiserver、runner |
| B-12 | DAG 依赖与触发 | Argo Workflows、Flyte | 任务内步骤 DAG；上游产物触发下游；失败传播与 exit handler | P1 | `tidal/dag`、runner |
| B-13 | 强类型与版本化模板 | Flyte | 模板输入/输出 JSON Schema；版本不可变；任务记录固定引用版本 | P1 | apiserver/templates |
| B-14 | 事件日志与重放 | Temporal | 步骤级 append-only 事件日志；恢复时重放未完成步骤；活动级重试 | P0 | runner、`tidal/statemachine` |
| B-15 | 产物血缘 | Dagster | 产物-任务-凭据-模板的血缘图；支持「这个产物由谁、用什么凭据产生」 | P2 | console、billing |
| B-16 | 企业 Agent 控制平面 | GitHub Enterprise AI Controls | Agent/处理器清单、模型钉住、MCP 允许/拒绝列表、AI 管理员角色、activity 汇总 | P0 | mcpgateway、apiserver |
| B-17 | Agent 环境即代码 | Copilot setup steps、devcontainer | 模板声明 setup 脚本、依赖缓存、环境变量白名单；构建可复现 | P1 | agent-runtime |
| B-18 | 多仓批量变更 | Sourcegraph Batch Changes | distributor 支持一次分发到多 repo；每 repo 独立 changeset、独立重试、独立状态 | P0 | distributor |
| B-19 | 声明式变更集 spec | Batch Changes batch spec | `distribution.yaml` 声明目标 repo、分支策略、变更内容；先 preview 后 execute | P1 | distributor |
| B-20 | 自托管 AI 网关 | GitLab Duo self-hosted AI Gateway | model-gateway 完全内网；启动自检「无外部端点」；离线模型清单 | P0 | modelgateway、deploy |
| B-21 | 虚拟密钥层级 | LiteLLM virtual keys | 平台 key → 租户 key → 任务临时 key；绑定预算、模型白名单、速率、TTL | P0 | modelgateway |
| B-22 | 预算防绕过 | LiteLLM issue #24770 教训 | 预算校验在别名解析后、路由前；禁止请求指定未授权 deployment；预算变更审计 | P0 | modelgateway |
| B-23 | 多端点回退与熔断 | LiteLLM、Portkey | 推理端点健康检查、失败回退、冷却期、降级模型；回退事件计入 SLO | P0 | modelgateway、watchdog |
| B-24 | 租户隔离的语义缓存 | Kong AI Gateway、Cloudflare | 仅缓存系统提示/工具描述等公共前缀；缓存键含租户；含代码 prompt 不缓存 | P1 | modelgateway |
| B-25 | 请求级成本归因 | Helicone、Portkey | 每次调用记录 tenant_id/task_id/model/tokens/cost/latency；可聚合到日报 | P0 | modelgateway、billing |
| B-26 | 动态凭据租约 | Vault dynamic secrets | 凭据签发带 lease_id、TTL、可续租、可吊销；任务结束自动 revoke；异常即吊销 | P0 | distributor/vault |
| B-27 | JIT 申请与审批 | Teleport access request | 敏感 repo/环境需说明理由、指定时长、审批后签发；审批记录入审计 | P1 | distributor/vault、apiserver |
| B-28 | 会话录制与回放 | Teleport、StrongDM | 记录工具调用序列、分发操作、凭据使用；支持按 task_id 回放 | P1 | mcpgateway、audit |
| B-29 | 关系型授权 ReBAC | OpenFGA、SpiceDB | 建模 user-task-credential-repo 关系；替代散落的 owner 判断；支持团队共享与代提交 | P1 | apiserver/authz |
| B-30 | 策略即代码准入 | OPA/Gatekeeper | 提交策略（窗口、配额、镜像白名单、资源上限）+ Job 渲染策略（securityContext、runtimeClass、禁 hostPath）；策略单测进 CI | P0 | apiserver、runner |
| B-31 | 软件目录 | Backstage catalog | 模板/处理器/连接器/模型端点统一目录；owner、依赖、版本、健康状态 | P0 | console、apiserver |
| B-32 | 脚手架与参数校验 | Backstage scaffolder | 模板表单由 JSON Schema 驱动；dry run 展示将创建的 Job 与配额影响；生成即审计 | P0 | console、apiserver |

### 3.1 三条最高优先借鉴（如果只能做三件）

1. **B-18 多仓批量变更（Sourcegraph Batch Changes）**：TidalAgent 的 P0 场景是
   「一夜之间对几百个 repo 做依赖升级/测试补齐」，没有批量 changeset 就只是「单任务执行器」。
2. **B-21 + B-22 虚拟密钥与预算防绕过（LiteLLM）**：没有任务级预算，
   一个失控 Agent 可以在几小时内烧掉整月 token 配额；预算可绕过则等于没有预算。
3. **B-26 动态凭据租约（Vault dynamic secrets）**：几万任务夜间运行，
   凭据必须短时、可续、可吊销，否则一次泄露就是全量泄露。

### 3.2 按模块汇总

- **scheduler / fairshare**：B-01、B-02、B-03、B-06、B-07、B-09、B-10
- **runner / statemachine**：B-08、B-12、B-14、B-30
- **apiserver / authz**：B-04、B-05、B-13、B-16、B-29、B-31、B-32
- **modelgateway**：B-20、B-21、B-22、B-23、B-24、B-25
- **distributor / vault**：B-18、B-19、B-26、B-27、B-28
- **console**：B-04、B-15、B-31、B-32
- **agent-runtime**：B-17
- **CLI**：B-11

---

## 4. 重点专题深度拆解

### 4.1 Sourcegraph Batch Changes：从「单任务分发」到「多仓变更集」

**它解决什么问题。** 企业里最常见的批量工程不是「写一个新功能」，而是
「把同一个变更应用到几百个 repo」：升级依赖版本、替换废弃 API、补统一的安全头、
迁移 CI 配置。手动做，每个 repo 要 clone、改、提 PR、跟踪 review；用脚本做，
错误处理、权限、dry run、状态跟踪全要自己写。Batch Changes 把这件事产品化为
「batch spec（声明式）→ preview（dry run）→ execute（并行创建 changeset）→ track（状态看板）」。

**机制拆解。**
第一，**声明式 spec**：用户写 YAML，声明目标 repo 的搜索查询、要执行的步骤、
要创建的 changeset 模板（标题、描述、分支名、提交信息）。这让「变更意图」可版本化、可 review。
第二，**服务端执行**：不是本地脚本，而是由 Sourcegraph 服务端在隔离环境中对每个 repo 执行，
支持并行与限流。
第三，**changeset 作为一等对象**：每个 repo 产生一个 changeset，有独立状态
（pending/processing/open/merged/closed/error），可单独重试、单独关闭。
第四，**dry run/preview**：先展示「会改哪些文件、开哪些 PR」，再执行。
第五，**权限与安全**：使用用户自己的代码托管凭据，遵守分支保护，绝不 force-push；
冲突时回退为 MR。

**适配到 TidalAgent。** TidalAgent 的 distributor 目前是「任务完成后，把结果推到目标 repo」，
本质是单任务单目标。要支持「一个任务影响多 repo」，需要三步改造：

1. **数据模型**：新增 `distribution_plan`（一次分发计划）与 `changeset`（每个 repo 一个）。
   changeset 记录 repo、base_branch、head_branch、commit_sha、PR 号、状态、错误、重试次数。
   plan 记录 owner_uid、task_id、凭据引用、策略（是否自动合并、是否 draft）。
2. **执行模型**：plan 先进入 `preview` 状态，生成每个 repo 的 diff 摘要与冲突检测；
   用户确认后进入 `executing`，每个 changeset 独立执行、独立重试；
   全部结束进入 `delivered/partial/failed`。
3. **安全模型**：凭据仍由服务端代理，按 repo 最小权限签发；
   owner_uid 强绑定不变；禁止 force-push；分支保护冲突时回退为 MR 并通知。

**关键设计决策。**
- **幂等键**：`(plan_id, repo, base_branch, change_hash)`，重复执行不重复开 PR。
- **限流**：对代码托管 API 做令牌桶，按 repo 分组，避免触发二级限流。
- **部分成功**：一个 repo 失败不应回滚其他 repo；状态必须是 `partial`，
  并在控制台明确展示「哪些成功、哪些失败、失败原因」。
- **review 负担**：批量 PR 会产生大量 review 请求，应支持「按团队聚合通知」
  与「draft PR 优先」，避免淹没 reviewer。

**不照搬的部分。** Sourcegraph 的执行环境与代码搜索强绑定；TidalAgent 的执行发生在
自己的沙箱里，distributor 只负责「分发」不负责「计算」。因此 batch spec 的步骤
应简化为「产物映射规则」，而不是任意脚本。

### 4.2 LiteLLM：模型网关的「虚拟密钥 + 多维预算 + 回退」

**它解决什么问题。** 当一个组织有多个团队、多个模型端点、多个应用时，
「谁用了多少 token、花了多少钱、能不能用某个模型、端点挂了怎么办」会迅速失控。
LiteLLM 用一层 OpenAI 兼容代理，把这些问题收敛为「key 的配置」。

**机制拆解。**
- **Virtual Key**：不是真实供应商密钥，而是网关签发的令牌，携带
  `models`（允许的模型）、`max_budget`、`budget_duration`、`tpm/rpm`、`metadata`（team/user/tag）。
  真实密钥只存在网关侧。
- **预算维度**：key 级、user 级、team 级、tag 级、per-model 级；时间窗可为日/月；
  超预算返回 429 而不是继续扣费。
- **路由与回退**：一个 model 可映射多个 deployment（不同端点/区域/供应商），
  按权重、延迟、错误率路由；失败重试、冷却、fallback 到备用模型。
- **Spend Logs**：每次请求记录模型、token、成本、延迟、key、team，可聚合报表。
- **企业版**：SSO、SCIM、审计日志、团队管理员。

**已知坑（必须写进设计）。** issue #24770 报告：当请求里的「LiteLLM Model Name」
与实际 deployment 名不匹配时，预算限制可被绕过——管理员通过模型管理接口
把别名指向另一个 deployment，预算检查失效。根因是预算校验发生在别名解析之前，
或校验用的 key 与实际路由用的 model 不是同一个对象。

**适配到 TidalAgent。**
1. **三级 key**：平台根 key（仅运维）→ 租户 key（长期，绑定租户预算）→
   任务临时 key（TTL = 任务最大时长，绑定任务预算与模型白名单）。
   Agent 沙箱只拿到任务临时 key，且该 key 只能访问 model-gateway。
2. **预算对象**：`Budget(scope=tenant|task|model, period=day|month|task_lifetime, limit)`。
   任务预算在准入时预估、运行时扣减、超限时熔断（返回明确错误码，让 Agent 优雅退出）。
3. **防绕过**：请求中的 `model` 只作为「逻辑模型名」，网关先解析为 deployment，
   再用**解析后的 deployment** 校验预算与白名单；禁止请求直接指定 deployment；
   模型管理接口的变更写审计并触发预算重算。
4. **回退**：每个逻辑模型配置主/备 deployment；连续错误触发冷却；
   回退事件打点，进入 watchdog 的 SLO 视图（回退往往意味着推理端点异常）。
5. **成本归因**：每次调用带 `task_id`、`tenant_id`、`template_version`，
   写入计量表；日报按租户/模板/模型聚合。

**与 TidalAgent 现有设计的衔接。** 架构简报中 model-gateway 已有「限流/计量/路由」，
本借鉴不改变其位置，只把「租户限流」升级为「key + budget + fallback」三件套，
并明确「预算校验在路由前」这一实现约束。

### 4.3 Vault dynamic secrets + Teleport：JIT 凭据的完整生命周期

**它解决什么问题。** 静态凭据（长期 token、共享密码）一旦泄露，攻击者拥有无限时间。
动态凭据把「凭据」变成「租约」：按需签发、短 TTL、可续租、可吊销，
泄露窗口从「数月」收敛到「分钟」。

**机制拆解（Vault）。**
- **Secrets Engine**：数据库引擎为每次请求创建独立 DB 用户；云引擎签发临时 STS；
  SSH 引擎签发短时证书。
- **Lease**：每次签发返回 `lease_id` 与 `lease_duration`；客户端可续租；
  到期由 Vault 自动吊销；也可主动 `revoke` 或 `revoke-prefix` 批量吊销。
- **Response Wrapping**：把敏感响应包在一个一次性 token 里，避免明文经过不可信通道。
- **Transit**：加密即服务，密钥不离开 Vault。
- **审计设备**：所有读写、签发、吊销都有审计日志。

**机制拆解（Teleport）。**
- **短时证书**：用户登录后获得分钟级证书，而不是长期 SSH key。
- **Access Request**：用户申请访问某资源，说明理由与时长，审批通过后自动授权。
- **Session Recording**：SSH/K8s/DB 会话全程录制，可回放。
- **JIT by default**：没有「永久授权」，只有「本次会话授权」。

**适配到 TidalAgent。**
1. **凭据租约表**：`credential_lease(lease_id, credential_id, task_id, owner_uid,
   issued_at, ttl, renew_count, revoked_at, revoke_reason)`。
   签发时写，续租时更新，吊销时置位。
2. **三种吊销触发**：任务结束（正常）、任务被取消/失败（异常）、
   检测到窗口外使用或跨 owner 使用（安全）。第三种必须自动，不依赖人工。
3. **续租策略**：长任务（>2h）在 TTL 过半时自动续租，续租需重新校验
   `task.owner_uid == credential.owner_uid` 且任务仍在运行；续租失败则任务失败并告警。
4. **审批流**：敏感凭据（生产 repo、财务系统）注册时标记 `requires_approval`；
   每次任务使用需走 access request，审批人可为 tenant-admin；审批记录入哈希链审计。
5. **会话录制**：mcp-gateway 记录工具调用序列（工具名、参数哈希、返回摘要、耗时），
   与 distributor 的分发操作合并为「任务执行回放」，支持按 task_id 查询。

**与现有设计的差距。** 架构简报的 N-001 已明确「信封加密 + JIT scoped token +
owner_uid fail-closed + 分发状态机」，这是很好的骨架。缺的是：
租约化（续租/到期/批量吊销）、审批流、会话录制。这三项分别对应 B-26、B-27、B-28。

### 4.4 Backstage：控制台的「目录 + 模板 + 预览」

**它解决什么问题。** 当平台能力变多（多种任务类型、多个连接器、多个模型端点、多个环境），
用户不知道「有什么、该用哪个、怎么填参数」；平台团队也不知道「谁在用、依赖什么」。
Backstage 用「软件目录 + 脚手架」把这些问题变成「可浏览、可搜索、可自助」。

**机制拆解。**
- **Catalog Entity**：Component（服务/组件）、System（系统）、API、Resource（数据库/队列）、
  Template（脚手架模板）、User、Group。每个实体有 owner、生命周期、依赖关系、链接。
- **Scaffolder**：Template 定义参数 schema（JSON Schema）、步骤（fetch/build/publish）、
  输出；执行前可 dry run；执行后生成实体并注册到目录。
- **TechDocs**：文档即代码，随实体展示。
- **插件生态**：前端插件 + 后端插件，扩展页面与 API。

**适配到 TidalAgent。**
1. **目录对象映射**：Template = 任务模板（code_dev/code_eval/review/doc/data 及其变体）；
   Component = 任务处理器/连接器；Resource = 模型端点/凭据/队列；
   System = 任务类型族；owner = 团队。
2. **模板页**：展示模板说明、适用场景、预计耗时、资源需求、所需凭据、版本历史、
   最近使用者和成功率。
3. **脚手架式提交**：选模板 → 填参数（JSON Schema 驱动，前端自动生成表单）→
   dry run（展示将创建的 Job、配额影响、预计排队时间、预计 token 成本）→ 提交。
4. **版本与兼容**：模板版本不可变；新版本发布时标注 breaking change；
   历史任务固定引用旧版本。

**不照搬的部分。** Backstage 的插件运行时、TechDocs 构建链、实体关系数据库
都会带来额外运维负担。TidalAgent 只需借用「实体模型 + 参数 schema + dry run」三个概念，
用现有 React/AntD 实现即可。

### 4.5 OpenHands：沙箱运行时的「解耦」与「多后端」

**它解决什么问题。** Agent 执行需要三件事：一个能跑命令的环境、一个能读写文件的 workspace、
一个能控制生命周期的运行时。把这三件事与「Agent 逻辑」耦合，会导致无法替换后端、
无法预热、无法在故障时迁移。

**机制拆解。**
- **Agent Server**：承载 Agent 循环（推理、工具调用、上下文管理），可部署在 K8s/VM/本地。
- **Runtime/Sandbox**：承载命令执行与文件系统；通过 Runtime API 与 Agent Server 通信；
  支持 Docker、K8s、VM、Modal 等后端；每个会话一个沙箱。
- **Runtime API**：create/exec/read/write/upload/download/stop，语义稳定，后端可替换。
- **隔离选项**：Docker（共享内核）、VM（强隔离）、K8s（编排）、GitHub Actions（CI 环境）；
  企业版支持 docker-in-sandbox（便利但风险高）。

**适配到 TidalAgent。**
1. **抽象 runtime 接口**：`create(task_id, image, resources) / exec(cmd) / put_file / get_file /
   snapshot() / stop()`；当前 gVisor Job 是一个实现，未来 Kata、远程运行时是其他实现。
2. **预热池**：夜间批量任务启动时，沙箱创建（拉镜像、挂载 workspace）是主要延迟；
   维护一个小规模预热池（如 5% 并发），任务到达时直接绑定，可显著降低启动延迟。
3. **workspace 生命周期**：任务开始挂载空卷 → 执行中写 workspace → 结束上传产物 →
   清理；检查点快照单独存储，不复用 workspace。
4. **不开放 docker-in-sandbox**：TidalAgent 执行的是不可信 AI 生成代码，
   容器内再给 Docker 等于给 root，与 gVisor 的隔离目标冲突。

**与现有设计的衔接。** 架构简报已选 gVisor 为默认、Kata 备选，且 agent-runtime
有「领任务→执行→检查点→上报→产物上传」协议。本借鉴是把「Job 即运行时」
升级为「runtime 接口 + Job 实现」，为预热池与多后端留出空间。

### 4.6 Run:ai + Kueue：公平配额的「执行」与「可视化」

**它解决什么问题。** 配额制度只有在「用户看得见、等得明白、抢得公平」时才被接受。
Run:ai 的配额仪表盘展示每个团队的 nominal/used/borrowed、超额使用、抢占事件；
Kueue 用 ClusterQueue/Cohort 把这些策略落到 K8s。

**机制拆解。**
- **Run:ai**：quota 定义保底；over-quota 允许空闲时超额；fairshare 按权重分配；
  time-based fairshare（v2.24）把历史用量纳入；抢占事件可追溯。
- **Kueue**：ClusterQueue 定义资源与队列；LocalQueue 供 namespace 使用；
  Cohort 让队列共享资源；`borrowingLimit`/`lendingLimit` 控制借还与上限；
  `stopPolicy: HoldAndDrain` 暂停准入并排水；`reclaimWithinCohort` 回收借出资源。

**适配到 TidalAgent。**
1. **配额页**：每个租户展示「保底 / 当前使用 / 借入 / 借出 / 今日已用 CPU·h / token」；
   每个部门展示聚合视图；平台管理员展示全局面。
2. **公平性页**：展示 DRF 份额、等待时长分布、老化生效情况、被抢占任务列表；
   让「为什么我的任务还没跑」有可解释的答案。
3. **窗口联动**：窗口开启/关闭、headroom 当前值、预计下次开启时间，
   与队列深度放在同一屏，避免用户在多页之间跳转。
4. **执行策略**：窗口关闭用 `HoldAndDrain`；租户超配额用 `reclaimWithinCohort`；
   推理红线用 PriorityClass 抢占 + 平台 checkpoint。

**注意。** Kueue 的公平是「配额公平」，不是「员工公平」；员工级公平仍由
tidal-scheduler 的 DRF/EDF 负责。两层公平必须明确边界，否则会出现
「Kueue 认为公平、用户认为不公平」的认知冲突。

### 4.7 OPA：把「准入规则」从代码里拿出来

**它解决什么问题。** 平台规则会越来越多：窗口关闭禁止提交、镜像必须来自内部仓库、
资源不得超过上限、必须使用 gVisor、禁止 hostPath、MCP 工具必须在白名单、
敏感凭据需要审批。把这些规则硬编码在 apiserver/runner 里，会导致
「改一条规则发一次版」，且无法审计「当时为什么拒绝」。

**机制拆解。**
- **Rego 策略**：声明式描述「输入满足什么条件时允许/拒绝」。
- **Admission Control**：Gatekeeper 以 ValidatingAdmissionPolicy 形式拦截 K8s 资源创建。
- **Decision Logs**：每次决策记录输入、结果、策略版本，可审计。
- **Bundle**：策略以 bundle 分发，支持版本与灰度。
- **opa test**：策略可单测，进 CI。

**适配到 TidalAgent。**
1. **提交时策略**（apiserver 调用 OPA）：
   `allow if window_open and quota_available and image_in_allowlist and resources_within_limit`。
2. **渲染时策略**（runner 调用 OPA 或 Gatekeeper）：
   `deny if hostPath or privileged or runtimeClass != gvisor or missing_seccomp`。
3. **工具调用策略**（mcp-gateway）：`allow if tool_hash_matches_pinned and server_in_allowlist
   and credential_scope_sufficient`。
4. **策略单测**：每条策略配 table-driven 测试，覆盖允许/拒绝/边界；
   策略变更走 PR + CI，不直接改生产。
5. **决策审计**：拒绝时返回「哪条策略、哪个条件」，并写入审计；
   避免用户只看到「403」。

**与 ReBAC 的分工。** OPA 管「动作是否允许」，ReBAC 管「对象是否属于你」。
例如「窗口关闭时禁止提交」是 OPA；「这个任务能否使用这个凭据」是 ReBAC。
两者都需要的场景：先用 ReBAC 确认关系，再用 OPA 确认策略。

### 4.8 Argo/Flyte：DAG 的「最小可用」设计

**它解决什么问题。** 一个 Agent 任务往往不是单步：clone → 分析 → 改代码 → 跑测试 →
review → 分发。每步可能失败、可能被抢占、可能产生产物给下一步。
没有 DAG，用户只能把逻辑塞进一个巨大的脚本，失败后从头再来。

**机制拆解。**
- **Argo**：DAG 任务、步骤依赖、artifact 传递、retryStrategy、exit handler、
  workflow template、CronWorkflow、map-reduce。
- **Flyte**：强类型任务、版本化、map task、缓存、动态分支。

**适配到 TidalAgent（最小可用）。**
1. **任务内 DAG**：在任务定义中增加 `steps: [{id, handler, depends_on, inputs, outputs,
   retry, timeout}]`；runner 按拓扑序执行；每步完成写事件日志与产物引用。
2. **失败语义**：步骤失败 → 按 retry 策略重试 → 仍失败则任务失败；
   `on_failure` 步骤用于清理与通知；`on_exit` 始终执行（产物回收、审计）。
3. **产物传递**：步骤输出写对象存储，下一步按引用读取；不把大文件塞进事件日志。
4. **抢占恢复**：从事件日志找到最后一个成功步骤，重放其后步骤；
   若步骤非幂等，要求 handler 声明 `idempotent: true`，否则从步骤起点重跑。
5. **DAG 级准入**：gang 语义（B-06）要求整组资源可满足才启动，避免「第一步跑完、
   第二步没资源」的悬挂。

**不引入 Argo CRD 的理由。** TidalAgent 的执行单元已经是 K8s Job，
再引入 Workflow CRD 会增加一套控制器、一套 UI、一套 RBAC，且与 Kueue 的
Workload 对象产生语义重叠。轻量 DAG 在 runner 内实现，复杂度可控。

---

## 5. TidalAgent 的差异化定位

### 5.1 市场空白矩阵

| 维度 | 市场现状 | TidalAgent | 空白程度 |
|---|---|---|---|
| 调度维度 | 空间配额（Run:ai/Kueue）、队列（SkyPilot/Armada）、cron（Airflow） | 时间窗口 + 推理 SLO 反馈 + 可抢占批处理 | 高：无产品把三者作为一等公民 |
| 租户粒度 | 团队/项目/namespace（Run:ai、Kueue） | 员工级（10,000+）队列与配额 | 高：现有平台假设租户数在百级 |
| 任务规模 | 千级并发（多数平台） | 万级并发、万级排队 | 高：需要 PG 队列 + 分层公平 + 密度上限 |
| 凭据模型 | 平台持有服务凭据（CI）、用户持有个人 token（IDE） | 用户托管凭据 + 服务端代理 + JIT + owner 绑定 | 高：没有产品为「批量任务」设计个人凭据分发 |
| 结果分发 | 单 PR（Copilot/GitLab）、单仓（CI） | 多仓 changeset + 文件同步 + webhook | 中高：Sourcegraph 覆盖多仓，但不覆盖运行与凭据 |
| 数据主权 | SaaS 为主（Copilot/Devin）；自托管为辅（GitLab/Tabnine） | 全内网：调度、网关、凭据、审计、模型 | 中：GitLab 接近，但不做跨系统批量任务 |
| 成本叙事 | 席位/ token/ GPU 小时 | 闲置 CPU 增量成本（名义 1%） | 高：把「浪费」变成「产能」的叙事稀缺 |
| 工具治理 | 服务器级 allowlist（GitHub 2026-08） | 工具哈希钉住 + 凭据代理 + 每任务白名单 | 中高：细一层，但需持续跟进 |

### 5.2 定位陈述

**一句话**：TidalAgent 是「把夜间闲置算力变成员工生产力」的潮汐 Agent 调度平台，
以时间窗口为调度维度、以员工为租户粒度、以凭据代理为安全边界。

**三段式**：
- **对员工**：白天提交，晚上跑完，早上看结果；不用抢 GPU、不用配环境、不用管凭据。
- **对平台团队**：不替换现有 ML 平台与调度器，在其上叠加时间维度；
  用 Kueue 做准入、Koordinator 做混部、gVisor 做隔离，风险可控、可回滚。
- **对安全与合规**：代码、模型、凭据、审计全部内网；凭据不进沙箱；
  每次使用可追溯、可吊销；owner 强绑定，杜绝跨用户错乱。

### 5.3 护城河与可复制性

**可复制部分**：Kueue/Koordinator/gVisor/LiteLLM/Backstage 都是开源的，
任何有平台团队的 company 都能搭出「形似」的系统。因此「用了什么组件」不是护城河。

**难复制部分**：
1. **调参数据**：headroom 阈值、TP8 节点阈值、BE QoS 压制参数、每节点密度上限，
   需要用自身推理负载标定数月；抄架构抄不走参数。
2. **公平性口碑**：员工是否信任「排队是公平的」，取决于 ETA 准确性、抢占解释、
   申诉机制；这是产品与运营的结合，不是代码。
3. **凭据集成深度**：接入了多少内部系统（Git、制品库、工单、IM、数据平台）、
   每个系统的权限模型差异、异常处理经验；这是时间堆出来的。
4. **组织流程**：窗口制度、积分激励、审批链、灰度推广；技术之外的组织资产。

**风险**：GitHub/GitLab 若推出「企业级批量 Agent 队列 + 自托管凭据代理」，
会从上方挤压；Run:ai 开源后若补齐 CPU 批处理与员工级队列，会从下方挤压。
TidalAgent 的应对是「深挖时间维度 + 内部系统集成」，而不是拼模型能力。

### 5.4 边界：不做什么

- **不做 IDE 插件**：Continue 的命运说明独立插件难独立；IDE 只作为 MCP 接入方。
- **不做通用 workflow SaaS**：不与 n8n/Dify 竞争「可视化搭建」；只做「批量 Agent 任务」。
- **不做 GPU 切分/MIG**：与 Run:ai/KAI/Volcano 的红海保持距离；纯 CPU 路线是差异化。
- **不做模型训练平台**：与现有 ML 平台互补，不替代。
- **不做代码托管**：与 GitLab/GitHub 集成，不自建。
- **不做通用审批系统**：只做与任务/凭据相关的审批，其他交给内部 OA。

---

## 6. 采纳路线

| 阶段 | 借鉴项 | 交付物 | 验收指标 |
|---|---|---|---|
| P0（MVP，本会话） | B-02、B-03、B-04、B-05、B-07、B-14、B-16、B-18、B-20、B-21、B-22、B-23、B-25、B-26、B-30、B-31、B-32 | 配额借用与回收；ETA；dry-run；抢占分级；事件日志；Agent 控制平面；多仓 changeset；自托管网关；虚拟密钥与预算；回退；成本归因；凭据租约；OPA 准入；目录与模板 | 万级压测 p95 <10s；预算超限 100% 拦截；凭据到期 100% 吊销；批量分发部分成功可追踪 |
| P1（3 个月） | B-01、B-06、B-11、B-12、B-13、B-17、B-19、B-24、B-27、B-28、B-29 | 时间感知公平；gang；CLI；DAG；版本化模板；环境即代码；声明式 changeset；租户隔离缓存；JIT 审批；会话回放；ReBAC | 公平性投诉下降；DAG 任务成功率 ≥95%；审批平均时长 <30min；回放覆盖 100% 分发 |
| P2（6-12 个月） | B-08、B-09、B-10、B-15 | 拓扑感知；多集群；Slurm 互通；产物血缘 | 多池调度；碎片率下降；训练任务统一视图 |

**排序理由**：P0 选的是「缺失会导致场景不可用或不安全」的项——
没有预算会被烧穿、没有租约会被泄露、没有多仓分发就只是单任务执行器、
没有 dry-run 用户不敢提交。P1 选的是「体验与治理」项。
P2 选的是「规模化」项，当前 1250 节点单集群还不需要多集群联邦。

---

## 7. 风险与反模式

| 风险 | 表现 | 缓解 |
|---|---|---|
| 预算绕过 | 请求指定别名/部署，绕过预算（LiteLLM #24770） | 预算校验在别名解析后；禁止直接指定 deployment；模型管理变更审计 |
| 凭据长期化 | JIT token 变成事实上的长期 token | 强制 TTL；续租需重新校验；到期自动吊销；异常即吊销 |
| 批量 PR 风暴 | 一次分发产生数百 PR，review 崩溃 | draft 优先；按团队聚合通知；分批执行；dry-run 预演 |
| DAG 过度设计 | 引入 Argo CRD，与 Kueue 语义重叠 | 轻量 DAG 在 runner 内实现；不引入第二套控制器 |
| 门户运维成本 | 引入 Backstage，升级破坏兼容 | 只借信息架构，不引入插件运行时 |
| 公平性不可解释 | 用户不知道为何被抢占 | 配额页 + 公平性页 + 抢占原因 + 申诉入口 |
| 混部参数照搬 | 直接用 Koordinator 默认值，推理 SLO 击穿 | 用自身 PSI/TPOT 数据标定；渐进放量；红线滞回 |
| Kueue 配置陷阱 | 同 cohort 两个 weight=0 队列导致无限抢占（issue #6774） | 队列权重下限 >0；升级前跑回归；监控抢占循环 |
| 沙箱逃逸 | docker-in-sandbox、privileged、hostPath | OPA 渲染策略强制 gVisor/非 root/只读根/禁 hostPath |
| 语义缓存泄露 | 缓存键不含租户，跨租户命中 | 缓存键含租户；含代码 prompt 不缓存 |
| 多集群过早 | 单集群未跑满就上联邦，复杂度爆炸 | P2 再评估；先做单集群容量与碎片优化 |
| 开源依赖风险 | Continue 被收购、Run:ai 治理变化 | 关键路径自研或双实现；锁定版本；关注社区治理 |

**反模式清单（明确不做）**：
1. 用 Kafka 替换 PG 队列——峰值 1.7 任务/秒，过度设计。
2. 用 vCluster 做员工级隔离——控制面成本 ~3 万 vCPU，不可行。
3. 用 GPU util 做容量判断——误导性指标，必须用队列深度/TTFT/TPOT/KV。
4. 用 HPA 追潮汐——冷启动 5-15 分钟，追不上。
5. 把凭据注入沙箱——一次逃逸全量泄露。
6. 用 force-push 解决分发冲突——必须回退 MR。
7. 用加权平均合成 headroom——短板决定，必须 min()。

---

## 8. 参考来源

**调度与配额**
- Kueue ClusterQueue 文档：https://kueue.sigs.k8s.io/docs/concepts/cluster_queue/
- Kueue 公平分享与 cohort：https://kubernetes.recipes/recipes/ai/kueue-job-queuing-kubernetes/
- Kueue weight=0 抢占循环 issue：https://github.com/kubernetes-sigs/kueue/issues/6774
- Kueue vs Volcano vs KAI（2026）：https://kubernetes.ae/kueue-vs-volcano-vs-kai-scheduler/
- Volcano 与 Kueue 分工：https://blog.lo0.es/en/posts/volcano-kueue-gang-scheduling-gpu-quotas-kubernetes/
- Volcano vGPU 与 gang：https://volcano.sh/docs/keyfeatures/gpuvirtualization/
- Volcano v1.15 发布（gang 粒度抢占）：https://zhuanlan.zhihu.com/p/2046234617250852927
- Run:ai time-based fairshare：https://developer.nvidia.com/blog/ensuring-balanced-gpu-allocation-in-kubernetes-clusters-with-time-based-fairshare/
- Run:ai 开源与 KAI：https://explainx.ai/blog/nvidia-run-ai-open-source-kai-scheduler-dsx-ai-factory-2026
- Run:ai over-quota：https://docs.nvidia.com/run-ai/self-hosted/documentation/resources/videos/over-quota-gpu-usage-with-fairness-and-preemption
- SkyPilot 文档：https://docs.skypilot.ai/
- SkyPilot 多 Slurm 集群：https://skypilot.ai/blog/multi-slurm
- Armada：https://armadaproject.io/
- Slurm CUG 2026 路线图（Slinky）：https://slurm.schedmd.com/MISC26/Slurm_CUG_2026.pdf
- Slinky 介绍：https://rafay.co/ai-and-cloud-native-blog/project-slinky-bringing-slurm-scheduling-to-kubernetes
- 阿里云 PAI：https://www.aliyun.com/product/pai
- PAI 功能发布记录（quota 调度引擎）：https://help.aliyun.com/zh/pai/product-overview/feature-release-notes
- 华为 ModelArts：https://support.huaweicloud.com/modelarts/index.html
- Domino vs Determined（2026）：https://www.rfp.wiki/artificial-intelligence/data-science-machine-learning-platforms/domino-data-lab/determined-ai

**工作流编排**
- Flyte vs Argo：https://pipekit.io/blog/flyte-vs-argo-workflows
- 2026 工作流工具：https://breyta.ai/blog/best-workflow-orchestration-tools-2026
- 持久化执行引擎对比（2026）：https://upstash.com/blog/durable-workflow-engines-compared-every-major-option-in-2026
- Step Functions + Bedrock AgentCore：https://aws.amazon.com/blogs/compute/validating-multi-agent-decisions-with-step-functions-and-bedrock-agentcore/
- Step Functions 局限：https://www.diagrid.io/faq/durable-execution/where-do-aws-step-functions-fall-short-for-ai-agent-orchestration
- ML 工作流对比（2026）：https://mlai.qa/blog/prefect-vs-metaflow-vs-flyte-vs-airflow-mlops-2026/
- 编排 2026：https://iceberglakehouse.com/posts/orchestration-in-2026/

**企业编码 Agent**
- Sourcegraph Batch Changes 文档：https://sourcegraph.com/docs/batch-changes
- Agentic Batch Changes 公测：https://www.businesswire.com/news/home/20260701185004/en/Sourcegraph-Launches-Agentic-Batch-Changes-in-Public-Beta-Bringing-AI-Powered-Large-Scale-Code-Change-to-Enterprise-Engineering-Teams
- Batch Changes GA changelog：https://sourcegraph.com/changelog/2026-09-14
- Copilot 自托管 runner：https://github.blog/changelog/2025-10-28-copilot-coding-agent-now-supports-self-hosted-runners/
- Copilot 环境定制（防火墙不兼容）：https://docs.github.com/copilot/how-tos/use-copilot-agents/coding-agent/customize-the-agent-environment
- GitHub Enterprise AI Controls GA：https://github.blog/changelog/2026-02-26-enterprise-ai-controls-agent-control-plane-now-generally-available/
- GitLab Duo 自托管模型：https://docs.gitlab.com/administration/gitlab_duo_self_hosted/
- GitLab Duo Agent Platform GA：https://ir.gitlab.com/news/news-details/2026/GitLab-Announces-the-General-Availability-of-GitLab-Duo-Agent-Platform/default.aspx
- Devin：https://devin.ai/
- Qodo：https://www.qodo.ai/
- Augment vs Qodo：https://www.augmentcode.com/tools/augment-code-vs-qodo-which-ai-handles-enterprise-scale

**自托管/开源 Agent 平台**
- OpenHands 企业架构：https://docs.openhands.dev/enterprise/architecture
- OpenHands Agent Server：https://docs.openhands.dev/sdk/guides/agent-server/overview
- OpenHands docker-in-sandbox：https://docs.openhands.dev/enterprise/docker-in-sandbox
- Continue：https://continue.dev/
- Continue 指南：https://betterstack.com/community/guides/ai/continue-dev-ai/
- 开源编码 Agent 对比：https://www.openhands.dev/blog/open-source-ai-coding-agents
- 开源 Agent 平台对比（2026）：https://jimmysong.io/blog/open-source-ai-agent-workflow-comparison/
- 开源 Agent 平台（2026）：https://agenta.ai/blog/best-open-source-ai-agent-platforms
- n8n vs Activepieces：https://n8nlab.io/blog/n8n-vs-activepieces-self-hosted-automation-comparison
- SWE-agent ACI：https://swe-agent.com/0.7/background/
- SWE-ReX：https://github.com/SWE-agent/swe-rex

**模型网关**
- LiteLLM 虚拟密钥：https://docs.litellm.ai/docs/proxy/virtual_keys
- LiteLLM 预算与限流：https://docs.litellm.ai/docs/proxy/users
- LiteLLM 预算绕过 issue：https://github.com/BerriAI/litellm/issues/24770
- LiteLLM 文档：https://docs.litellm.ai/
- Kong AI Gateway：https://developer.konghq.com/ai-gateway/
- Cloudflare AI Gateway：https://www.cloudflare.com/products/ai-gateway/
- AI 网关对比（2026）：https://www.braintrust.dev/articles/ai-gateway-comparison-2026

**凭据与授权**
- Vault 动态数据库凭据：https://developer.hashicorp.com/vault/tutorials/db-credentials/database-secrets
- 短时凭据的必要性：https://www.hashicorp.com/zh/blog/why-we-need-short-lived-credentials-and-how-to-adopt-them
- 密钥管理最佳实践（2026）：https://www.jumpserver.com/blog/secret-management-best-practices-2026
- 数据库凭据管理器对比（2026）：https://www.bytebase.com/blog/best-secrets-manager-for-database-credentials/
- Teleport vs CyberArk：https://goteleport.com/compare/cyberark-alternative/
- Teleport vs StrongDM（2026）：https://www.spotsaas.com/blog/teleport-vs-strongdm
- OPA vs OpenFGA vs Cedar（2026）：https://www.permit.io/blog/policy-engine-showdown-opa-vs-openfga-vs-cedar
- ReBAC 与策略即代码：https://iamroadmap.com/article/rebac-and-policy-as-code-fine-grained-authorization-with-openfga-cedar-opa

**门户与混部**
- Backstage：https://backstage.io/
- Backstage vs Port：https://northflank.com/blog/backstage-vs-port
- Koordinator CPU QoS：https://koordinator.sh/docs/user-manuals/cpu-qos
- Koordinator 细粒度 CPU：https://koordinator.sh/docs/best-practices/fine-grained-cpu-orchestration
- Katalyst 混部：https://gokatalyst.io/docs/getting-started/colocation-quick-start/
- Crane QoS：https://gocrane.io/docs/tutorials/colocation-with-enhanced-qos/using-qos-ensurance/
- C-Koordinator 论文：https://arxiv.org/html/2507.18005v1
- Alibaba ACK 混部：https://www.alibabacloud.com/help/en/ack/ack-managed-and-ack-dedicated/user-guide/overview-of-the-colocation-of-different-types-of-workloads/
- MAST 论文：https://www.usenix.org/system/files/osdi24-choudhury.pdf
- Uber Peloton：https://www.uber.com/us/en/blog/resource-scheduler-cluster-management-peloton/
- GPU 调度 2026：https://www.spheron.network/blog/kubernetes-gpu-orchestration-2026/
- K8s AI 基础设施 2026：https://www.cloudoptimo.com/blog/kubernetes-ai-infrastructure-in-2026-gpu-scheduling-and-production-realities/

---

## 附录 A：与既有调研的关系

- 与 `01-ai-vendor-agent-platforms.md` 的关系：01 章聚焦「厂商 Agent 范式」，
  本章聚焦「可借鉴的产品机制」与「数据主权缺口」，不重复厂商叙事。
- 与 `02-k8s-gpu-scheduling.md` 的关系：02 章已回答「Kueue vs Volcano」的选型，
  本章补充「Run:ai/KAI/YuniKorn/Armada/Slurm」的对照与配额 UI 借鉴。
- 与 `04-agent-isolation-multitenancy.md` 的关系：04 章聚焦隔离机制，
  本章补充「Vault/Teleport/OpenFGA/OPA」的凭据与授权生命周期。
- 与 `05-mcp-queueing-scheduling.md` 的关系：05 章聚焦队列理论，
  本章补充「市场产品如何把队列变成可解释的 UI」。
- 与 `06-observability-colocation-cases.md` 的关系：06 章聚焦混部案例，
  本章补充「Koordinator/Katalyst/Crane 的机制差异与参数不可照搬」。

## 附录 B：检索可信度说明

- 标注「2026」的发布时间以检索结果为准，未逐一打开原文核对；
  涉及产品路线图（如 Run:ai 开源治理、Continue 被收购）的结论，
  建议在立项前二次确认。
- 标注「内部知识」的条目（字节 MLP、Borg/Autopilot、Singularity、Poolside 细节）
  来自公开论文与行业常识，未在本次检索中找到 2026 年更新，使用时请以厂商文档为准。
- 所有对比表中的「局限」均为基于机制的推断，不代表产品实际缺陷；
  选型时应结合自身场景做 POC。