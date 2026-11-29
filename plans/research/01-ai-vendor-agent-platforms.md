# 第一章 主流 AI 厂商的异步/批量 Agent 平台处理方式

> 交付物：TidalAgent 深度调研报告 第一章
> 版本：v1.0 ｜ 日期：2026-11-22 ｜ 作者：深度调研员
> 对齐基准：`plans/specs/00-architecture-brief.md` v1.0
> 研究问题：在「万卡 H800 集群的夜间/周末闲置 CPU」上跑万级员工 Agent 任务，主流厂商已经踩过哪些坑、形成了哪些可复用的工程范式？

---

## 0. 摘要与方法论

### 0.1 一句话结论

2025–2026 年间，主流厂商在异步 Agent 平台上已经形成了一次明显的**架构收敛**：把「大脑（模型与推理循环）」「会话（可重放的事件日志）」「双手（一次性沙箱）」三者解耦，用**会话标识**做路由与隔离，用**步骤级持久化**做长任务恢复，用**秒级资源计量 + Token 计量**做双轨计费。TidalAgent 的「控制面 / 数据面 / Kueue 准入 / gVisor 沙箱 / 检查点恢复」设计与这一收敛方向一致，但在**队列语义、跨窗口续跑、企业内部多租户强隔离、MCP 治理**四个点上，公开产品反而留出了空白，正是 TidalAgent 的差异化空间。

### 0.2 调研范围与取证方式

覆盖 18 个对象，分为四组：

| 组别 | 对象 |
|---|---|
| 模型厂商原生 Agent | OpenAI Codex、Anthropic Claude Code / Agent SDK / Managed Agents、Google Jules、Google Vertex AI Agent Engine |
| 云与平台厂商 | Microsoft Copilot Studio / Foundry Agent Service、AWS Bedrock AgentCore、GitHub Copilot coding agent / Agent HQ |
| 垂直 Agent 产品 | Cursor Cloud Agents、Devin / Cognition、Replit Agent、Factory.ai |
| 国内厂商 | 字节 Trae / Coze、阿里 Qoder（原通义灵码）、腾讯 CodeBuddy、百度 Comate、智谱 AutoGLM、月之暗面 Kimi、DeepSeek 生态 |

取证以官方文档、官方博客与工程博客为主，第三方评测仅用于交叉验证价格与限额。**标注约定**：正文中凡属「官方文档明确写出」的内容直接陈述；凡属第三方转述、或厂商未公开内部实现而只能从外部行为反推的，使用「据公开资料推测」「外部可观测行为是」等措辞；凡属作者基于行业经验的判断，标注「（研判）」。所有价格与限额均为 2026 年 11 月快照，厂商调整频繁，落地前需复核。

### 0.3 六维分析框架

对每一家统一按六个维度拆解，并在每节末尾给出「对 TidalAgent 的启示」：

1. **产品形态**：用户从哪里提交任务（IDE / Web / CLI / Issue / API / IM）。
2. **任务提交与排队**：提交后发生了什么，是否有显式队列、并发上限、优先级、准入控制。
3. **沙箱与隔离**：容器 / microVM / OS 级沙箱，会话与租户边界，凭据如何隔离。
4. **调度与并发模型**：长任务如何保活、如何并行扇出、如何恢复。
5. **计费与计量**：按 Token、按 ACU、按 vCPU·秒、按消息数，还是混合。
6. **私有化启示**：这套设计搬到「企业内部自建、跑在自己集群上」时，哪些能直接抄、哪些必须改。

---

## 1. OpenAI Codex：把「容器 + 仓库预加载」做成默认产品形态

### 1.1 产品形态

Codex 在 2025 年 5 月以「云端软件工程 Agent」形态发布，入口是 ChatGPT 侧边栏：输入需求点「Code」，或点「Ask」问代码库问题。随后扩展到 CLI、IDE 扩展、桌面 App、GitHub 集成与 SDK。到 2026 年，OpenAI 又把 Codex 的执行骨架（harness）产品化为 **Agents API**，对外提供「托管编排 + 长会话」能力，说明其内部已经把「Agent 循环」与「模型调用」分层。

### 1.2 任务提交与排队

公开文档没有描述内部队列实现，但外部可观测行为很清晰：

- 每个任务在**独立容器**中执行，容器预先加载代码仓库、依赖与初始化脚本；
- 任务**并行扇出**，官方建议把工作拆成多个窄范围任务分派给多个 Agent，而不是让一个 Agent 做长链；
- 单任务典型耗时 1–30 分钟，可实时观看进度；
- 早期不支持任务中途 Steering（干预），后续版本才补上「运行中追加指令」。

这是一套**「提交即排队、排队即调度、调度即起容器」**的隐式队列：用户看不到排队位置，只看到「已接受 / 运行中 / 完成」。并发上限被包装成套餐额度（Plus/Pro/Business/Enterprise 的用量上限与可加购额度），而不是暴露成队列长度。

### 1.3 沙箱与隔离

Codex 是「双沙箱」设计，值得 TidalAgent 特别注意：

- **云端任务**：每任务一个隔离容器，默认**关闭外网**，只能访问仓库代码与预装依赖；后续版本允许用户显式授予网络访问，并把「环境准备阶段」与「Agent 执行阶段」的网络策略分开配置。
- **本地 CLI**：macOS 用 Seatbelt（sandbox-exec），Linux 用 Landlock + seccomp，默认开启，通过 `codex sandbox seatbelt` / `codex sandbox landlock` 暴露调试入口。

这背后的判断是：**「执行环境」不是一个可信边界，而是需要按阶段收紧的策略集合**。环境准备要装依赖，必须放网络；Agent 执行阶段跑的是模型生成的代码，必须断网。TidalAgent 目前是「Pod 级 NetworkPolicy 默认拒绝」，粒度比 Codex 粗——Pod 生命周期内网络策略不变，无法区分「装依赖」与「跑生成代码」。

### 1.4 调度与并发

Codex 的并发模型是「**无状态扇出**」：没有跨任务共享的长生命周期 Worker，每个任务自带环境、自带仓库快照、跑完即销毁。好处是隔离干净、扩缩容简单；代价是**冷启动昂贵**（拉仓库、装依赖），所以它用「环境缓存 / 预加载」来摊销。检查点能力弱：任务失败通常整任务重跑，而不是从中间步骤续跑——这与它「单任务 1–30 分钟、短任务为主」的定位匹配。

### 1.5 计费与计量

三层并行：ChatGPT 订阅额度（按任务/信用点折算）、Business/Enterprise 的**信用点（credits）**、API 按 Token 计费（含缓存折扣）。典型企业估算为每开发者每月 100–200 美元量级，波动极大。值得注意的是，OpenAI 把「任务」与「Token」两套计量并存：用户看到的是「我能跑多少任务」，财务看到的是「Token 花了多少」。

### 1.6 对 TidalAgent 的启示

1. **抄「双阶段网络策略」**：把 Agent Pod 拆成 init 阶段（可访问内部制品库/包源）与 run 阶段（仅 model-gateway / mcp-gateway / 对象存储），用 initContainer + 运行时不改 NetworkPolicy 的方式实现，或直接两个 Pod 交接工作区。
2. **抄「窄任务扇出」的产品引导**：控制台模板应鼓励「一个任务一个明确交付物」，而不是让员工提交「帮我把这个系统重构一遍」。任务粒度直接决定检查点成本与抢占损失。
3. **不要抄「隐式队列」**：Codex 不需要暴露队列，因为它没有潮汐窗口；TidalAgent 必须暴露「排队位置 + 预计开始时间 + 预计完成窗口」，否则员工无法判断该不该现在提交。
4. **慎抄「环境缓存」**：Codex 的预加载容器是为「同一仓库高频复用」优化；TidalAgent 租户多、仓库散，缓存命中率会低，优先做「基础镜像分层 + 依赖代理」而非整容器快照。

---

## 2. Anthropic：把「会话日志 / Harness / 沙箱」显式解耦

### 2.1 三条产品线

Anthropic 在 Agent 基础设施上是目前**分层最清晰**的一家：

| 层 | 产品 | 运行位置 | 适用 |
|---|---|---|---|
| 库 | Claude Agent SDK（原 Claude Code SDK，2025 年底更名） | 你自己的进程内 | 想完全自控编排 |
| 本地/云端会话 | Claude Code（终端 / IDE / 桌面 / Web） | 本地或 Anthropic 托管 VM | 开发者日常 |
| 托管服务 | Claude Managed Agents（2026-04 发布） | Anthropic 托管，沙箱可自托管 | 生产级长任务 |

### 2.2 任务提交与排队

Claude Code on the web 的模型是「**会话即任务**」：从浏览器、手机、桌面或终端发起，`--cloud` / `--teleport` 在本地与云之间迁移会话；云端会话跑在 Anthropic 管理的 VM 上，克隆 GitHub 仓库，支持环境变量、setup 脚本、网络访问级别与环境缓存。没有公开的队列，但有明确的**会话生命周期**与并发配额。

### 2.3 沙箱与隔离（本章最有价值的部分）

Anthropic 在《Scaling Managed Agents: Decoupling the brain from the hands》中把架构讲得最透，可直接作为 TidalAgent 的参考模型：

- **三件套**：`session`（只追加事件日志）、`harness`（调用模型、路由工具调用的循环）、`sandbox`（执行环境）。三者接口稳定、实现可替换。
- **沙箱是「一次性双手」**：统一抽象为 `execute(name, input) -> string`；容器死了对模型而言只是一次失败的 tool call，可以用 `provision({resources})` 重建。**懒惰供给（lazy provisioning）**只在真正需要执行时才创建沙箱，官方称首 Token 延迟中位数降低约 60%、p95 降低 90% 以上，并且不再要求客户把 VPC 网络对等打通。
- **会话是「日志」不是「快照」**：写入 `emitEvent(id, event)`，读取 `getEvents()` 按索引区间取；大脑可以从任意位置继续读、回退到某一刻之前、或重读后再行动。持久化不依赖快照，而依赖日志：崩溃后新 harness 用 `wake(sessionId)` + `getSession(id)` 从最新事件继续。
- **凭据隔离**：Git Token 在初始化时注入并嵌进 remote，其他密钥进 vault；执行模型生成代码的沙箱**看不到 Token**。MCP 调用走代理，代理把「会话级短时 Token」换成真实凭据，harness 永不接触明文。

Claude Code 本地侧的沙箱则是 OS 级：macOS Seatbelt、Linux bubblewrap，且官方明确说明——**内置文件工具、MCP Server、Hooks 仍然直接跑在宿主机上，不在沙箱内**。这是一个非常重要的「反面教材」：沙箱只覆盖 Bash 工具，不覆盖整个 Agent 进程。

### 2.4 调度与并发

Managed Agents 的横向扩展方式是「**加无状态 harness 进程，按需挂手**」：一个大脑可以驱动多个执行环境，手也可以在多个大脑之间转移。这实际上把「调度」退化成了「按需 provision + 事件日志路由」，非常适合突发并发，但**没有队列优先级与公平性概念**——它假设调用方自己能控流。

### 2.5 计费与计量

按 Token 计费（输入/输出/缓存读写分档），Managed Agents 另收沙箱运行时长。官方文章未披露计量细节，但产品页把「模型用量」与「沙箱时长」分列，说明是**双轨计量**。

### 2.6 对 TidalAgent 的启示

1. **直接采用「事件日志 + 可丢弃沙箱」作为检查点原语**。TidalAgent 现在的检查点协议是「状态快照→对象存储」，粒度粗、序列化成本高。建议改为：每个工具调用/模型调用发一条事件（append-only，写 PG 或对象存储的 segment），工作区用增量快照；恢复时重放事件到最后一个已确认步骤，再从快照恢复文件系统。这比「整状态 pickle」更稳、更可审计。
2. **沙箱要能被「重建」而不是「修复」**。Agent Pod 异常时不要原地重启容器，而是新起 Pod + 挂回工作区 PVC/对象存储前缀，语义上等价于 `provision` + `wake`。
3. **凭据绝不进沙箱**。TidalAgent 已有 Vault + 短时令牌，但需补一条：MCP 调用必须经 mcp-gateway 做 Token 交换，Pod 内只持有「会话级、任务级、短 TTL」的令牌，且该令牌只能访问本任务的对象存储前缀。
4. **警惕「只沙箱化 Bash」的陷阱**。TidalAgent 的 agent-runtime 是自研进程，若把工具执行放在进程内，gVisor 保护的是整个 Pod 而非单个工具；这是优势，但要求 runtime 自身不接受任意插件加载，否则等于把不可信代码放进可信进程。

---

## 3. Google：Jules 面向「异步体验」，Vertex 面向「托管运行时」

### 3.1 Jules：异步编码 Agent 的产品范式

Jules 的定位就是「异步」：把 GitHub 仓库克隆进**安全的 Google Cloud VM**，先写计划（plan），再执行多文件修改，最后**自验证**（跑测试/构建），产出 diff 或 PR。用户可以关掉页面，回来再看结果；2025 年 10 月补上 Jules Tools CLI 与 Jules API，使其可被脚本化调度。公开资料还提到其内部是**多 Agent 协作**（规划、执行、验证分工），但未披露调度细节。

Jules 对 TidalAgent 最有参考价值的是**「计划先行 + 自验证」的任务协议**：任务开始时先产出结构化 plan（可被人审阅/修改），执行后必须跑验证命令，验证不通过不算完成。这把「Agent 说做完了」变成了「有证据的完成」。

### 3.2 Vertex AI Agent Engine：把 Session 与 Memory 做成托管服务

Vertex AI Agent Engine（2025–2026 年间大部分能力归入「Gemini Enterprise Agent Platform」品牌）提供：

- **托管 Runtime**：支持 ADK、LangGraph、LangChain、LlamaIndex、AG2、自定义代码与 A2A 部署；自带 Cloud Trace / Logging / 指标告警；支持双向流式、IAM Agent Identity、Private Service Connect。
- **Sessions**：存「用户与 Agent 的单次交互」，可用 IAM Conditions 限制访问。
- **Memory Bank**：从会话中提取长期偏好与事实，跨会话复用；记忆生成依赖生成式模型，处理发生在模型端点所在区域。
- **Code Execution**：在「安全、隔离、托管」的沙箱里跑代码。
- **企业安全矩阵**：VPC-SC、CMEK、数据驻留、HIPAA、Access Transparency 按服务逐项支持，CMEK 在 Runtime 上仅支持单区域端点。

这是一套**「会话与记忆和运行时解耦」**的设计：Agent 可以部署在 Agent Engine，也可以部署在 Cloud Run / GKE，但仍使用托管的 Sessions 与 Memory。对 TidalAgent 的启发是「会话存储应当是独立服务，而不是 Runner 的内部状态」。

### 3.3 对 TidalAgent 的启示

1. **任务协议加「plan + verify」两阶段**：plan 落库、可审阅、可复用为模板；verify 命令由任务模板声明（如 `pytest`、`npm test`、schema 校验），Runner 只认退出码与报告，不认 Agent 自述。
2. **Session 服务独立**：TidalAgent 可把「任务会话事件流」抽成独立模块（apiserver 内的 session service 或独立服务），Runner 无状态化，便于抢占后换节点恢复。
3. **Memory 要分租户、可删除**：若未来做「员工 Agent 记忆」，必须按 tenant + user 分区，支持按任务删除（合规要求），不能像 Vertex 那样默认跨会话沉淀。

---

## 4. Microsoft：低代码与 pro-code 双轨，Hosted Agents 的「每会话 VM 隔离」值得抄

### 4.1 产品分工

- **Copilot Studio**：Power Platform 上的低代码 Agent 构建器，靠主题（topics）、知识源、连接器、生成式编排；面向业务人员，天然继承 Power Platform 的 DLP、连接器治理与环境（Environment）隔离。计量以 **Copilot Credits（消息/能力）** 为主。
- **Foundry Agent Service**（原 Azure AI Foundry Agent Service）：pro-code 路线，三种 Agent：
  - **Prompt Agent**：只配置指令、模型、工具，Foundry 托管运行，零代码零容器；
  - **Hosted Agent**：自带容器或 zip（支持 Agent Framework、LangGraph、OpenAI Agents SDK、Anthropic Agent SDK、Copilot SDK），Foundry 提供托管端点、自动扩缩、专属 Entra 身份、**会话级状态持久化**；
  - **Ephemeral Agent**：直接调 Responses API，Agent 定义在调用方代码里，不在 Foundry 落资源。

### 4.2 值得逐条拆的四个设计

1. **Toolboxes（工具箱）**：把 web search、file search、code interpreter、MCP Server、自定义函数「策展一次」，暴露为**一个受管的 MCP 兼容端点**，统一认证、治理、版本化；更新工具只改一处，不用重连每个 Agent。这是目前对「企业 MCP 治理」最完整的产品化答案。
2. **Agent Identity**：每个 Agent 可有独立 Entra 身份，支持托管身份、OAuth On-Behalf-Of 透传，能安全访问外部 MCP Server。
3. **每会话 VM 隔离 + BYO VNet**：Hosted Agent 支持「每个会话跑在 VM 隔离的沙箱中，并接入客户自己的 VNet」，这是把「多租户隔离」和「客户网络合规」同时满足的少见实现。
4. **成本模型透明拆分**：Prompt Agent = 按调用推理 + 工具用量；Hosted Agent = 推理 + 工具 + **容器计算**。三类成本分开列，避免「Agent 账单黑箱」。

### 4.3 对 TidalAgent 的启示

1. **Toolboxes 模式可直接映射为 mcp-gateway 的「工具集（Toolset）」概念**：按业务域（Git/制品库/工单/文档/数据）策展工具集，租户订阅工具集而非逐个工具；工具集版本化，任务固定版本，避免「工具漂移导致任务不可复现」。
2. **「每会话 VM 隔离」是 TidalAgent 的升级路径**：MVP 用 gVisor Pod 合理；对高风险租户（执行外部用户提交的代码）应提供 Kata/microVM 的 RuntimeClass 选项，并在租户级声明「隔离等级」。
3. **成本三拆**：TidalAgent 计费报表应固定拆成「Token 成本 / CPU·h 成本 / 存储与出口成本」，否则无法向财务解释「为什么夜间跑任务还要花钱」。
4. **Entra OBO 的等价物**：企业内部应支持「员工身份透传」到 MCP 工具（谁提交的任务，工具侧看到谁），而不是统一用平台服务账号，这对审计与最小权限至关重要。

---

## 5. AWS Bedrock AgentCore：microVM 会话模型的工程细节最完整

### 5.1 核心模型：Session = 一个 microVM

AgentCore Runtime 的隔离单位不是「进程」也不是「容器」，而是**每个会话一个专属 microVM**，拥有独立计算、内存、文件系统；会话结束后 microVM 终止并清理内存，防止跨会话污染。这解决了 Agent 负载的三个特殊问题：有状态推理、特权工具操作、非确定性行为下的确定性安全边界。

关键生命周期参数（官方文档）：

| 参数 | 默认 | 说明 |
|---|---|---|
| 空闲超时 `idleRuntimeSessionTimeout` | 15 分钟 | 无请求、无后台任务即停 |
| 单次计算最长寿命 | 8 小时（microVM）/ 14 天（Instances 计算类型） | 到期后 microVM 终止，下次调用重建 |
| 会话有效期 | 直到 Runtime ARN 被删除 | 会话 ID 可长期复用，计算可反复重建 |
| 会话存储 | 可选持久目录 | 跨 stop/resume 保留文件系统 |
| 并发冲突 | HTTP 409 `RetryableConflictException` | 会话创建/销毁窗口内的第二次操作，需短指数退避 |
| 会话钉扎（V2） | 默认开启 | 会话绑定创建者身份，他人复用同一 session ID 被拒 |

### 5.2 三个可直接借鉴的机制

1. **Session Pinning**：V2 平台版本把 session 绑定到 JWT 的 `sub`（或 SigV4 的 `X-Amzn-Bedrock-AgentCore-Runtime-User-Id`），换用户/换认证方式即 `AccessDeniedException`。这防的是「猜中/复用 session ID 横向越权」。
2. **Session Context Keys**：给每个会话的执行角色凭据注入两个 IAM 条件键 `aws:AgentCoreRuntimeSourceSid` 与 `aws:AgentCoreRuntimeSourceArn`，于是**一条角色策略**就能把每个会话限制到自己的 S3 前缀，不需要每会话建角色。文档还特别提醒：SDK client 要在 handler 内创建，否则会在快照前加载凭据而拿不到 context key——这是「快照恢复 + 凭据注入」的经典坑。
3. **协议级会话头**：MCP 用 `Mcp-Session-Id`，HTTP/A2A/AG-UI 用 `X-Amzn-Bedrock-AgentCore-Runtime-Session-Id`，靠会话头把请求路由到同一 microVM，保证粘性、避免冷启动。

### 5.3 计费

按秒计费的消费模型：Runtime 约 **$0.0895/vCPU·h + $0.00945/GB·h**（第三方广泛引用），CPU 只在真正消耗周期时计费（I/O 等待不计），内存按峰值分配持续计费；Gateway 约 $0.005/千次调用；Memory 按 GB·h。官方页面另有 $0.1276/vCPU·h（消费价）与 $0.0997（承诺基线）等档位，说明存在「按需 vs 承诺」双价。

### 5.4 对 TidalAgent 的启示

1. **「会话可长期存在、计算可反复重建、存储可选持久」三段式，正是潮汐场景需要的语义**。TidalAgent 应把「任务」与「Pod」解耦：任务有稳定 ID 与事件流，Pod 只是某一轮执行的载体；窗口关闭时 Pod 被回收，任务仍在 `QUEUED/CHECKPOINTED`，下个窗口重建 Pod 继续。
2. **409 RetryableConflict 的语义要学**：TidalAgent 的 Runner 在「抢占 + 重建」时会出现短暂的状态竞争，API 应显式返回可重试冲突（而非 500），客户端按指数退避重试。
3. **Session Context Key 的等价实现**：给每个任务签发「绑定 task_id + tenant_id 的短期凭据」（如 STS 风格或 Vault 动态凭据），对象存储策略按前缀放行，避免每任务建 IAM 主体。
4. **计费口径**：内部计费若采用「CPU·h」，应明确「是否计 I/O 等待」「是否按峰值内存」，否则租户之间会打架。建议照 AgentCore：CPU 按实际使用秒、内存按峰值分配，并在报表中单列。

---

## 6. GitHub：把「Issue 即任务」做成企业内最容易复制的入口

### 6.1 Copilot coding agent 的边界设计

- **入口**：把 Issue 指派给 Copilot，或在对话/PR/安全告警中触发；也支持按计划（schedule）与仓库事件自动触发。
- **环境**：跑在 **GitHub Actions 临时环境**里，可跑仓库自己的构建、测试、Lint；环境可按仓库定制（JDK、工具链等）。
- **硬约束**：Actions 会话**限定单仓库、单分支、单 PR、59 分钟上限，且不可延长**；会话默认只读，仓库/组织策略、Rulesets、分支保护均可拦截其开 PR；内容排除（content exclusion）与防火墙允许列表生效。
- **计量**：Actions 分钟数与 AI credits 分开记账；云端沙箱与 Actions 共享月度额度。
- **私有化**：2025 年 10 月起支持 **self-hosted runners**，让企业在自己基础设施上跑 Agent 工作负载，同时保留临时环境模型（云沙箱不支持自托管 runner）。

### 6.2 Agent HQ：多厂商 Agent 的「任务控制台」

2025 年 10 月 GitHub 发布 Agent HQ，定位是「任意 Agent、任意工作方式」的任务控制台：在 VS Code / GitHub.com / Mobile 上分派任务给 Copilot 或第三方 Agent（Anthropic、OpenAI、Google 等），并行跟踪进度；治理上，第三方 Agent 只能访问 Copilot 已启用的仓库，可整体禁用第三方云 Agent。

这实际上是**「Agent 编排层」的产品化**：不让某一家模型绑定工作流，而是把「任务分派、进度、权限、审计」收到平台侧。对 TidalAgent 的启示很直接——平台的价值不在模型，而在「任务控制面 + 治理」。

### 6.3 对 TidalAgent 的启示

1. **「59 分钟硬上限」是极简的 SLA 手段**：TidalAgent 不必照抄分钟数，但应给每类任务模板设「单次执行上限」，超时强制 checkpoint 并重新排队，防止长任务霸占夜间窗口。
2. **「单仓库/单分支/单 PR」的收敛约束**：对应到企业内部，应约束「一个任务一个工作区、一个产物分支」，避免多任务并发写同一 PVC 导致互相污染。
3. **self-hosted runner 是私有化标杆**：TidalAgent 本身就是「self-hosted」形态，优势是可以把 Runner 与 Kueue 配额、潮汐窗口、SLO 门禁结合，做出 GitHub 做不到的「按时段准入」。
4. **Agent HQ 的启示**：控制台应预留「多 Runtime / 多模型 / 多 Agent 框架」的抽象，任务模板不绑定具体模型，模型由 model-gateway 按租户策略路由。

---

## 7. Cursor Cloud Agents：开发环境即代码（Environment as Code）

### 7.1 关键设计

- **环境定义**：仓库内 `.cursor/environment.json` 或 Dockerfile 描述克隆、依赖安装、启动命令、密钥、网络；支持保存快照与「Builds」预构建（官方称启动快 3 倍，构建失败不覆盖上一个好版本）。
- **提交入口极多**：iOS、Web 面板、桌面端（选 Cloud）、Slack、GitHub/Bitbucket 的 `@cursor` 评论、Linear、API；管理员先接好源代码托管，用户需有读写权限。
- **并发**：官方明确「想并行多少个就并行多少个」，Agent 可跨多个仓库工作并在每个仓库开 PR。
- **隔离**：独立云 VM；可加密钥、限制出站域名、接私有网络（如 Tailscale）、把工具跑在自托管机器上。
- **MCP**：团队配置的 MCP Server 支持 HTTP/stdio + OAuth；内置 Cloud MCP 暴露运行诊断（transcript、事件、setup 日志）。
- **计费**：按所选模型的 API 价格计费（旧版请求制计划另有 Max Mode 附加费），首次使用需设消费上限；Cloud Agents 需 Premium+/Teams/Enterprise 等付费计划。
- **交接**：Agent 在独立分支工作、推回、交付「可合并 PR + 产物（截图/视频/日志）」；人可接管远程桌面测试，再交回 Agent。

### 7.2 对 TidalAgent 的启示

1. **「环境即代码」应成为任务模板的一部分**：TidalAgent 的任务模板不只是「镜像 + 命令」，而应是「仓库 + 环境定义 + 验证命令 + 产物声明」四件套；环境定义随仓库版本化，保证可复现。
2. **Builds 的「失败不覆盖上一个好版本」是检查点思想的环境版**：基础镜像/依赖层构建失败时保留上一版可用环境，任务不应因环境构建失败而整体失败，应回退到 last-known-good。
3. **消费上限（spend limit）必须在首次提交时强制**：万级任务场景下，没有硬预算上限的 token 计量等于没有计量。TidalAgent 应在租户 + 任务两级设「token 预算」，超限暂停而非直接失败（可申请追加）。
4. **产物要「自带证据」**：PR/交付物应附截图、日志、测试报告；TidalAgent 的产物回收应统一为「产物清单 + 证据包」，而不是散落文件。

---

## 8. Devin / Cognition：ACU 计量是「结果导向计费」的极端样本

### 8.1 产品与计量

Devin 是「自主软件工程师」形态：独立 VM 沙箱（shell、编辑器、浏览器），可并行多个会话，人在 Slack/Web 中给目标，Devin 自行规划与执行。其最著名的创新是 **ACU（Agent Compute Unit）** 计量：1 ACU 约等于 15 分钟工作量，早期 Core 按 $2.25/ACU、Teams $500/月含约 250 ACU；2026 年 4 月后改为 Free / Pro $20 / Max $200 的订阅结构，并推出按 PR 计价的 Devin Review（单 PR 约 $0.25–0.75）。

ACU 的本质是**把「模型 token + 沙箱时长 + 工具调用」打包成一个用户可理解的复合单位**，让非技术采购能估算成本。代价是透明度低：用户不知道钱花在 token 还是沙箱。

### 8.2 对 TidalAgent 的启示

1. **对外可以用「任务点 / 工时券」包装，对内必须保留原始计量**。TidalAgent 面向员工，用「CPU·h + token」双子集可能过于工程化；可展示「本任务预计消耗 X 任务点」，但底层账本必须记录 token 明细、CPU 秒、存储，否则无法做容量规划与成本归因。
2. **Review 类任务适合「按件计价」**：代码 Review、文档检查这类短任务，按「每次 Review」计价更合理，也更适合夜间批量跑。
3. **不要用 ACU 做调度单位**：ACU 是计费单位，不是资源单位；调度必须回到 vCPU/内存/并发数，否则 DRF 无法计算主导资源。

---

## 9. Replit Agent：durable execution 做到「步骤级」的最佳工程样本

### 9.1 架构要点

Replit 在 2025–2026 年重建了 Agent 沙箱（microVM 基础设施），并把编排迁移到 **Restate** 做持久化执行。公开案例给出的细节非常具体：

- **Virtual Object 建模**：Agent 与 Session 是持久、可寻址、有状态实体，天然处理并发；UI 通过持久消息原语「启动 / 干预 / 停止」运行。
- **Durable Coroutine**：并行分支在同一进程内跑，不 fan-out 成独立调度的 activity。
- **步骤级持久化**：每个 durable step 通过双向 HTTP/2 流发事件，运行时追加到分布式日志并复制到 follower 后才 ACK；开销毫秒级，因此**每轮可做上千次内联检查点**（模型调用、guardrail、工具、状态更新各算一步）。
- **取消传播**：取消自动传播到嵌套 subagent，同时允许清理资源。
- **人类审批挂起**：运行可挂起等待审批，数月后恢复。
- **规模**：替换 Temporal，约 6 周构建测试 + 2–3 周灰度；数十个 Restate cell 跨区域/可用区跑在 K8s 上，BYOC 在 Replit 自己的云账号；促销峰值接近 **25,000 durable actions/s/cell**。

### 9.2 对 TidalAgent 的启示

1. **检查点粒度应是「步骤」而不是「任务」**。TidalAgent 现有「状态快照→对象存储」是任务级，抢占一次损失整段工作。应改为「每个 tool call / model call 完成即落一条事件」，工作区按需增量快照；恢复点 = 最后一条已确认事件。
2. **不需要引入 Temporal/Restate 全套**：TidalAgent 已有 PG + Redis，可用「事件表 + 幂等键 + 租约（lease）」实现轻量 durable execution；关键是**每个副作用操作有幂等键**，重放不会重复扣款/重复写文件。
3. **取消要能传播到子 Agent**：TidalAgent 的 code_dev 任务可能有子任务（跑测试、跑 Lint），取消必须级联并留清理钩子，否则会留下孤儿进程与残留配额。
4. **人类审批挂起是刚需**：企业场景下「删除数据」「推送主分支」「调用付费 API」应支持挂起等审批，且挂起期间不占 CPU（Pod 回收，任务留在 WAITING_APPROVAL）。

---

## 10. Factory.ai：把「多天任务」与「企业私有化」结合

### 10.1 形态

Factory 的 Agent 叫 **Droid**，终端原生，覆盖编码、Review、事故调查、代码库研究、工单管理、产品规格。其架构是 **Coordinator-Droid**：协调者拆解工作并分派给专职 Droid（编码、Review 等）。2025–2026 年推出 **Missions**：Droid 以「目标」为单位自主推进多天任务，编排器把项目拆成任务。商业上强调企业就绪：SOC 2、**气隙（air-gapped）与本地部署**、按 token 计费（约 $2.70/百万 token 超量）、$20–$2000/月分层。

### 10.2 对 TidalAgent 的启示

1. **「Missions」对应 TidalAgent 的「长任务 / 项目级任务」**：一个 Mission 跨多个夜间窗口执行，每个窗口完成若干子任务并 checkpoint；控制台应支持「项目视图」而非只有「任务列表」。
2. **气隙部署是政企客户的硬门槛**：TidalAgent 若面向内部或集团输出，Helm chart 必须支持「无外网、离线镜像仓库、内置模型端点」，不能假设能拉公网镜像。
3. **Coordinator-Droid 的启发**：TidalAgent 的 agent-runtime 应有「编排者」与「执行者」两种角色，编排者只做拆解与汇总（轻 CPU），执行者才吃 CPU；这能显著降低万级并发的资源开销。

---

## 11. 国内厂商：入口强、生态快，但公开的调度与隔离细节少

### 11.1 字节：Trae / SOLO 与 Coze

**Trae** 是 AI 原生 IDE（VS Code 内核），有三种协作模式：Chat（问答）、Builder（协作构建）、**SOLO（自主交付）**。SOLO 内置 Agent 沙箱执行，提供手动/自动/沙箱三种运行模式；企业版在火山引擎控制台提供**企业沙箱策略**（安全设置中配置），说明其把「沙箱」做成了租户级策略而非产品默认。Trae 2.0 主打「上下文工程」，强调跨模块、跨仓库的深度上下文。

**Coze（扣子）** 是一站式低代码 Agent 平台：插件、工作流、知识库、卡片、多平台发布；**Coze Studio 已开源**（Go + React，Apache 2.0），可通过火山引擎函数服务一键部署，这实际上是「私有化部署」的官方路径。但 2025–2026 年 Coze 专业版/企业版功能分阶段收缩（专业版停服、模型下架、海外版部分能力下线），提示「低代码平台的私有化」在商业上并不稳固。

**对 TidalAgent 的启示**：
- 抄「沙箱策略租户化」：不同租户可有不同隔离等级与网络策略，而不是全平台一刀切。
- 抄「SOLO 的交付物导向」：任务完成的定义是「可运行的应用/可合并的变更」，不是「一段代码」。
- 不要依赖低代码平台做私有化基座：Coze 的收缩说明平台锁定风险高，TidalAgent 应保持「运行时自主、协议开放（MCP/OpenAI 兼容）」。

### 11.2 阿里：Qoder（原通义灵码）

通义灵码于 **2026-05-20 正式更名 Qoder CN**，形成「Qoder（国际）+ Qoder CN（国内）」双线。能力演进清晰：

- 2025-05 推出智能体模式（自主决策、环境感知、工具调用：工程检索、文件编辑、终端）；
- 2025-12 发布编程智能体与 Qoder CN IDE；
- 2026-01 Quest 1.0：面向复杂工程先产出技术规格，再用**多个子 Agent 并行探索方案**，自带「自我学习/进化」；
- 2026-02 新增**内置规划智能体**，复杂任务支持人机协同「先定计划再执行」，官方明确目的是「避免返工」；
- Quest 2.0 把自然语言需求自动拆成可执行步骤，调度「智能体团队」完成生成、调试、测试、部署。

模型侧，Qoder 采用**混合模型路由**（按任务路由到 Qwen / Claude / GPT），通义灵码则主要用 Qwen 系列。

**对 TidalAgent 的启示**：
- 「规划智能体」应独立成任务阶段，产物是结构化 plan（JSON schema），可被人工审阅、可缓存复用；这直接降低夜间批量任务的返工率。
- 混合模型路由与 TidalAgent 的 model-gateway 天然契合：按任务类型/租户策略/成本上限路由，而不是固定单一模型。
- 「多子 Agent 并行探索」要设上限：并行探索是 token 放大器，必须有预算与收敛判据（如「N 个方案中选测试通过率最高者」）。

### 11.3 腾讯：CodeBuddy

CodeBuddy 有三种形态：IDE、插件、**CLI（CodeBuddy Code，2025-09 发布）**。其云端形态 **CloudAgent** 的公开架构描述是「**控制面 / 数据面分离**」：控制面负责编排决策（创建 Runtime、调度沙箱集群），数据面负责执行，可独立演进。CLI 侧在 2026-01 推出**沙箱化 Bash**：预先划定执行边界，减少对每条命令的权限提示。模型侧为混元 + DeepSeek 双轮。企业版强调权限、审计与私有化。

**对 TidalAgent 的启示**：
- 「控制面 / 数据面分离」与 TidalAgent 五层架构一致，可作为对外表述的行业佐证。
- 「沙箱化 Bash 减少权限提示」是一个好产品点：安全策略不应以「频繁弹窗」为代价，而应用「预定义边界 + 边界内自动放行」；对应 TidalAgent 的 MCP 工具白名单与命令白名单。
- CLI 是员工最自然的入口，TidalAgent 的 CLI 应支持「提交即走」（fire-and-forget）+ 事后查询，而不是要求保持终端会话。

### 11.4 百度：Comate（文心快码）

Comate 基于文心（ERNIE）大模型，核心 Agent 为 **Zulu**，2025-06 发布 AI 原生 IDE（多模态、多 Agent 协作、设计稿一键转代码），提供五大智能体覆盖不同场景；扩展侧支持语义检索与**多任务并行窗口**。2026-09 文心快码并入百度通用 Agent 平台「百度搭子（DuMate）」，从独立编码工具转为大平台的一部分。

**对 TidalAgent 的启示**：
- 「多任务并行窗口」是员工侧的真实需求：一个人同时跑 Review、文档、数据清洗多个任务，控制台必须支持批量提交与批量查看，而不是单任务表单。
- 独立工具并入大平台是行业常态，TidalAgent 应从一开始就把「任务类型」做成插件（handler），而不是把某类任务写死进平台。

### 11.5 智谱：AutoGLM

AutoGLM 的路线是「**边想边干**」：2025-03 发布 AutoGLM 沉思（深度研究 + 实际操作），2025-08 发布 AutoGLM 2.0 并免费开放，采用**云手机架构**规避端侧限制，实现「规划与落地解耦 + 端到端强化学习」；底层融合 GLM-4 通用能力、GLM-Z1 反思、GLM-Z1-Rumination 沉思与 AutoGLM 执行；AutoGLM-Phone 用 VLM 理解屏幕并通过 ADB 操控设备。2026 年归入 GLM-OS 体系，基座迭代到 GLM-5.x（长程 Agent 任务、1M 上下文）。

**对 TidalAgent 的启示**：
- 「云手机/云设备」本质是**远程执行环境**，与 Agent Pod 同构；若未来支持 GUI 类任务（如内部系统操作），应把「设备农场」作为一种 RuntimeClass，而不是另建平台。
- 「规划与执行解耦」再次被验证：规划可以跑在便宜/快的模型上，执行才用强模型，成本可显著下降。

### 11.6 月之暗面：Kimi

Kimi 的路线是「**模型即 Agent**」：K2（2025-09）为原生 Agent 模型，首个 Agent 产品 **OK Computer** 不预设工作流，自主规划并调用终端、代码执行、浏览器等 20+ 工具，产物为可编辑的 Word/Excel/PPT、报告、部署好的 Web 应用；K2.5 引入办公文件输出与 swarm，K2.6 扩大并行规模，K3（2.8T 参数、开放权重、1M 上下文）于 2026-07 发布。官方称 **Agent Swarm 最多协调 300 个并行子 Agent、4000+ 工具调用/协作步**；另有 Kimi Claw 云 Agent 平台（无需服务器/Docker，约 30 秒启动，5000+ 技能库）。

**对 TidalAgent 的启示**：
- 「300 并行子 Agent」是上限思维：平台必须对「单任务扇出度」设硬上限（如 ≤32），否则一个任务能吃掉整个租户配额。
- 「无需 Docker、30 秒启动」说明轻量沙箱/技能市场的体验门槛在下降；TidalAgent 的模板市场应做到「选模板→填参数→提交」三步内完成。
- 技能库（Skill/Plugin）需要版本与权限：技能本质是可执行代码，必须纳入供应链安全（签名、扫描、白名单）。

### 11.7 DeepSeek：不建 Agent 平台，但提供了「错峰定价」的最强产业证据

DeepSeek 自身不做 Agent 平台，其价值在于两点：

1. **API 的峰谷定价**：官方定价页把「高峰 / 低谷（错峰）」分档，低谷时段价格显著更低（第三方追踪显示 Flash 档低谷约 $0.15/百万输入、高峰约 $0.30；Pro 档约 $0.66 / $1.32），并默认开启**磁盘上下文缓存**（cache hit 价格低至 cache miss 的几十分之一）。这是「用价格把负载从高峰赶到低谷」的直接产业化证据。
2. **生态外溢**：开源权重催生了大量自建 Agent 运行时（如 OpenClaw 类项目），第三方云平台（阿里百炼、火山方舟、七牛）普遍提供**异步批量推理**，价格约为实时推理的 50%，兼容 OpenAI 接口。这说明「批量/异步」在模型侧已经是标准商品。

**对 TidalAgent 的启示**：
- **潮汐调度不只是技术，也是定价与激励**。TidalAgent 可以对「夜间/周末窗口执行」的任务给配额折扣或积分返还，对「白天插队」收溢价，用经济手段削峰，比单纯的技术门禁更有效。
- **缓存要计费也要调度**：上下文缓存命中率高的任务更适合批量跑；model-gateway 应记录 cache hit/miss 并反馈给调度器（高缓存命中任务优先打包到同一批次）。
- **异步批量是行业默认**：TidalAgent 的任务提交 API 应原生支持「异步 + 回调/轮询」，而不是让员工守着终端。

---

## 12. 横向对比

### 12.1 产品形态与任务提交

| 平台 | 主入口 | 任务单位 | 是否显式排队 | 并发控制方式 |
|---|---|---|---|---|
| OpenAI Codex | ChatGPT / CLI / IDE / API | 任务（容器） | 否（隐式） | 套餐额度 + 可加购 |
| Claude Code / Managed Agents | 终端 / Web / 桌面 / SDK | 会话（session） | 否 | 会话配额 + 沙箱按需 |
| Google Jules | Web / CLI / API | 任务（VM） | 否 | 套餐任务数 |
| Vertex Agent Engine | SDK / API | 会话 / 调用 | 否（由调用方控流） | 托管自动扩缩 |
| Copilot Studio | Power Platform | 对话 / 消息 | 否 | Copilot Credits |
| Foundry Agent Service | Portal / SDK / API | 会话 / 响应 | 否（平台扩缩） | 每会话 VM + 自动扩缩 |
| Bedrock AgentCore | API / SDK | 会话（microVM） | 否 | 会话并发限额 |
| GitHub Copilot agent | Issue / PR / 对话 | 任务（Actions 运行） | 否 | 59 分钟 + 单仓单 PR |
| Cursor Cloud Agents | IDE / Web / Slack / Linear / API | 任务（VM） | 否 | 「想跑多少跑多少」+ 消费上限 |
| Devin | Web / Slack | 会话（VM） | 否 | ACU 配额 |
| Replit Agent | Web / IDE | 会话（microVM） | 否（durable 编排） | 套餐 + 额度 |
| Factory | 终端 / Web | Droid / Mission | 部分（编排器拆任务） | 企业配额 |
| Trae SOLO | IDE / Web | 任务 | 否 | 套餐 |
| Qoder | IDE / CLI | Quest / 任务 | 否 | 套餐 |
| CodeBuddy | IDE / CLI / CloudAgent | 任务 | 否（控制面调度） | 企业配额 |
| Comate | IDE / 插件 | 任务 / 会话 | 否 | 套餐 |
| AutoGLM | App / Web | 任务 | 否 | 配额 |
| Kimi | Web / App | 任务 / Swarm | 否 | 套餐 + 并行上限 |
| DeepSeek | API | 请求 / 批量作业 | 批量异步 | 速率限制 + 峰谷价 |

**观察**：没有任何一家公开产品提供「带优先级、带公平性、带预计开始时间」的企业级队列——因为它们面向的是「单个开发者提交少量任务」。TidalAgent 的万级排队 + DRF + 潮汐窗口，是真正的空白区，也是必须自研的部分。

### 12.2 沙箱与隔离

| 平台 | 隔离单位 | 技术 | 网络默认 | 凭据隔离 |
|---|---|---|---|---|
| Codex Cloud | 任务 | 容器 | 关闭（可授予） | 平台侧注入 |
| Codex CLI | 进程 | Seatbelt / Landlock+seccomp | 受策略限制 | 本地环境 |
| Claude Code Web | 会话 | 托管 VM / gVisor（claude.ai 代码执行） | 可配级别 | Vault + 代理换 Token |
| Claude Managed Agents | 会话 | 可丢弃沙箱（后端不透明） | 按需 | 沙箱不可见 Token |
| Jules | 任务 | Google Cloud VM | 受控 | 平台侧 |
| Vertex Code Execution | 执行 | 托管沙箱 | 受控 | IAM |
| Foundry Hosted Agent | 会话 | VM 隔离沙箱 + BYO VNet | VNet 内 | Entra 身份 + OBO |
| AgentCore | 会话 | microVM | VPC 可选 | 执行角色 + Session Context Key |
| GitHub Copilot | 任务 | Actions 临时环境 | 防火墙允许列表 | 只读默认 + 短期 Token |
| Cursor Cloud | 任务 | 云 VM | 域名白名单/私有网络 | Secrets + 自托管选项 |
| Devin | 会话 | VM | 受控 | 平台侧 |
| Replit | 会话 | microVM | 受控 | 平台侧 |
| Trae SOLO | 任务 | 沙箱（企业策略） | 企业配置 | 企业侧 |
| CodeBuddy CLI | 命令 | 沙箱化 Bash | 预定义边界 | 企业侧 |

**观察**：主流已从「容器」迁移到「每会话 microVM」或「每会话 VM」。容器 + gVisor 仍是合理折中（Anthropic 在 claude.ai 代码执行上用 gVisor），但**「沙箱只覆盖部分工具」是普遍漏洞**（Claude Code 官方承认 MCP/Hooks 不在沙箱内；Pillar Security 2026-07 披露多家编码 Agent 的「信任交接」逃逸）。TidalAgent 的「整 Pod gVisor + 非 root + 只读根 + seccomp + netpol」在覆盖面反而优于多数厂商。

### 12.3 计费与计量

| 平台 | 计量单位 | 是否分峰谷 | 是否有硬预算 | 透明度 |
|---|---|---|---|---|
| Codex | 信用点 / Token | 否 | 套餐额度 | 中 |
| Claude | Token + 沙箱时长 | 否 | 组织限额 | 中高 |
| Jules | 任务数 / 套餐 | 否 | 套餐 | 中 |
| Vertex | Token + 运行时资源 | 否 | 预算告警 | 高 |
| Copilot Studio | Copilot Credits（消息） | 否 | 环境配额 | 中 |
| Foundry | 推理 + 工具 + 容器计算 | 否 | 预算 | 高 |
| AgentCore | vCPU·s + GB·s + 调用数 | 否 | 无（按需） | 高 |
| GitHub | Actions 分钟 + AI credits | 否 | 额度 | 高 |
| Cursor | 模型 API 价 + Max 附加 | 否 | 消费上限 | 中高 |
| Devin | ACU | 否 | 套餐 | 低 |
| Replit | 信用点 / 努力度 | 否 | 套餐 | 中 |
| Factory | Token（含超量单价） | 否 | 企业合约 | 中 |
| Qoder / CodeBuddy / Comate | 套餐 / 席位 | 否 | 企业合约 | 中 |
| Kimi | 套餐 / 额度 | 否 | 套餐 | 中 |
| DeepSeek | Token（cache hit/miss 分档） | **是（峰谷）** | 无 | 高 |

**观察**：只有 DeepSeek 把「时段」做进价格，其余全部是「用量」计价。TidalAgent 若做「潮汐折扣」，在行业内是领先的产品设计，而非跟随。

### 12.4 关键能力对照

| 能力 | 行业最佳实践 | TidalAgent 现状 | 差距 |
|---|---|---|---|
| 会话/任务解耦 | Anthropic（日志 + 可丢弃沙箱） | 任务状态机 + Job | 需补事件日志 |
| 步骤级检查点 | Replit（durable step） | 任务级快照 | 粒度粗 |
| 会话钉扎 | AgentCore（session pinning） | 租户 Namespace | 需补 task-tenant 绑定 |
| 每会话 VM | AgentCore / Foundry | gVisor Pod | 可选升级 Kata |
| 凭据代理 | Anthropic / Foundry OBO | Vault + 短时令牌 | 需补 Token 交换 |
| MCP 治理 | Foundry Toolboxes | mcp-gateway | 需补工具集/版本化 |
| 双轨计量 | AgentCore / Foundry | token + CPU·h | 基本对齐 |
| 峰谷定价 | DeepSeek | 无 | 可创新 |
| 多厂商 Agent 编排 | GitHub Agent HQ | 单一 runtime | P2 可考虑 |

---

## 13. 专题提炼：TidalAgent 的六个直接借鉴点

### 13.1 异步任务队列设计

**行业做法**：厂商普遍不暴露队列，而用「提交 → 接受 → 运行 → 完成」的会话状态 + 并发配额来隐式控流；GitHub 用 59 分钟硬上限 + 单仓单 PR 收敛；Factory 用 Coordinator 拆 Mission；Qoder 用规划智能体先出 plan。

**TidalAgent 应采用的设计**：

1. **显式三层队列**：租户逻辑队列（PG 表）→ 全局准入（Kueue ClusterQueue）→ 节点执行（K8s Job）。三者职责分离，避免「队列状态」和「K8s 状态」双写不一致。
2. **任务状态与 Pod 状态解耦**：任务状态机是真相源，Pod 只是「某轮执行的载体」；Pod 被抢占/驱逐不回写任务失败，而回写 `CHECKPOINTED → PREEMPTED → QUEUED`。
3. **准入要有「预计开始时间」**：用近期 headroom 与队列长度做滑动窗口估计，返回 p50/p90 两个值；这是员工体验的关键，也是 Codex/Jules 这类产品刻意隐藏、但企业内部必须提供的信息。
4. **批量出队用 `SKIP LOCKED` + 租约**：每批 ≤500，租约 90 秒，Runner 心跳续租；租约过期自动回到队列，防止 Runner 崩溃导致任务「卡在 RUNNING」。
5. **扇出上限**：单任务子 Agent 数、单租户并发数、单节点 Pod 密度三个上限都要显式配置（参考 Kimi 的 300 并行上限思维，但企业内建议 ≤32）。

### 13.2 长任务检查点

**行业做法**：Anthropic 用 append-only 事件日志 + `wake(sessionId)`；Replit 用步骤级 durable execution（每轮上千次检查点、毫秒级开销）；AgentCore 用「会话长期存在 + 计算 8 小时/14 天生命周期 + 可选持久存储」；Claude Code 的云端会话支持环境缓存与恢复。

**TidalAgent 应采用的设计**：

1. **事件表 + 幂等键**：`task_events(task_id, seq, type, payload, idempotency_key, created_at)`，每个 tool call / model call / 文件写完成即追加；恢复时按 seq 重放。
2. **工作区增量快照**：不要每次全量打包；用「基线镜像 + 增量层（对象存储）」或「PVC 快照」，每 N 步或每 M 分钟一次，抢占时强制一次。
3. **恢复点 = 最后一条已确认事件**，而不是「最后一次快照」；快照只是加速重放。
4. **检查点必须可验证**：恢复后先跑 `verify` 命令（参考 Jules），验证失败则回退到上一个检查点，而不是盲目继续。
5. **检查点成本要计量**：把快照大小、耗时纳入任务账本，防止「检查点本身把夜间窗口吃满」。

### 13.3 多租户隔离

**行业做法**：AgentCore 每会话 microVM + session pinning + Session Context Key；Foundry 每会话 VM + BYO VNet + 每 Agent Entra 身份；Cursor 域名白名单 + 私有网络 + 自托管；GitHub 只读默认 + 防火墙允许列表；Claude 沙箱不可见 Token + 代理换 Token。

**TidalAgent 应采用的设计**：

1. **Namespace per tenant 保留**，但补「task 级」隔离：每任务独立 ServiceAccount + 独立对象存储前缀 + 独立临时卷；同租户任务之间也不共享可写卷。
2. **凭据三级**：租户级（MCP/API 凭据，Vault）→ 任务级（短 TTL、限定工具与数据前缀）→ 调用级（mcp-gateway 代理换真实凭据）。Pod 内永不出现长期凭据。
3. **会话/任务钉扎**：API 校验 `task_id` 与 `tenant_id`、`user_id` 的绑定关系，跨租户复用 task_id 直接 403（参考 AgentCore 的 `AccessDeniedException`）。
4. **出口治理**：默认拒绝东西向 + 域名白名单 + egress gateway 审计；高风险任务额外禁网（参考 Codex 默认断网）。
5. **隔离等级可选**：`standard`（gVisor）/ `hardened`（Kata/microVM）/ `air-gapped`（无网 + 只读挂载），租户可声明，调度器按等级选择 RuntimeClass 与节点池。

### 13.4 MCP 集成

**行业做法**：Foundry Toolboxes（工具集策展 + 单一 MCP 端点 + 版本化 + 集中认证）；Anthropic MCP 代理（会话 Token 换真实凭据）；GitHub 默认只暴露当前仓库上下文；Cursor 支持 HTTP/stdio + OAuth + 内置诊断 MCP；MCP 协议 2026-07-28 版转向**无状态请求-响应**，使网关可水平扩展。

**TidalAgent 应采用的设计**：

1. **工具集（Toolset）而非工具**：按业务域策展，租户订阅工具集；任务模板固定工具集版本，保证可复现。
2. **无状态优先**：mcp-gateway 以无状态模式对接 MCP Server（2026-07-28 规范），会话状态放 Redis/PG，避免网关成为有状态瓶颈。
3. **工具白名单 + 风险分级**：只读工具自动放行；写操作/付费调用/删除类工具需审批或双人复核（参考 Replit 的人类审批挂起）。
4. **凭据托管 + 审计**：所有工具调用记录 `tenant/task/tool/args_hash/result_hash/latency`，哈希链防篡改；敏感参数脱敏。
5. **工具健康与熔断**：MCP Server 超时/错误率超阈值自动熔断，任务收到「工具不可用」的可重试错误，而不是整体失败。

### 13.5 Token 计量

**行业做法**：OpenAI/Anthropic 按输入/输出/缓存分档；AgentCore 按 vCPU·秒 + GB·秒；Foundry 三拆（推理/工具/容器）；Devin 打包成 ACU；DeepSeek 分 cache hit/miss + 峰谷；Cursor 按模型 API 价 + 附加费。

**TidalAgent 应采用的设计**：

1. **单一计量出口**：所有模型调用必须经 model-gateway，禁止 Pod 直连推理端点；gateway 记录 `request_id / tenant / task / step / model / prompt_tokens / completion_tokens / cached_tokens / latency`。
2. **预算前置**：任务提交时预估 token 预算（按模板历史 p50/p90），运行时累计，达 80% 告警、100% 暂停（可申请追加），而不是事后账单。
3. **缓存计量单列**：区分 cache hit/miss，既用于成本核算，也反馈调度（高缓存命中任务优先同批打包）。
4. **双轨账本**：`token_ledger` 与 `compute_ledger` 分开，报表按租户/任务/日聚合；对外可包装成「任务点」，对内保留原始单位。
5. **异常检测**：单任务 token 速率异常（如循环调用）自动限流并标记，防止「Agent 死循环烧穿预算」。

### 13.6 失败重试

**行业做法**：AgentCore 用 409 `RetryableConflictException` 区分可重试冲突；Replit 用 durable step 让失败只重做一小步；GitHub 用硬超时 + 单 PR 收敛；各家普遍区分「模型 429/5xx（可重试）」与「策略拒绝/沙箱逃逸（不可重试）」。

**TidalAgent 应采用的设计**：

1. **错误分类学**：`RETRYABLE_TRANSIENT`（网络、429、409、冷启动）、`RETRYABLE_RESOURCE`（节点压力、镜像拉取失败）、`NON_RETRYABLE`（策略拒绝、验证失败、代码错误）、`PREEMPTED`（抢占，不算失败）。
2. **重试策略**：指数退避 + 抖动，≤3 次；每次重试从最后检查点恢复，而不是从头开始；重试次数用尽转 `FAILED` 并保留产物/日志。
3. **抢占单独处理**：`PREEMPTED` 重新入队时提升老化权重（避免反复被抢占饿死），并记录「被抢占次数」，超过阈值告警（说明窗口/容量规划有问题）。
4. **幂等**：所有副作用（写对象存储、调外部 API、发通知）带幂等键；重放不重复执行。
5. **失败可诊断**：失败任务必须附带「最后 100 行日志 + 最后一条事件 + 失败分类 + 建议动作」，而不是只给一个 exit code。

---

## 14. 对 TidalAgent 的总体启示

### 14.1 三个「必须自研」的点

1. **带公平性与潮汐窗口的队列**：行业没有先例，Kueue 只解决准入，不解决「夜间窗口 + DRF + 老化 + 截止时间 + 预计开始时间」。这是 TidalAgent 的核心 IP。
2. **跨窗口续跑**：厂商的会话最长 8 小时–14 天，但都假设「连续算力」；TidalAgent 的任务必须能「今晚跑 3 小时 → 明晚接着跑」，这要求检查点、工作区、模型上下文三者都可持久化与恢复。
3. **SLO 门禁驱动的抢占**：没有任何厂商需要「因为推理业务 SLO 变差而抢占 Agent」，这是万卡集群混部独有的问题；watchdog 的 headroom 计算与滞回策略是差异化能力。

### 14.2 三个「可以直接抄」的点

1. **Anthropic 的三件套解耦**（session log / harness / disposable sandbox）——直接决定 TidalAgent 的恢复能力与扩展性。
2. **AgentCore 的会话生命周期与 Session Context Key**——直接决定多租户隔离的细粒度与计费归因。
3. **Foundry 的 Toolboxes + Agent Identity**——直接决定 MCP 治理能否规模化。

### 14.3 三个「不要抄」的点

1. **不要抄隐式队列**：Codex/Jules 不需要排队位置，TidalAgent 需要。
2. **不要抄 ACU 式黑箱计费**：Devin 的 ACU 对采购友好但对工程不友好；TidalAgent 对外可包装，对内必须原始计量。
3. **不要抄「只沙箱化 Bash」**：Claude Code 官方已承认 MCP/Hooks 不在沙箱内；TidalAgent 的 gVisor 必须覆盖整个 Pod，且 runtime 不得动态加载不可信插件。

### 14.4 一个产品层面的创新建议：潮汐积分

DeepSeek 的峰谷定价证明「用价格调度负载」可行。TidalAgent 可引入**潮汐积分**：

- 夜间/周末窗口执行的任务，按 CPU·h 与 token 消耗返还积分（如 1.5 倍积分）；
- 白天高峰插队任务消耗积分（如 2 倍）；
- 积分可用于兑换更高并发配额或更长截止时间；
- 每季度结算，部门级排行榜。

这把「平台强制让路」变成「员工主动错峰」，降低调度器的对抗性，也更容易在组织内推广。

---

## 15. 风险与反模式

1. **沙箱不是万能边界**：2026 年多家编码 Agent 被披露「信任交接」逃逸（沙箱内进程把未校验内容交给宿主机侧工具）。TidalAgent 必须假设「沙箱内代码不可信」，宿主机侧不解析、不执行沙箱产物，只做传输。
2. **检查点放大存储**：步骤级检查点会产生大量小对象，对象存储的 PUT 成本与 LIST 成本可能超过计算节省。应做「事件批量写 + 快照分层 + TTL 清理」。
3. **多租户配额抖动**：DRF + 老化 + 截止时间三者的权重需要长期调参；建议先做「配额硬上限 + 简单 FIFO」，再逐步引入公平性，避免一开始就过度设计。
4. **MCP 供应链风险**：第三方 MCP Server 等于「可执行代码 + 网络访问 + 凭据」，必须签名、扫描、白名单、最小权限，且默认禁用高风险工具。
5. **模型漂移**：任务模板固定模型版本，但推理端点可能升级；model-gateway 应支持「按任务锁定模型版本」，并记录实际使用的模型指纹。

---

## 16. 参考来源

### 官方文档与博客

1. OpenAI, Introducing Codex — https://openai.com/index/introducing-codex/
2. OpenAI, Agent approvals & security — https://learn.chatgpt.com/docs/agent-approvals-security
3. OpenAI, Pricing — https://learn.chatgpt.com/docs/pricing
4. Anthropic, Scaling Managed Agents: Decoupling the brain from the hands — https://www.anthropic.com/research/managed-agents
5. Anthropic, The evolution of agentic surfaces: building with Claude Managed Agents — https://claude.com/blog/building-with-claude-managed-agents
6. Anthropic, Claude Code on the web — https://code.claude.com/docs/en/claude-code-on-the-web
7. Anthropic, Configure cloud environments — https://code.claude.com/docs/en/cloud-environments
8. Anthropic, Configure the sandboxed Bash tool — https://code.claude.com/docs/en/sandboxing
9. Anthropic, Choose a sandbox environment — https://code.claude.com/docs/en/sandbox-environments
10. Anthropic, Making Claude Code safer with sandboxing — https://www.anthropic.com/research/claude-code-sandboxing
11. Anthropic, How we contain Claude across products — https://www.anthropic.com/research/how-we-contain-claude
12. Anthropic, Agent SDK overview — https://code.claude.com/docs/en/agent-sdk/overview
13. Google, Jules — https://jules.google/
14. Google, Build with Jules — https://blog.google/innovation-and-ai/models-and-research/google-labs/jules/
15. Google, Meet Jules Tools — https://developers.googleblog.com/en/meet-jules-tools-a-command-line-companion-for-googles-async-coding-agent/
16. Google Cloud, Vertex AI Agent Engine overview — https://docs.cloud.google.com/vertex-ai/generative-ai/docs/agent-engine/overview
17. Google Cloud, Vertex AI Memory Bank — https://cloud.google.com/blog/products/ai-machine-learning/vertex-ai-memory-bank-in-public-preview
18. Microsoft, What is Microsoft Foundry Agent Service — https://learn.microsoft.com/en-us/azure/foundry/agents/overview
19. Microsoft, Build and run agents at scale with Microsoft Foundry at Build 2026 — https://devblogs.microsoft.com/foundry/agent-service-build2026/
20. AWS, Use isolated sessions for agents (AgentCore) — https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-sessions.html
21. AWS, Amazon Bedrock AgentCore Pricing — https://aws.amazon.com/bedrock/agentcore/pricing/
22. AWS, Announcing consumption-based pricing for short-term memory — https://aws.amazon.com/about-aws/whats-new/2026/10/agentcore-memory-consumption-based-pricing/
23. GitHub, Copilot coding agent — https://docs.github.com/en/copilot/concepts/agents/coding-agent/about-coding-agent
24. GitHub, Configure the development environment for agents — https://docs.github.com/copilot/how-tos/use-copilot-agents/coding-agent/customize-the-agent-environment
25. GitHub, Copilot coding agent now supports self-hosted runners — https://github.blog/changelog/2025-10-28-copilot-coding-agent-now-supports-self-hosted-runners/
26. GitHub, Introducing Agent HQ — https://github.blog/news-insights/company-news/welcome-home-agents/
27. Cursor, Cloud Agents — https://cursor.com/docs/cloud-agent
28. Devin, Plans and Pricing — https://devin.ai/pricing
29. Devin, Devin Review 2.0 — https://devin.ai/blog/devin-review-2
30. Restate, Replit case study — https://restate.dev/use-cases/replit
31. Factory, Pricing — https://factory.com/pricing
32. Trae, TRAE SOLO 概述 — https://docs.trae.ai/solo/what-is-trae-solo
33. 火山引擎, TRAE 企业沙箱 — https://docs.volcengine.com/docs/trae-cn/sandbox
34. 火山引擎, 一键部署 Coze Studio — https://docs.volcengine.com/docs/vefaas/deploying-the-coze-studio-application-with-a-few-clicks
35. 阿里云, 通义灵码 / Qoder CN 更新日志 — https://help.aliyun.com/zh/lingma/changelogs-of-202602
36. 阿里云, 规划智能体 — https://help.aliyun.com/zh/lingma/lingma-planning-agent
37. 腾讯云, CodeBuddy 文档 — https://www.tencentcloud.com/zh/document/product/1300/81035
38. CodeBuddy, 沙箱化 Bash：为 CodeBuddy Code 构建安全执行环境 — https://www.codebuddy.cn/blog/18
39. 百度, 文心快码 Comate — https://comate.baidu.com/zh
40. 智谱, AutoGLM — https://autoglm.zhipuai.cn/
41. 智谱, AutoGLM-Phone 文档 — https://docs.bigmodel.cn/cn/guide/models/vlm/autoglm-phone
42. Kimi, Agent 功能介绍 — https://www.kimi.com/help/agent/agent-overview
43. Kimi, Kimi K3 — https://www.kimi.com/news/kimi-k3
44. DeepSeek, Models & Pricing — https://api-docs.deepseek.com/quick_start/pricing
45. DeepSeek, Context Caching — https://api-docs.deepseek.com/guides/kv_cache/
46. 阿里云, 百炼批量推理 — https://help.aliyun.com/zh/model-studio/batch-inference
47. 火山方舟, 批量推理 — https://docs.volcengine.com/docs/ark/batch-inference

### 第三方分析与交叉验证

48. The AI Engineer, How OpenAI Codex Works — https://theaiengineer.substack.com/p/how-openai-codex-works
49. Agent Factory, Why both vendors chose the same design — https://agentfactory.panaversity.org/claude-and-chatgpt-2/architecture/why-both-vendors-chose-the-same-design/
50. InfoQ, Microsoft Foundry Adds Runtime, Tooling, and Governance — https://www.infoq.com/news/2026/06/microsoft-foundry-agents/
51. ZenML, MicroVM Sandbox Infrastructure for Autonomous Coding Agents — https://www.zenml.io/llmops-database/microvm-sandbox-infrastructure-for-autonomous-coding-agents
52. arXiv, Held While Waiting: What LLM Agent Sessions Reserve on Serverless Runtimes — https://arxiv.org/html/2611.26480v1
53. arXiv, Agentic Coding in the Wild: Characterizing GitHub Copilot — https://arxiv.org/html/2608.00101v1
54. 量子位, 实测 Kimi 全新 Agent 模型「OK Computer」 — https://www.qbitai.com/2025/09/337099.html
55. 量子位, 腾讯发布 AI CLI 并宣布 CodeBuddy IDE 开启公测 — https://www.qbitai.com/2025/09/329704.html
56. InfoQ 中文, 字节 Trae 2.0 携「上下文工程」登场 — https://www.infoq.cn/article/cuhigtw8gwy5cw2aaxa0
57. 雷锋网, 阿里 Qoder 上线 Quest 1.0 智能体 — https://www.leiphone.com/category/industrynews/g9N0PkTf51q39Igz.html
58. 观察者网, 百度文心快码并入百度搭子 — https://www.guancha.cn/economy/2026_09_08_830369.shtml
59. 知乎, MCP 2026-07-28 正式发布：协议彻底「无状态」 — https://zhuanlan.zhihu.com/p/2065810864138088817
60. 腾讯云, 企业级 MCP 最佳实践总结与思考 — https://cloud.tencent.com/developer/article/2695242
61. Higress, MCP Server 功能更新：拥抱 MCP 2026-07-28 — https://higress.ai/blog/higress-mmse_awbbpb_fcqs5xkqgc1imf5t/
62. 知乎, 2026 年国产 AI 智能体平台深度横评 — https://zhuanlan.zhihu.com/p/2055614031705257104
63. 知乎, 一文详解 Kimi 的 AI Agent 如何跑在阿里云上 — https://zhuanlan.zhihu.com/p/2053856687145146263
64. 腾讯云, 桌面 Agent 技术选型指南：三层架构、执行路线与模型接入 — https://developer.cloud.tencent.com/article/2716605

---

> 说明：本文中标注为「官方」的内容均来自上述厂商文档/博客；价格与限额为 2026-11 快照，落地前请复核。凡厂商未公开内部实现、由外部行为反推的内容，已在正文中使用「据公开资料推测」「外部可观测行为是」等措辞标明。DeepSeek 峰谷价格、AgentCore vCPU 单价等第三方引用数据存在多个版本，正文已注明差异。