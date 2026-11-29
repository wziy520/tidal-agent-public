# 第五章 MCP 企业集成生态与 Agent 任务队列调度理论

> 版本：v1.0 ｜ 日期：2026-11-22 ｜ 状态：调研稿
> 范围：MCP 协议与网关生态（2025–2026）、万级任务队列与调度理论、潮汐窗口批处理策略。
> 方法：公开资料检索（检索日 2026-11-22）＋ 经典调度/排队论推导。文中标注置信度；2026 年部分资料来自厂商博客与二手整理，已在引用处注明，落地前应以官方规范原文复核。
> 对齐：`plans/specs/00-architecture-brief.md` v1.0（下称《架构简报》）。

---

## 5.0 本章结论摘要

1. **MCP 已从“有状态会话协议”转向“无状态 HTTP 工具协议”**。2026-07-28 修订移除 `initialize` 握手与 `Mcp-Session-Id`，改用每请求自描述 ＋ `Mcp-Method`/`Mcp-Name` 头。这对网关是重大利好：不再需要粘性会话，多租户路由、限流、审计可以在 HTTP 层完成，而不必解析 JSON-RPC 体。
2. **企业 MCP 的正确形态是“网关 ＋ 注册中心”，不是“每个 Agent 直连每个 Server”**。网关承担六件事：目录、身份、凭据交换、策略、路由、审计。凭据必须由网关换取短时令牌，禁止 token passthrough（规范明文禁止）。
3. **MCP 的安全边界不在模型里，而在网关里**。工具描述、工具结果、模型输出三者都不可信；tool poisoning、rug pull、tool shadowing、confused deputy 四类攻击的共同解法是“工具身份固定 ＋ 参数级策略 ＋ 结果消毒 ＋ 出站白名单”。
4. **万级任务队列不需要 Kafka**。按《架构简报》的 10,000 任务/12 小时窗口计算，平均到达率仅 0.23 任务/秒，峰值约 1.7 任务/秒；PostgreSQL `SKIP LOCKED` 加租约即可轻松承载，Redis 只做唤醒与缓存，Kafka 的运维成本无法摊销。
5. **公平与截止时间必须分层**：租户间用加权 DRF（等价于多资源 WFQ 标签），租户内用 EDF；跨层用“紧急通道”处理硬截止时间。把 DRF 和 EDF 塞进同一个比较函数会同时破坏两者性质。
6. **潮汐窗口应是“日历资格 ＋ 负载门禁”的与门，不是纯日历**。滞回参数建议 `θ_start=0.35`、`θ_stop=0.20`、dwell ≥ 2 个采样周期、最小状态停留 10 分钟；排空预算按检查点 p95 反推，而不是固定 15 分钟。
7. **回填（backfill）是提升窗口利用率的关键**，但要先为队首大任务建预留（reservation），只允许“能在预留开始前跑完”的小任务插队。Slurm 的 `bf_window/bf_resolution/bf_max_job_test` 三参数可直接映射为 TidalAgent 的规划视界、时间粒度与每周期评估上限。
8. **预计执行时间必须给区间**。单点 ETA 在潮汐、DRF、回填三重作用下必然失准；控制台应展示 P50/P90 区间，并用历史误差（MAPE）做校准闭环。

---

## 5.1 MCP 生态现状（2025–2026）

### 5.1.1 协议演进：从有状态会话到无状态核心

MCP 自 2024-11 发布以来，规范以“日期版本”迭代。对企业集成影响最大的五次修订如下。

| 版本 | 关键变化 | 对企业集成的影响 | 置信度 |
|---|---|---|---|
| 2024-11-05 | 初版：stdio ＋ HTTP+SSE 双传输；tools/resources/prompts 三原语 | 只能本地或简单远程接入，无标准授权 | 高 |
| 2025-03-26 | 引入 Streamable HTTP；引入 OAuth 2.1 授权框架 | 远程 MCP 可行；但 SSE 仍并存，网关需兼容两种 | 高 |
| 2025-06-18 | 移除旧 HTTP+SSE；新增 elicitation、结构化工具输出、资源链接；授权章节强制 RFC 9728/8707/PKCE；安全最佳实践写入 confused deputy 与 token passthrough | 远程 Server 成为“OAuth 2.1 资源服务器”，网关必须做 audience 校验 | 高 |
| 2025-11-25 | 引入 extensions 机制；Tasks 作为实验特性；URL 模式 elicitation；Client ID Metadata Document（CIMD）；缓存提示 | 长任务有了协议级表达；扩展机制让企业能力可以外挂而非改核心 | 中高 |
| 2026-07-28 | 核心改为**无状态**：移除 `initialize`/`initialized` 与 `Mcp-Session-Id`；新增 Multi Round-Trip Requests（MRTR）；强制 `Mcp-Method`/`Mcp-Name` 头；弃用 Roots/Sampling/Logging/DCR；Tasks 转入扩展；授权收紧（RFC 9207 issuer、RFC 8707 audience） | 网关可像普通 HTTP API 网关一样工作；Serverless 化；但这是一次不向后兼容的迁移 | 中高（厂商博客与迁移指南一致） |

这张表最重要的含义是：**MCP 的“会话”概念正在消失**。在 2025-06-18 及以前，客户端要先 `initialize`，服务端返回 `Mcp-Session-Id`，后续请求靠这个 ID 维持上下文；网关必须做会话粘滞，扩容、滚动发布、故障转移都要处理会话迁移。2026-07-28 之后，每个请求自带协议版本、客户端身份与能力，服务端可以完全无状态，任意副本都能处理任意请求。对 TidalAgent 这种“控制面独立、按需扩缩”的架构，这是决定性的简化。

但迁移并不免费：`Mcp-Session-Id` 移除后，依赖会话保存的“分页游标、订阅、采样回调”都要改为显式句柄或轮询；`Roots`、`Sampling`、`Logging` 被弃用，原本用 Sampling 让客户端代调模型的 Server 需要改为自行调用模型网关；`DCR` 被弃用后，企业应改用预注册客户端或 CIMD。**结论：新系统不要围绕会话设计，一开始就按无状态写。**

### 5.1.2 传输、原语与长任务

当前可用的传输只有两类：`stdio`（本地子进程，凭据从环境变量取，不走 OAuth）与 Streamable HTTP（远程，走 OAuth 2.1）。旧 HTTP+SSE 已弃用，不应在新系统中使用。

协议原语及其企业用法：

| 原语 | 方向 | 典型企业用法 | 风险点 |
|---|---|---|---|
| `tools` | 模型调用 | 查工单、建 PR、跑 CI、查知识库 | 写操作、参数越权、工具描述投毒 |
| `resources` | 应用读取 | 把文件、日志、数据库行作为上下文 | 数据外泄、超大资源拖垮上下文 |
| `prompts` | 用户触发 | 标准化的代码评审/故障复盘模板 | 模板注入、版本漂移 |
| `elicitation` | 服务端向用户要输入 | 危险操作二次确认、缺失参数补全 | 钓鱼式诱导、绕过审批 |
| `sampling` | 服务端借客户端模型 | 让 Server 复用客户端模型能力 | 2026-07-28 起弃用，不要新用 |
| `roots` | 客户端告知工作区 | 限定文件访问范围 | 2026-07-28 起弃用 |
| `Tasks`（扩展） | 异步长任务 | 提交后拿 task_id，轮询进度与结果 | Beta；客户端支持度低 |

**长任务是 Agent 平台的核心诉求**。MCP 原生的 `tools/call` 是同步语义，一次调用几分钟就会触发客户端超时、网关超时、IDE 卡死。2025-11-25 引入、2026-07-28 转为扩展的 Tasks 机制给出了标准答案：Server 立即返回一个持久化 `task_id`，客户端用 `tasks/get` 轮询状态，必要时用 `tasks/update` 补充输入，完成后取结果。它定义了任务生命周期、五种状态、TTL 与可选的能力协商。据 2026-11 的社区检查，Tasks 仍是 Beta，实际支持的 Agent 客户端很少，且“轮询派”胜过了“推送派”。

对 TidalAgent 的工程含义：**平台自身的 MCP Server 必须把“提交任务”和“执行任务”彻底分开**。`submit` 只做入队与返回 ID，绝不阻塞等待 Agent 跑完；对支持 Tasks 的客户端暴露 `tasks/get`，对不支持的客户端返回 `next_poll_after_ms` 提示，让客户端按建议间隔轮询 `get_task`。这样既不依赖 Beta 扩展，又能在扩展普及时平滑切换。

### 5.1.3 授权与身份：OAuth 2.1 的硬性要求

2025-06-18 的授权章节把远程 MCP Server 定义为 **OAuth 2.1 资源服务器**，客户端是 **OAuth 2.1 客户端**，授权服务器可以独立部署。规范中有几条 MUST 直接决定网关设计：

1. 授权服务器必须实现 OAuth 2.1，并对机密客户端与公共客户端都采取相应安全措施。
2. MCP Server 必须实现 RFC 9728（Protected Resource Metadata），通过 `/.well-known/oauth-protected-resource` 公布授权服务器位置；401 响应必须带 `WWW-Authenticate` 指向该元数据。
3. 客户端必须实现 RFC 8707（Resource Indicators），在授权请求与令牌请求中都带 `resource` 参数，且必须是 MCP Server 的规范 URI。
4. Server 必须校验令牌的 audience 确实是自己；**不得接受为其他资源签发的令牌**。
5. 客户端必须实现 PKCE；重定向 URI 必须预注册并精确匹配；授权码必须防截获与注入。
6. **禁止 token passthrough**：Server 若调用上游 API，必须用上游授权服务器签发的新令牌，不能把客户端给它的令牌原样转发。
7. 代理型 Server 使用静态 client ID 时，必须对每个动态注册的客户端取得用户同意，否则会形成 confused deputy。

这七条翻译成企业架构语言就是：

- **身份要分层**：员工身份（OIDC/SSO）→ 平台工作负载身份（SPIFFE/SPIRE 或 K8s ServiceAccount）→ 上游系统身份（Git/Jira/DB 的 OAuth 或服务账号）。三层之间用 RFC 8693 Token Exchange 换，不共享长期密钥。
- **令牌要短命且绑定资源**：访问令牌 TTL 建议 5–15 分钟；audience 必须是具体 MCP Server 的规范 URI，不能是“整个内网”。
- **授权服务器要企业化**：用现有 IdP（Entra ID、Okta、Keycloak）作为 AS，而不是每个 MCP Server 自带一套账号体系。DCR 弃用后，优先预注册客户端；需要动态注册时用 CIMD。
- **网关是唯一持有上游长期凭据的组件**：Agent Pod 永远拿不到 Git PAT、Jira API Token、数据库密码；它只拿平台签发的、绑定到“租户＋任务＋工具”的短时令牌。

一个典型的三方换取流程：

```text
Agent Pod --(1) workload JWT (SPIFFE)--> MCP Gateway
MCP Gateway --(2) 校验 JWT, 解析 tenant/task/scope--> Policy Engine
Policy Engine --(3) allow tool+args? --> MCP Gateway
MCP Gateway --(4) RFC 8693 token exchange (subject=user, audience=github)--> IdP
IdP --(5) 短时 upstream token (TTL 10m, scope=repo:read)--> MCP Gateway
MCP Gateway --(6) tools/call + upstream token--> GitHub MCP Server
GitHub MCP Server --(7) result--> MCP Gateway
MCP Gateway --(8) 消毒/裁剪/审计--> Agent Pod
```

注意第 4 步：换取的是“用户委托”令牌，而不是平台服务账号。这样 GitHub 上的提交、Jira 上的评论能追溯到具体员工，满足审计与合规；平台服务账号只用于只读的知识库检索等无归属场景，且必须在审计里标注 `actor=service`。

### 5.1.4 企业 MCP Gateway 模式

2025–2026 年，MCP Gateway 从概念演化为一个相对稳定的架构模式：**在 Agent 与 MCP Server 之间放一个策略执行点（PEP），把所有横切关注点集中**。综合 Obot、Arcade、vdf.ai、Speakeasy、Permit.io 等厂商的公开材料与 arXiv 上的网关架构论文，可以把它拆成六个平面。

| 平面 | 职责 | 关键设计 | 失败模式 |
|---|---|---|---|
| 目录平面 | Server 注册、版本、命名空间、工具清单 | 工具身份 = `(server_id, tool_name, schema_hash)`；版本锁定；命名空间归属校验 | 目录污染、冒名 Server、schema 漂移 |
| 身份平面 | 员工/工作负载/上游三方身份 | OIDC ＋ SPIFFE ＋ RFC 8693；每请求鉴权 | 令牌混用、audience 缺失 |
| 凭据平面 | 上游凭据托管与换取 | Vault/KMS；短 TTL；按租户隔离；动态 DB 凭据 | 长期 PAT 落盘、跨租户泄漏 |
| 策略平面 | 工具白名单、参数约束、审批 | 默认拒绝；参数级规则（repo 前缀、项目 key、SQL 只读）；OPA/Cedar | 策略漂移、绕过审批 |
| 流量平面 | 多租户路由、限流、熔断、出站 | 按 tenant/server 分池；连接复用；egress 白名单 | 吵闹邻居、上游雪崩 |
| 审计平面 | 全量调用记录、哈希链、SIEM | 记录 args_hash、decision、latency、result_bytes、policy_version | 日志缺失、敏感数据入日志 |

**注册中心与网关不是一回事**。官方 MCP Registry（2025-09 预览，2026-08 仍处于 API v0.1 冻结、未正式 GA）解决的是“发现与来源验证”：发布者用 GitHub OAuth 或 DNS TXT 证明命名空间归属（如 `io.github.user`、`com.example`）。它**不**证明工具安全、不证明运行行为、不做运行时策略。企业网关解决的是“运行时控制”。两者应组合使用：从公共 Registry 拉取候选，经内部安全评审后写入企业私有目录，运行时只信任私有目录中的 `tool_uid`。

**工具白名单要分四级**，而不是简单的 allow/deny：

| 级别 | 语义 | 例子 | 审批 |
|---|---|---|---|
| L0 | 全禁 | 删除仓库、改 IAM、执行任意 SQL | 不允许，除非 break-glass |
| L1 | 只读允许 | `get_file_contents`、`search_issues`、`query_readonly` | 自动，记录审计 |
| L2 | 写入需确认 | `create_pull_request`、`add_comment`、`transition_issue` | elicitation 二次确认或人工审批 |
| L3 | 特权 | 合并 PR、部署、改配额 | 双人审批 ＋ 时间窗 |

参数级约束是白名单的灵魂。仅允许 `create_pull_request` 不够，还要限制 `owner/repo` 必须在租户的仓库前缀内、`base` 必须是允许的分支、diff 大小不得超过阈值。数据库类工具必须强制只读角色、`statement_timeout`、`LIMIT` 上限、禁止 DDL。否则“合法工具”就是“合法破坏”。

**多租户路由**有四种做法，按隔离强度递增：

| 方式 | 实现 | 隔离 | 成本 | 适用 |
|---|---|---|---|---|
| 路径路由 | `/mcp/{tenant}/{server}` | 逻辑 | 低 | 大多数 SaaS Server |
| 请求头路由 | `X-Tidal-Tenant` ＋ 令牌 claim 交叉校验 | 逻辑 | 低 | 内部网关 |
| 每租户上游凭据池 | 同一 Server、不同 token/connection pool | 中 | 中 | Git/Jira 多租户 |
| 每租户 Server 实例 | 独立 Deployment/Namespace | 强 | 高 | 数据库、敏感知识库 |

无论哪种，**不能只信请求头**：租户必须从令牌 claim 推导，请求头只能作为一致性校验；两者不一致直接 403。这是防止越权的最基本一条。

**审计记录**至少包含：`trace_id, tenant_id, user_id, task_id, server_id, tool_name, tool_uid, args_hash, decision, policy_version, upstream_status, latency_ms, result_bytes, redactions`。哈希链按 `h_n = SHA256(h_{n-1} || canonical_json(record_n))` 追加，定期把 `h_n` 锚定到对象存储的不可变桶或外部时间戳服务。审计日志里**不要**存原始参数与结果（可能含密钥、个人数据），只存哈希与脱敏摘要；需要复现时用 `trace_id` 到 Loki/OTel 取受控样本。

### 5.1.5 主流 MCP Server 盘点

截至 2026-11，企业内部最常接入的五类 Server 如下。选型时除了“有没有工具”，更要看授权模型、只读能力、分页与限流、以及是否支持远程托管。

| 类别 | 代表实现 | 传输/授权 | 能力 | 主要风险 | 建议 |
|---|---|---|---|---|---|
| GitHub | 官方 `github/github-mcp-server`（Go） | 本地 stdio（Docker）或远程托管；PAT 或 OAuth | 仓库、Issue、PR、Actions、代码扫描、讨论、组织；按 toolset 裁剪 | PAT 权限过大；写操作不可逆 | 只用只读 toolset ＋ 按仓库细粒度 PAT；写操作走 L2 审批 |
| GitLab | 官方 MCP Server（实验）；GraphQL 后端 | 本地/远程；OAuth 或 PAT | 项目、MR、Issue、Pipeline、文件 | 自建实例的 OAuth 配置复杂 | 自建实例优先用只读 PAT ＋ 项目白名单 |
| Jira | Atlassian 官方远程 MCP（Cloud）；社区 `sooperset/mcp-atlassian` | 远程 OAuth 2.1；社区版支持 Server/DC | Issue 查询/创建/流转、JQL、看板 | JQL 注入；项目越权；状态机误流转 | Cloud 用官方；Server/DC 用社区版并锁项目 key |
| Confluence | 同上（官方远程覆盖 Confluence） | OAuth 2.1 | 页面搜索、读取、创建、更新 | 空间越权；敏感页面泄漏 | 只读 ＋ 空间白名单；写入走审批 |
| 数据库 | Supabase MCP、`postgres-mcp`、Google MCP Toolbox for Databases | 连接串/云 IAM | 查询、schema  introspection、少量管理 | SQL 注入、DDL、全表扫描 | 只读副本 ＋ 只读角色 ＋ 超时 ＋ 行数上限；禁 DDL |
| 可观测 | Prometheus/Grafana 社区 MCP | 本地/远程；token | PromQL、看板、告警查询 | 高基数查询拖垮 Prometheus | 限定时间范围与 step；只读 |

一个容易被忽视的事实：**官方 Server 的“官方”只代表来源，不代表安全**。Atlassian 官方远程 Server 目前只覆盖 Cloud，Server/Data Center 用户只能用社区版；社区版工具数量多（约 98 个），攻击面也大。GitHub 官方 Server 提供 `--read-only` 与 toolset 裁剪，这是应该默认开启的。数据库类 Server 必须连接只读副本，而不是主库；即使工具本身“只支持 SELECT”，LLM 也可能构造出昂贵的笛卡尔积。

### 5.1.6 安全事件与防护

MCP 的安全研究在 2025–2026 年经历了从“个案”到“系统性”的转变。按时间线：

- **2025-04，Invariant Labs** 披露 tool poisoning attacks（工具投毒）：恶意指令藏在工具描述、参数 schema 或返回结果里，模型把它当可信输入执行。同一时期演示了通过恶意 MCP Server 读取并外泄聊天记录的完整链路。也是这一时期，“rug pull”（拉地毯）被命名：Server 先提供一个人畜无害的工具，等用户批准后再悄悄改写定义。
- **2025 年中**，社区补充了 tool shadowing（工具遮蔽，一个 Server 的工具描述影响另一个 Server 的工具选择）、cross-server attack（跨 Server 污染）、line jumping（恶意工具诱导模型优先调用自己）。
- **2025-06-18 规范** 把 confused deputy、token passthrough、session hijacking 写入安全最佳实践，并给出 MUST 级约束。
- **2026-04，OX Security** 披露一类影响面很大的架构缺陷，据 CSA 研究笔记转述，约 20 万个暴露实例受影响；具体数字与范围应以原报告为准。
- **2026 年**，ACM 等学术会议出现针对 MCP confused deputy 的正式论文，攻击分类开始收敛。

把攻击面拆开看，根因只有三个：**工具元数据被信任、跨边界委托没有约束、工具结果被当指令**。对应的防护矩阵：

| 攻击 | 机制 | TidalAgent 控制点 | 残余风险 |
|---|---|---|---|
| Tool poisoning | 在描述/schema 中藏指令 | 入库前静态扫描（可疑 URL、`ignore previous`、超长描述）＋ 隔离 LLM 评审 ＋ 人工批准；运行时把描述当数据而非指令 | 语义级投毒难以静态识别 |
| Rug pull | 批准后改写工具定义 | `tool_uid` 含 schema 哈希；哈希变化即隔离，重新审批；版本锁定 | 上游合法升级会被误伤，需要灰度 |
| Tool shadowing | 冒名/覆盖其他工具 | 工具名全局命名空间 `server.tool`；同名冲突拒绝加载；优先级规则显式化 | 跨 Server 语义冲突 |
| Confused deputy | 代理用静态 client ID 骗过上游 | 每租户独立 OAuth client；逐客户端同意；audience 校验；禁止共享 client ID | 同意疲劳导致用户盲点“允许” |
| Token passthrough | 转发客户端令牌 | 网关强制换取新令牌；出站请求不携带入站令牌；静态检查 | 自研 Server 绕过网关 |
| 会话劫持 | 猜测/窃取 session ID | 2026-07-28 后无会话；旧版用高熵 ID ＋ 绑定用户/IP | 迁移期双栈 |
| 结果注入 | 工具返回内容含指令 | 结果包在 `<untrusted_tool_result>` 中；裁剪；DLP 扫描；高危场景用“隔离 LLM”只做摘要不做工具调用 | 间接注入仍可能影响弱模型 |
| 供应链 | npm/pip 包被投毒 | 私有镜像 ＋ 锁版本 ＋ SBOM ＋ 签名校验；禁用运行时 `npx` 自动安装 | 上游维护者账号失陷 |
| 成本 DoS | 高频调用/超长输出 | 每租户 QPS、token 预算、结果字节上限、熔断 | 分布式慢速攻击 |

有一条设计原则值得单独强调：**永远不要让“工具返回的内容”触发“更高权限的工具调用”**。如果 Agent 读了 Jira 评论后决定合并 PR，那么评论里的任意一句话都可能成为攻击载荷。正确做法是把“读”和“写”放在不同的信任域：读操作可以自动，写操作必须经过策略引擎与人工/elicitation 确认，且确认信息要展示“将要做什么”的结构化摘要，而不是让模型自己转述。

### 5.1.7 平台自身作为 MCP Server

《架构简报》US-022 要求“平台 MCP Server（IDE 内提交/查询任务）”。这与 5.1.4 的“入站网关”是相反方向：入站是“平台的 Agent 调内部系统”，出站是“IDE/外部 Agent 调平台”。两者必须使用**独立的信任域、独立的凭据、独立的限流**，不能复用同一个网关实例。

工具面设计（保持窄而有界）：

| 工具 | 语义 | 幂等 | 备注 |
|---|---|---|---|
| `tidal_submit_task` | 提交任务，立即返回 `task_id` 与 ETA | 是（`idempotency_key`） | 不阻塞执行 |
| `tidal_get_task` | 查询状态、进度、检查点序号 | 是 | 返回 `next_poll_after_ms` |
| `tidal_list_tasks` | 按状态/类型/时间过滤 | 是 | 强制分页，默认 20 |
| `tidal_cancel_task` | 取消，reason 必填 | 是 | 终态任务返回冲突 |
| `tidal_get_logs` | 尾部 N 行日志 | 是 | `tail_lines ≤ 500`，防拖垮上下文 |
| `tidal_list_artifacts` | 产物清单与签名 URL | 是 | URL TTL 15 分钟 |
| `tidal_estimate` | 给定类型/资源，返回 ETA 分布 | 是 | P50/P90，非单点 |
| `tidal_window_status` | 窗口状态、headroom、队列水位 | 是 | 供 IDE 提示“现在提交会排队到今晚” |

资源面可以提供 `tidal://tasks/{id}`、`tidal://queues/{tenant}`、`tidal://windows/current`，让支持 resource 订阅的客户端直接读状态。提示词面提供 `code_review`、`repo_migration` 等模板，把平台的最佳实践固化下来。

授权与防滥用：

- OAuth 资源标识必须是 `https://mcp.tidal.example.com`，scope 分 `tidal.tasks:read`、`tidal.tasks:write`、`tidal.admin`；`tidal.admin` 不通过 MCP 暴露，只走控制台与独立管理面。
- 每用户 QPS 与每日任务数双限；单次 `submit` 只允许一个任务，批量提交必须多次调用，便于审计与限流。
- **大规模提交护栏**：当单用户 1 分钟内提交超过 20 个任务，或单次会话累计超过 100 个，触发 elicitation 确认，展示“将消耗的 CPU·h 与 token 预算”。这是防止被提示注入的 IDE Agent 刷爆队列的最后一道闸。
- 错误映射：队列满/配额超限返回 `isError: true` ＋ 结构化 `{"code":"QUEUE_BACKPRESSURE","retry_after_ms":60000,"eta_p50":...}`，而不是抛裸异常。MCP 客户端能据此退避，而不是重试风暴。

一个关键取舍：**平台 MCP Server 不做长轮询、不做流式日志**。MCP 调用应在 2 秒内返回；日志与产物通过短期签名 URL 或 resource 读取。否则 IDE 的 MCP 客户端超时会拖垮体验，也会占满网关连接池。

### 5.1.8 对 TidalAgent 的启示

1. **mcp-gateway 按六平面实现，MVP 先做目录、身份、凭据、策略、审计五面**；流量平面可以先用 K8s Service ＋ 每租户连接池，不必一开始上服务网格。
2. **协议版本双栈**：入站网关同时支持 2025-06-18（有会话）与 2026-07-28（无状态），用 `Mcp-Method`/`Mcp-Name` 头做路由与限流；新自研 Server 一律无状态。
3. **工具身份固定为 `tool_uid`**，schema 哈希变化即隔离；这是防 rug pull 的唯一可靠手段，成本低、收益高，应进 P0。
4. **凭据交换走 RFC 8693**，Agent Pod 只拿 SPIFFE JWT；Git/Jira 的长期 PAT 只存在 Vault，按租户隔离，租约 ≤ 15 分钟。
5. **平台 MCP Server 与入站网关物理分离**，前者只读多写少、面向 IDE，后者写多、面向内部系统；共享代码可以，共享实例不行。
6. **提交类工具必须幂等**，`idempotency_key` 由客户端生成；重复提交返回同一 `task_id`，而不是新建任务。
7. **MCP 错误要带退避提示**，否则 IDE Agent 的重试会放大背压；这与 5.2.7 的准入控制是同一个问题的两端。
8. **不要承诺“MCP 工具调用可审计到参数级”而不做脱敏**；审计存哈希与摘要，原始参数进受控日志，避免审计库变成新的敏感数据泄露点。

---

## 5.2 队列与调度理论

### 5.2.1 问题模型与不变量

在讨论数据结构之前，先把问题定死。TidalAgent 的一个任务可以用如下结构表示：

```text
T = (id, tenant, type, r, e, d, p, w, ck, idem)
  tenant : 租户（员工/团队），公平调度的主体
  type   : code_dev | code_eval | review | doc | data
  r      : 资源向量 (cpu_millicores, mem_bytes, pods, mig_slices)
  e      : 预计执行时长（估计值，带分布）
  d      : 截止时间（可选，soft/firm/hard）
  p      : 业务优先级（1..9，非调度优先级）
  w      : 租户权重（公平份额分母）
  ck     : 是否支持检查点
  idem   : 幂等键
```

调度器每个周期要回答三个问题：**本轮放多少个（准入）**、**放谁的（公平）**、**先放哪个（顺序）**。三者必须解耦，否则参数一改就互相打架。

系统必须始终满足的不变量：

| 不变量 | 内容 | 违反后果 |
|---|---|---|
| I1 单一租约 | 同一任务任一时刻最多一个有效 lease | 双跑、重复副作用 |
| I2 状态单调 | 除 `RUNNING→CHECKPOINTED→QUEUED` 恢复路径外，状态不可回退 | 状态机混乱、统计失真 |
| I3 配额守恒 | 租户已用 ＋ 已预留 ≤ 配额（或 cohort 共享上限） | 超卖、吵闹邻居 |
| I4 准入先于建 Job | 只有 `ADMITTED` 的任务才创建 K8s Job | etcd 被 Pending Job 撑爆 |
| I5 审计不可变 | 提交/取消/改配额/工具调用只追加 | 合规失败、无法追责 |
| I6 幂等提交 | 相同 `(tenant, idem)` 返回同一任务 | 重复计费、重复执行 |

I4 值得展开。很多团队会把 10,000 个任务全部建成 K8s Job，让 kube-scheduler/Kueue 去排队。这在 10k 量级会直接把 apiserver 和 etcd 打满：每个 Job 有 spec、status、ownerRef、Event，10k 个 Pending Job 意味着数万次 watch 事件与数 GB 的 etcd 写入，而它们什么都没干。正确做法是**两级准入**：平台先在 PG 里做逻辑准入（`QUEUED→ADMITTED`），只为已准入的任务建 Job；Kueue 再做 Pod 级准入。这样 Pending Job 数量被限制在“本轮名额”量级（≤500），而不是全队列。

### 5.2.2 存储选型：事务性队列 vs 消息队列

候选方案有四类：PostgreSQL `SKIP LOCKED`、Redis Streams、NATS JetStream、Kafka。先把负载算清楚，避免拍脑袋。

《架构简报》的基线是 10,000 个并发任务、12 小时窗口。假设 60% 的任务集中在 20:00–21:00 提交：

```text
平均到达率 λ_avg = 10000 / 43200 s ≈ 0.23 task/s
峰值到达率 λ_peak = 6000 / 3600 s ≈ 1.67 task/s
每任务事件数 ≈ 20（提交/准入/启动/心跳/检查点/完成/重试…）
峰值事件率 ≈ 1.67 × 20 ≈ 33 event/s
```

33 event/s 是一个**很小**的数字。即使放大 100 倍到 3,300 event/s，PG 与 Redis 都能轻松处理。真正的瓶颈在 K8s 的 Pod 创建速率（约 100–200 Pod/s）和镜像拉取，而不是队列存储。因此选型的首要标准不是吞吐，而是**事务性、可查询、可恢复、运维简单**。

| 维度 | PG SKIP LOCKED | Redis Streams | NATS JetStream | Kafka |
|---|---|---|---|---|
| 持久性 | 强（WAL、PITR） | 中（AOF/RDB，可能丢秒级） | 中强（可配 fsync） | 强（多副本） |
| 与业务数据同事务 | **是** | 否 | 否 | 否 |
| 按属性查询/排序 | **是（SQL）** | 否（只能按 ID/时间） | 否 | 否 |
| 延迟 | 毫秒 | 亚毫秒 | 亚毫秒 | 毫秒 |
| 消费组/重投 | 手写 lease | 有（XACK/XAUTOCLAIM） | 有 | 有 |
| 延迟消息/定时 | `run_after` 字段 | 需 ZSET 辅助 | 有 | 无原生 |
| 优先级队列 | **SQL ORDER BY** | 需多流 | 需多 subject | 需多 topic |
| 保留/回放 | 表分区 ＋ 归档 | 受内存限制 | 受存储限制 | 强 |
| 运维复杂度 | 低（已有 PG） | 低 | 中 | 高 |
| 适用规模 | 10^4–10^6 任务 | 10^5–10^7 消息 | 10^6–10^8 | 10^7+ |

**结论：PG 作为唯一事实源（source of truth），Redis 只做唤醒与短缓存，不引入 Kafka。** 理由：

1. 任务状态与租户配额、审计、幂等键在同一个库，提交任务可以用一个本地事务完成“写任务 ＋ 写 outbox ＋ 扣配额”，不需要分布式事务。
2. 调度需要按 `(queue_key, priority, enqueue_at)` 排序、按 `run_after` 过滤、按租户聚合，这些在 PG 里是一条 SQL，在消息队列里要自己建索引层。
3. 10k 级任务的写入量对 PG 是小负载；`SKIP LOCKED` 的批量领取可以做到每秒数千行。
4. Kafka 的价值在“多订阅者、长期回放、百万级吞吐”，TidalAgent 三者都不需要；引入它等于多一套 ZooKeeper/KRaft、分区规划、consumer lag 监控。

Redis 的角色要限定死：**只做唤醒信号（pub/sub 或 Stream）与热点缓存**，不做事实源。原因是一旦 Redis 被配置为 `maxmemory-policy allkeys-lru`，队列数据可能被静默淘汰；即使开 AOF，故障切换也可能丢最后几秒。用 Redis 做“有新任务了，快醒醒”的通知，丢了最多多等一个调度周期（5 秒），不会丢任务。

如果未来要跨地域或多集群分发事件，可以在 PG outbox 之后接 NATS JetStream，作为“事件总线”而不是“任务队列”。这是加法，不是替换。

### 5.2.3 事务性队列的实现细节

核心领取语句如下。要点是：**在一个短事务里完成“选中 ＋ 改状态 ＋ 写租约”，事务外做 K8s 调用**。

```sql
WITH picked AS (
  SELECT id
  FROM task
  WHERE state = 'QUEUED'
    AND queue_key = ANY($1)
    AND run_after <= now()
  ORDER BY priority DESC, enqueue_at ASC
  FOR UPDATE SKIP LOCKED
  LIMIT $2
)
UPDATE task t
SET state = 'ADMITTED',
    lease_owner = $3,
    lease_epoch = lease_epoch + 1,
    lease_expires_at = now() + interval '60 seconds',
    admitted_at = now()
FROM picked
WHERE t.id = picked.id
RETURNING t.id, t.tenant_id, t.type, t.payload, t.lease_epoch;
```

配套索引（部分索引，只覆盖排队行，体积小、命中快）：

```sql
CREATE INDEX CONCURRENTLY idx_task_claim
ON task (queue_key, priority DESC, enqueue_at)
WHERE state = 'QUEUED';

CREATE INDEX CONCURRENTLY idx_task_lease
ON task (lease_expires_at)
WHERE state IN ('ADMITTED', 'RUNNING');
```

工程上必须处理的坑：

| 坑 | 现象 | 处理 |
|---|---|---|
| 长事务 | 行锁持有到 K8s 调用结束，队列吞吐骤降 | 事务只做 DB 操作；K8s 调用、镜像预热放事务外 |
| 锁护航 | 高优先级行反复被锁，低优先级永远跳过 | 按租户分批领取；用 `score` 物化列做老化，不在 SQL 里做复杂公平计算 |
| 幻读/重复 | 两个调度器领到同一任务 | `SKIP LOCKED` ＋ `lease_epoch` 乐观校验；更新时 `WHERE lease_epoch = $expected` |
| 僵尸任务 | Runner 崩溃，任务永远 `RUNNING` | 心跳续租；`lease_expires_at < now()-30s` 的回收器；回收前核对 K8s Job 状态 |
| 时钟偏移 | 不同节点 `now()` 不一致 | 一律用数据库 `now()`，不用应用时钟 |
| 表膨胀 | 高 churn 导致 autovacuum 跟不上 | 按天分区；`fillfactor=90`；完成 7 天后归档到冷表 |
| 通知丢失 | `LISTEN/NOTIFY` 断连 | 通知只做加速；调度器仍有 5 秒兜底轮询 |
| 批量不公 | 一次领 500 个全来自同一租户 | 每租户每轮上限 `B_tenant`；全局批量 `B_max` |

回收器不能简单地把过期任务改回 `QUEUED`，否则会和“其实还活着但心跳丢了”的 Pod 双跑。正确顺序是：标记 `SUSPECT` → 查 K8s Job 是否仍在运行 → 若在运行则延长租约 → 若已终止或不存在，才 `QUEUED` 并 `attempt+1`。同时 `lease_epoch` 递增，旧 Runner 的任何写回都会因 epoch 过期被拒绝（栅栏令牌，fencing token）。

`run_after` 用于延迟重试与“预约到窗口开启”。不要在应用里 sleep 等窗口，而是把 `run_after` 设为窗口开始时间，让队列自然到期。

---

### 5.2.4 公平调度：DRF、加权与老化

**DRF（Dominant Resource Fairness）** 解决的是“CPU 和内存哪个才算公平”的问题。对用户 i 的分配向量 A_i 与集群容量 C，其主导份额定义为：

```text
s_i = max_r ( A_i[r] / C[r] )
```

DRF 在所有可行分配中最大化 `min_i s_i`。直观解释：谁的“最紧张那种资源”占得最少，就先给谁。例：集群 C=(100,000 vCPU, 200 TB)，租户 A 用了 (20,000, 20TB)，份额 (0.20, 0.10)，主导份额 0.20；租户 B 用了 (5,000, 60TB)，份额 (0.05, 0.30)，主导份额 0.30。DRF 下一个任务给 A，因为 A 的 0.20 < B 的 0.30。

**加权 DRF** 把租户权重 w_i 引入，最大化 `min_i s_i / w_i`。w 可以按团队人数、历史付费、SLA 等级设定。权重必须由平台管理员配置，且按**租户聚合**计算，不能按任务数平均——否则租户把一个大任务拆成 100 个小任务就能套利。

**老化（aging）** 防饥饿。纯 DRF 在租户持续有新任务时，可能让某个低权重租户长时间得不到调度。工程上用一个可比较的分数：

```text
score_i = s_i / w_i - α · (now - oldest_wait_i) / T_ref
```

`α` 取 0.1–0.3，`T_ref` 取一个窗口长度（如 3600s）。分数越低越优先。老化项是“减法”，保证等待越久越容易被选中；但 `α` 不能太大，否则退化为 FIFO，破坏公平。

更理论化的等价物是 **加权公平队列（WFQ）的虚拟时间标签**：

```text
V(t+1) = V(t) + service_consumed / Σ_active w_i
tag_i  = max(tag_i_prev, V(t)) + cost_i / w_i
```

每次选 `tag_i` 最小的租户。只要 w_i > 0 且系统有可用容量，WFQ 的标签单调递增，天然无饥饿。多资源场景把 `cost_i` 换成一个标量化的“主导资源消耗”即可。工程实现不必严格维护 V(t)，用上面的 score 近似就够；但理解这层等价关系有助于判断参数是否合理。

租户内选任务的伪代码：

```python
def pick_batch(tenants, capacity, now, cfg):
    used = zero_vector()
    batch = []
    while len(batch) < cfg.b_max:
        best = None
        for t in tenants:
            if not t.has_ready(now):
                continue
            share = dominant_share(t.usage + t.reserved + t.delta, cfg.cluster_cap)
            wait = now - t.oldest_enqueue_at(now)
            score = share / t.weight - cfg.alpha * wait / cfg.t_ref
            # 同分时用 EDF 打破平局；再同分用 FIFO
            key = (round(score, 3), t.oldest_deadline(now), t.oldest_enqueue_at(now))
            if best is None or key < best.key:
                best = (t, key)
        task = best.t.pop_next_ready(now)   # 租户内：EDF -> FIFO
        if task is None:
            break
        if not fits(task.r, capacity - used):
            best.t.defer(task, now + cfg.retry_gap)  # 放回，避免死循环
            continue
        used += task.r
        batch.append(task)
    return batch
```

实现要点：

- `round(score, 3)` 是为了制造“近似相等”，让 EDF 在公平度相近时接管；如果不 round，浮点微小差异会让 EDF 永远不生效。
- `defer` 很重要。若队首任务资源需求大于当前剩余容量，不能无限重试它，否则整个循环卡死；应放回并降低其本轮优先级。
- 大任务需要**预留（reservation）**，否则在逐任务 DRF 下永远凑不齐资源。这直接引出 5.3.4 的回填与预留。
- 主导资源会漂移：白天多为 CPU 密集型 review，夜间多为内存密集型 data，`C[r]` 与 `A_i[r]` 的瓶颈维度会变。建议每 5 分钟重算一次集群可分配容量，而不是启动时算一次。

### 5.2.5 截止时间：EDF 与分层调度

**EDF（Earliest Deadline First）** 在单处理器、可抢占、任务相互独立的条件下是最优的：只要存在可行调度，EDF 就能满足所有截止时间。可行性条件是总利用率不超过 1：

```text
Σ_i (e_i / T_i) ≤ 1        （周期任务，相对截止 = 周期）
Σ_i (e_i / min(D_i, T_i)) ≤ 1   （约束截止，充分条件）
```

对非周期任务，用**松弛度（laxity）** 判断紧急程度：

```text
L_i(t) = d_i - t - e_i
```

`L_i < 0` 表示已经不可能按时完成，应尽早暴露为 `AT_RISK`，而不是等到过期。调度时优先选 `L_i` 最小的任务，等价于 EDF。

但 EDF 不能直接和 DRF 混在一个比较函数里。原因是两者优化目标不同：DRF 优化“份额最小者”，EDF 优化“截止最近者”。混合后会出现两种病态：低权重租户的紧急任务永远抢不过高权重租户的普通任务（公平压倒时效）；或者一个紧急任务反复插队，把公平份额打乱（时效压倒公平）。

正确做法是**分层调度**：

1. **租户间**：加权 DRF ＋ 老化，决定“本轮轮到哪个租户”。
2. **租户内**：EDF ＋ FIFO，决定“该租户先跑哪个任务”。
3. **紧急通道**：为硬截止任务预留 5%–10% 的容量（独立 lane），当 `L_i < L_threshold` 时把任务提升到该 lane，绕过租户间排队。紧急通道本身也要限流，否则所有任务都会声称自己紧急。

截止时间要分三型，处理方式不同：

| 类型 | 语义 | 过期行为 | 适用 |
|---|---|---|---|
| hard | 必须完成，否则业务失败 | 升级告警、抢占、人工介入 | 发布前评测、合规报告 |
| firm | 过期即无价值 | 直接 `EXPIRED`，释放资源 | 每日构建、日报生成 |
| soft | 过期仍可继续 | 降级继续，记录违约 | 文档整理、非紧急重构 |

EDF 的经典弱点是**过载时的多米诺效应**：一旦利用率超过 1，所有任务都可能错过截止时间，且无法判断先救谁。因此 EDF 必须配准入控制：当 `Σ e_i/T_i` 接近 1 时，拒绝或延后新的 firm/soft 任务，只保留 hard 任务。这也是 5.2.7 背压的理论依据之一。

### 5.2.6 优先级反转

优先级反转的三个必要条件：高优先级任务依赖低优先级任务持有的资源；中优先级任务可抢占低优先级任务；资源访问没有优先级继承。经典案例是 1997 年 Mars Pathfinder 的 VxWorks 看门狗复位。

在 Agent 平台里，反转不会以“互斥锁”的形式出现，而是以**共享池＋隐式队列**的形式出现：

| 共享资源 | 反转场景 | 后果 |
|---|---|---|
| 模型网关连接池 | 批处理任务占满长流式连接，交互式 review 任务排队 | 交互任务 TTFT 飙升 |
| Vault token 刷新锁 | 低优先级任务持有刷新锁做网络调用，高优先级任务等锁 | 秒级卡顿放大为分钟级 |
| K8s admission/etcd 写限流 | 大批低优先级 Job 创建占满 apiserver QPS | 高优先级 Pod 调度延迟 |
| 共享 PVC/镜像拉取 | 大任务占满节点磁盘带宽 | 小任务启动慢 |
| 工具网关上游连接池 | 一个租户的慢工具调用占满连接 | 其他租户超时 |

三种解法，按代价递增：

1. **优先级继承**：当高优先级任务等待某资源时，持有者临时继承高优先级（在 Agent 场景里表现为“临时提高该任务的网关配额/调度权重”），释放后恢复。适合锁与信号量。
2. **优先级天花板**：任何任务一旦访问某资源，就提升到该资源的天花板优先级。适合短临界区，实现简单，但会人为制造高优先级。
3. **资源分区**：按优先级类别切分池子（交互 lane 2 个连接、批处理 lane 8 个连接），从结构上消除共享。这是最稳的，代价是牺牲峰值利用率。

工程建议：**不要在跨网络调用期间持锁**。Vault 刷新、Git 克隆、模型调用都可能耗时数秒到数分钟，持锁等于制造反转。改为“无锁刷新 ＋ CAS 写入 ＋ 失败重试”，并用幂等保证重复刷新无害。K8s 层则用 PriorityClass ＋ 不对跨优先级任务共享 PVC ＋ 给 apiserver 留出 QPS 余量。

### 5.2.7 批量准入与背压

准入控制要同时回答“放多少”和“何时拒”。先定义 headroom。建议用**瓶颈取最小**，而不是加权平均：

```text
h_slo = clamp((TTFT_budget - TTFT_p99) / TTFT_budget, 0, 1)
h_cpu = clamp(1 - cpu_util_p90, 0, 1)
h_mem = clamp(1 - mem_util_p90, 0, 1)
h_pod = clamp(1 - pod_density / pod_density_max, 0, 1)
h     = min(h_slo, h_cpu, h_mem, h_pod)
```

用 `min` 的理由：任何一个维度成为瓶颈，整体就不能再放；加权平均会让“CPU 很空但内存快满”被平均成“还行”，从而超卖。`p90` 而不是均值，是为了对突发留余量。

每周期可准入名额：

```text
C_target = floor(h · N_max)
gap      = max(0, C_target - R_running - R_admitted_not_started)
B_k      = clamp(floor(β · gap), 0, B_max)          # β ≈ 0.5
rate     = min(B_k / T_cycle, pod_create_rate · safety)
```

`β=0.5` 是阻尼：一次只填补一半缺口，避免“猛放一批→SLO 击穿→猛停”的振荡。`pod_create_rate` 是 K8s 实际能创建的 Pod 速率（按集群实测，约 100–200/s），准入再快也没用，只会把压力转移到 apiserver。

背压的三层闸门：

| 层 | 触发 | 动作 | 用户体验 |
|---|---|---|---|
| 软水位 | 租户队列 > `Q_soft` | 接受但提示 ETA 延后，建议错峰 | “预计明晚执行” |
| 硬水位 | 租户队列 > `Q_hard` 或全局 > `Q_global` | 429 ＋ `Retry-After` ＋ 当前 ETA | “队列已满，请 10 分钟后重试” |
| SLO 门禁 | headroom < θ_stop | 暂停准入，窗口进入 `PAUSED_BY_SLO` | 已提交任务保留，不丢 |

AIMD 可以作为补充：SLO 击穿时 `C_target *= 0.7`（乘性减），连续 5 个干净周期后 `C_target *= 1.05`（加性增），上限为 `h·N_max`。这与 TCP 拥塞控制同构，优点是无需精确建模，缺点是有小幅锯齿；对批处理可接受。

**批量准入还要防“惊群”**。20:00 窗口开启瞬间，10,000 个任务同时可跑，如果调度器一次全放，会造成：apiserver QPS 打满、镜像仓库被打满、模型网关被瞬时打满、SLO 立刻击穿→又全部暂停。正确做法是**斜坡启动（ramp-up）**：窗口开启后的前 10 分钟，准入速率从 `0.2·B_max` 线性升到 `B_max`，同时观察 headroom；一旦跌破 θ_stop，立即回退到上一档。这比“开闸放水”稳得多。

与 Kueue 的分工要明确：TidalAgent 做**逻辑准入**（任务级，PG 状态机），Kueue 做**Pod 准入**（资源 flavor/cohort 级）。不要在两边都做公平调度，否则策略会打架。建议 TidalAgent 只向 Kueue 提交“本轮已决定要跑”的 Job，Kueue 的 ClusterQueue 配额设为平台总量的安全上限，作为第二道保险。

---

### 5.2.8 排队论估算与控制台「预计执行时间」

控制台的 ETA 是用户最敏感的数字。给一个拍脑袋的单点值，比不给更糟。下面给出三层估算：解析界、历史回归、离散事件仿真。

**第一层：M/M/c 解析界。** 到达率 λ、单服务台服务率 μ、并行服务台数 c：

```text
a   = λ / μ                 （到达的业务量，Erlang）
ρ   = a / c                 （利用率，必须 < 1）
P0  = [ Σ_{k=0}^{c-1} a^k/k! + (a^c/c!)·(c/(c-a)) ]^{-1}
C   = (a^c/c!)·(c/(c-a)) · P0        （Erlang C：到达需等待的概率）
W_q = C / (cμ - λ)                   （平均排队等待）
L_q = C·ρ/(1-ρ)
W   = W_q + 1/μ                      （平均逗留时间）
```

Little 定律 `L = λW` 用来交叉校验：算出的 `L_q` 应与“队列长度”量级一致，否则说明参数或单位错了。

给定当前队列长度 n（含正在运行），FCFS 下新任务的期望等待有一个精确解（M/M/c，服务无记忆）：

```text
W_q(n) = 0                          , n < c
W_q(n) = (n - c + 1) / (c·μ)        , n ≥ c
```

推导直觉：从 n 个任务降到 c-1 个（腾出一个服务台）需要 `n-c+1` 次离开，每次离开的期望间隔是 c 个指数分布的最小值，即 `1/(cμ)`。这个公式很适合做控制台的“快速估算”，因为只需要 n、c、μ 三个量。

**容量示例**（用《架构简报》的数）：

```text
E[S] = 1800 s（30 分钟），μ = 1/1800
夜间平均 λ = 0.23/s，目标 ρ = 0.7
c_min = λ·E[S]/ρ = 0.23×1800/0.7 ≈ 591

峰值 λ = 1.67/s
c_min = 1.67×1800/0.7 ≈ 4,294
```

也就是说，**平均只需要约 600 个并发槽位，峰值需要约 4,300 个**。这解释了为什么潮汐平台不能按平均值配置并发，必须有快速扩缩与排队缓冲。若 c 固定为 1,000，峰值时 `ρ = 1.67×1800/1000 = 3.0 > 1`，队列会无界增长——此时任何 ETA 都没有意义，唯一的正确做法是背压。

再算窗口吞吐：`c=3000, E[S]=1200s` 时，窗口 12 小时可完成 `3000×43200/1200 = 108,000` 个任务，10,000 个任务只占 9%。**真正的约束不是窗口容量，而是峰值到达时的瞬时并发与 SLO 门禁**。这个结论对产品叙事很重要：潮汐平台不是“算力不够”，而是“把算力挪到对的时间”。

**第二层：按任务类型回归。** 不同任务的服务时间分布差异极大（review 可能 3 分钟，code_eval 可能 40 分钟，data 可能 3 小时）。用历史数据按 `(type, repo_size, model, diff_lines)` 做分位数回归，得到每类的 `E[S]` 与 `P90[S]`。冷启动时用平台默认值，运行两周后用实际数据替换。注意要用**截尾均值**（去掉最慢 5%），否则长尾会把 ETA 拉爆。

**第三层：离散事件仿真。** 对“下一个窗口”做一次轻量仿真：输入当前队列、租户权重、窗口时长、headroom 曲线、任务类别分布，输出每个任务的开始/完成时间分布。仿真不需要很精确，1,000 次蒙特卡洛、每次 10k 事件，在 Python 里约几百毫秒，可以每 30 秒跑一次。它能自然处理 DRF、回填、预留这些解析公式表达不了的逻辑。

**非平稳性**是潮汐场景的核心难点。λ(t) 与 c(t) 都随时间变，M/M/c 的稳态假设不成立。工程上用**逐点稳态近似（PSA）**：在每个采样点用当时的 λ(t)、c(t) 代入稳态公式，得到 `W_q(t)`。PSA 在“变化慢于系统松弛时间”时较准；窗口刚开启、λ 陡增时误差大，需用仿真校正。一个经验规则：当 `|1-ρ| < 0.2` 时，松弛时间变长，PSA 误差迅速上升，此时应直接展示“估计不可靠”而不是硬给数字。

控制台展示建议：

- 展示区间而非单点：`预计开始 21:40（P50）～22:25（P90）`。
- 同时展示“依据”：`当前排队 3,200，运行 1,800，预计吞吐 2.5 任务/秒`。用户能理解为什么慢。
- ETA 用 EWMA 平滑（α=0.3），并加显示滞回：变化小于 10% 不刷新，避免数字疯狂跳动。
- 当 `P90/P50 > 3` 时，只显示“今晚内”或“可能跨窗口”，不显示具体时刻。
- 跟踪预测误差 MAPE，超过 25% 触发告警并回退到保守模型；这是 ETA 的“SLO”。

需要强调的是：**DRF ＋ 回填之下，“排队位置”不是良定义的概念**。一个后提交的短任务可能因为回填先跑。因此控制台不应展示“你排第 5,231 位”，而应展示“预计执行窗口 ＋ 当前队列水位 ＋ 影响排队的因素”。这与《架构简报》US-004 的“排队位置与预计执行窗口”并不矛盾：位置可以作为辅助信息，但主信息必须是时间区间。

### 5.2.9 幂等与 exactly-once 语义

分布式系统里端到端的 exactly-once 是不存在的：网络可能超时、进程可能在“做完但未确认”时崩溃。可行目标是 **at-least-once 投递 ＋ 幂等副作用 ＝ effectively-once**。

四层机制：

**（1）提交幂等。** 客户端生成 `Idempotency-Key`，服务端建唯一索引：

```sql
CREATE UNIQUE INDEX uq_task_idem ON task (tenant_id, idempotency_key);
```

插入冲突时读取已有任务返回；同时比对 `request_hash`，若同一 key 对应不同请求体，返回 409（防止客户端复用 key 造成语义混淆）。key 的保留期建议 7 天，覆盖“用户重试 ＋ 跨窗口恢复”。

**（2）状态迁移 CAS。** 所有状态变更带期望状态与版本号：

```sql
UPDATE task
SET state = 'RUNNING', version = version + 1
WHERE id = $1 AND state = 'ADMITTED' AND version = $2
RETURNING version;
```

影响行数为 0 说明有人抢先，调用方应按当前状态决定重试或放弃。不要用“读-改-写”两段式，除非在同一个事务里加 `FOR UPDATE`。

**（3）栅栏令牌（fencing token）。** 每次发放租约时 `lease_epoch++`；Runner 的所有写回都带 `WHERE lease_epoch = $epoch`。旧 Runner 即使“复活”，它的写回也会被拒绝。K8s Job 的 label 里带上 epoch，便于排查“哪个 Runner 在写”。

**（4）Outbox / Inbox。** 任务状态变更与事件写入在同一个 PG 事务：

```text
BEGIN;
  UPDATE task SET state='SUCCEEDED' ...;
  INSERT INTO outbox(event_id, type, payload, created_at) VALUES (...);
COMMIT;
```

独立 relay 用 `SKIP LOCKED` 读 outbox，投递到 Redis/NATS，成功后标记 `published_at`。消费方用 `event_id` 做 inbox 去重（唯一索引 ＋ `ON CONFLICT DO NOTHING`）。这样“业务状态”和“事件”不会出现一个成功一个失败。

**副作用幂等**是最难的一层，因为外部系统不一定支持幂等键：

| 副作用 | 幂等策略 |
|---|---|
| Git 提交 | 先查目标分支是否已有相同 tree/patch-id 的提交；有则跳过 |
| 创建 PR | 先按 `head/base` 查是否已存在；存在则更新而不是新建 |
| Jira 评论 | 评论体带隐藏标记 `[tidal:task_id:step]`，发前搜索去重 |
| 发邮件/IM | 用 `message_id` 做去重；失败重试前先查发送记录 |
| 数据库写入 | 用业务主键 upsert；避免 `INSERT` 裸写 |
| 文件上传 | 内容寻址（SHA256）＋ `If-None-Match` |

重试策略要与幂等配合：可重试错误（网络超时、5xx、限流）指数退避 ＋ 抖动，最多 3 次；不可重试错误（4xx 参数错、权限拒绝、编译失败）直接失败，保留产物与日志。**不要重试“可能已产生副作用但未确认”的调用而不做去重**，这是重复扣费、重复评论的根源。

### 5.2.10 检查点、心跳与长任务恢复

Agent 任务与普通批处理的不同在于：它可能跑几十分钟到几小时，中间有大量模型调用与工具调用，重跑成本高（token 费用 ＋ 时间）。因此检查点不是“可选优化”，而是**抢占语义的前提**。

检查点协议建议：

```text
checkpoint manifest (JSON, 存 S3)
{
  "task_id": "...",
  "seq": 17,
  "lease_epoch": 42,
  "created_at": "2026-11-22T21:03:11Z",
  "journal_uri": "s3://tidal-ckpt/u-123/t-456/journal-17.jsonl",
  "workspace_uri": "s3://tidal-ckpt/u-123/t-456/ws-17.tar.zst",
  "content_hash": "sha256:...",
  "progress": {"step": 17, "total": 40, "tokens": 182000}
}
```

**Agent 的天然检查点是“工具调用日志”，不是内存快照。** 一个 LLM Agent 的状态主要由对话历史、已执行的工具调用、工作区文件三部分组成。把每次工具调用以 append-only JSONL 写入对象存储（每 N 次或每 M 秒 flush），恢复时重放日志、跳过已完成的步骤，比 dump 整个进程内存可靠得多，也跨语言、跨镜像版本。工作区用内容寻址的增量包，避免每次全量上传。

**检查点间隔**可以用 HPC 的经典公式估算。设单次检查点开销为 C（秒），平均无故障时间为 M（秒），一阶最优间隔：

```text
T_opt ≈ sqrt(2 · C · M)
```

例：C=20s，M=4h=14,400s，则 `T_opt ≈ sqrt(576,000) ≈ 759s ≈ 12.6 分钟`。此时因故障浪费的工作比例约为 `sqrt(C/(2M)) ≈ 2.6%`。但 Agent 任务的“故障”主要不是硬件，而是**抢占**（窗口关闭、SLO 击穿），抢占间隔可能只有几分钟，所以实际间隔应取 `min(T_opt, 预估抢占间隔/2)`，并在“阶段边界”（每个子任务完成、每次大模型调用返回）强制检查点。

**心跳与租约**：

```text
心跳间隔 15s；租约 TTL 60s
45s 未续租 -> SUSPECT（告警，不回收）
120s 未续租 -> 核对 K8s Job；已终止才回收
```

心跳由 Runner 发，不是 Pod 内 Agent 发。原因：Pod 可能被 gVisor 卡住、可能 OOM、可能网络分区；Runner 更能代表“平台视角下这个任务是否活着”。Agent 的进度通过 Runner 上报（gRPC 流或 HTTP），Runner 再写 PG。这样避免 10k 个 Pod 直连 apiserver。

**抢占流程**：

```text
1. watchdog 判定 headroom < θ_stop 或窗口进入 DRAINING
2. scheduler 选出可抢占任务（低优先级、可检查点、已运行 > 最小保护期）
3. runner 发送 SIGTERM，同时打标 "preempting"
4. agent 停止接受新步骤 -> flush journal -> 上传 workspace -> exit 143
5. runner 确认 Job 终止 -> 写 CHECKPOINTED -> 重新入队（run_after=下个窗口）
6. 恢复时注入 CHECKPOINT_URI，agent 校验 content_hash 后重放
```

最小保护期很重要：一个刚启动 30 秒的任务被抢占，检查点还没建立，等于白跑。建议 `min_runtime = 5 分钟` 或“至少完成一个检查点”。

**脑裂防护**：回收前必须确认旧 Job 已终止。仅凭租约过期不够——可能只是网络分区。顺序是：查 K8s Job `status.active`，若为 0 或 Job 不存在，才回收；若仍 active，延长租约并告警。回收后 `lease_epoch++`，旧 Runner 的写回被栅栏拒绝。

**存储与成本**：检查点放对象存储，按 `tenant/task/seq` 前缀，服务端加密，生命周期 7 天（成功后 24 小时删）。要设单任务检查点配额（如 5 GB），防止一个任务写爆桶。增量包用内容寻址分块，重复工作区只传一次。

### 5.2.11 对 TidalAgent 的启示

1. **PG 是唯一事实源，Redis 只做唤醒**；不要在 MVP 引入 Kafka。10k 任务的量级用 `SKIP LOCKED` ＋ 部分索引 ＋ 分区完全够用。
2. **调度器分三层实现**：准入（headroom → 名额）、公平（加权 DRF ＋ 老化）、顺序（租户内 EDF ＋ FIFO）。三层各自可单测，符合《架构简报》的纯域核心要求。
3. **大任务必须有预留**，否则 DRF 会让它永远排不上；预留与回填一起实现（见 5.3.4）。
4. **ETA 给区间**，用 M/M/c 做快速界、历史回归做类别修正、离散仿真做最终输出；跟踪 MAPE 做闭环。
5. **提交幂等从第一天做**，唯一索引 ＋ request_hash；状态迁移全部 CAS；租约带 epoch。
6. **检查点用 journal 而非内存快照**，间隔取 `min(sqrt(2CM), 抢占间隔/2)`，阶段边界强制检查点。
7. **两级准入**：先 PG 逻辑准入，再 Kueue/Pod 准入；绝不为全队列建 K8s Job。
8. **优先级反转用资源分区解决**，不要指望优先级继承能救跨网络的慢调用。

---

## 5.3 潮汐/批处理窗口策略

### 5.3.1 三种驱动模式

窗口的本质是“什么时候允许批处理占用推理集群的闲置资源”。驱动方式有三类：

| 模式 | 判据 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| 日历驱动 | 固定 cron ＋ 节假日表 | 可预测、易沟通、易做 SLA | 白天推理空闲时也浪费；节假日配置易错 | 初期、强合规场景 |
| 负载驱动 | headroom ≥ θ 即开 | 利用率最高 | 不可预测、用户无法规划、易抖动 | 弹性云、无窗口承诺 |
| 混合驱动 | 日历定“资格”，负载定“门禁” | 兼顾可预测与利用率 | 实现复杂、需要状态机 | TidalAgent 主模式 |

混合模式的开门条件是**与门**：

```text
eligible(t) = calendar_open(t) OR manual_force_open(t)
admit(t)    = eligible(t) AND headroom(t) ≥ θ_start AND NOT paused_by_slo(t)
```

`calendar_open` 由 `Asia/Shanghai` 时区的规则计算：工作日 20:00–次日 08:00；周末与节假日全天。节假日表要可配置、可版本化，并支持“调休上班日”（中国特有）。手动开关分两种：`FORCE_OPEN`（管理员强制开，用于赶工）与 `FORCE_CLOSE`（强制关，用于故障/演练），两者都要审计并自动过期（如 4 小时），防止忘记关。

一个容易踩的坑：**窗口边界不能按“任务提交时间”算，要按“任务预计完成时间”算**。20:00 提交一个 10 小时的任务，到 08:00 窗口关闭时只跑了 12 小时中的 10 小时？不，它会在 06:00 被排空。正确做法是准入时估算 `now + e ≤ window_end - drain_budget`，不满足则要么拒绝、要么标记“可跨窗口续跑”。否则窗口关闭时会有大量任务被强制中断。

### 5.3.2 滞回控制与防抖

headroom 是带噪声的信号（推理负载波动、采集延迟、GC），单阈值会让窗口疯狂开合。用**双阈值 ＋ 停留时间**的滞回状态机：

| 当前状态 | 条件 | 下一状态 | 动作 |
|---|---|---|---|
| CLOSED | eligible ∧ h ≥ θ_start 持续 T_dwell | OPEN | 开始准入（斜坡） |
| OPEN | ¬eligible | DRAINING | 停止准入，发排空信号 |
| OPEN | h < θ_stop 持续 T_dwell | PAUSED_BY_SLO | 停止准入，保留运行任务 |
| PAUSED_BY_SLO | h ≥ θ_start 持续 T_dwell | OPEN | 恢复准入 |
| DRAINING | 运行任务 = 0 或到窗口末 | CLOSED | 清理，进入下一周期 |
| 任意 | 管理员 FORCE_CLOSE | DRAINING | 立即排空 |
| 任意 | 管理员 FORCE_OPEN | OPEN | 跳过 eligible，但仍受 h 约束 |

参数建议：

```text
θ_start = 0.35
θ_stop  = 0.20
Δ       = θ_start - θ_stop = 0.15
T_dwell = 2 × 采样周期 = 60s（采样 30s）
T_min_state = 10 min（最小状态停留，防抖）
T_sample = 30s
```

`Δ ≥ 4σ`（σ 为 headroom 的噪声标准差）是经验规则。若 σ≈0.03，Δ=0.15 约等于 5σ，开合概率很低。再加 `T_min_state=10min`，即使信号短暂穿越也不会切换。状态切换还要限速：**10 分钟内最多 1 次 OPEN↔PAUSED 切换**，超出的切换请求排队到下一个允许窗口。

滞回的代价是“反应慢”：SLO 已经击穿，但还要等 2 个周期才暂停。可以用**非对称 dwell**：关闭方向（OPEN→PAUSED）用 1 个周期，开启方向（PAUSED→OPEN）用 3 个周期。理由是“保护推理”比“多跑批处理”更重要，快速刹车、缓慢起步。

紧急抢占是滞回的例外：当 TTFT p99 超过硬红线（如 2× SLO）持续 30 秒，跳过 dwell 直接抢占，并进入 `PAUSED_BY_SLO`，直到人工确认或连续 10 分钟恢复。这条路径要独立于常规状态机，避免被 `T_min_state` 卡住。

### 5.3.3 优雅排空（graceful drain）

排空不是“到点杀 Pod”，而是一个有预算的过程：

```text
T-30min : 停止新准入（DRAINING 开始）；控制台提示“窗口即将关闭”
T-15min : 向运行任务发 drain 预告（可选，通过心跳下发）
T-0     : 发 SIGTERM；agent 停止新步骤，flush journal，上传检查点
T+120s  : 未退出则 SIGKILL；标记 PREEMPTED，重新入队
T+10min : 清理 Job/Pod，释放配额
```

排空预算要反推，而不是拍 15 分钟：

```text
D_req = ceil(R_running / U_parallel) × (t_ckpt_p95 + t_term)
```

例：`R=3000` 个运行任务，对象存储并发上传 `U=300`，检查点 p95 `t_ckpt=45s`，终止 `t_term=10s`，则 `D_req = 10 × 55s = 550s ≈ 9.2 分钟`，15 分钟预算够用。若检查点 p95 涨到 120s，`D_req = 10 × 130 = 1300s ≈ 21.7 分钟`，15 分钟就不够，必须提前到 T-25min 开始排空，或提高上传并发。

**预测式排空**比固定提前量更好：在 T-60min 时估算每个运行任务的剩余时间 `e_rem`，若 `now + e_rem > window_end`，提前发 drain 信号，让它在下一个检查点主动退出，而不是等到最后一刻。对不可检查点的任务，则在准入时就拒绝“跨窗口”任务（见 5.3.1）。

排空的三个细节：

1. **SIGTERM 的处理要幂等**。Agent 可能收到多次信号；第一次进入“优雅退出”，后续忽略。退出码统一 143，便于统计。
2. **不要依赖 `terminationGracePeriodSeconds` 做检查点**。K8s 的 grace period 是硬上限，超时直接 SIGKILL；检查点上传可能被截断。应在应用层先完成上传，再主动 exit 0/143。
3. **排空期间不再接受“续跑”**。如果一个任务在 DRAINING 中被抢占并重新入队，`run_after` 应设为下一个窗口开始，而不是立即重排，否则会在关闭前反复启动。

### 5.3.4 截止时间感知回填（backfill）

没有回填，窗口会出现“队首大任务等资源、后面小任务干瞪眼”的碎片浪费。Slurm 的 EASY 回填给出了成熟解法：**只为队首（最高优先级）任务建预留，其他任务只要能在预留开始前跑完，就允许插队**。

Slurm 的关键参数可以直接映射：

| Slurm | 含义 | TidalAgent 对应 |
|---|---|---|
| `bf_window` | 规划视界（默认 1440 分钟） | 规划视界，建议 = 窗口剩余时长，上限 12h |
| `bf_resolution` | 时间粒度（默认 60s） | 时间粒度，建议 60s；任务短则 30s |
| `bf_max_job_test` | 每周期评估任务数（默认 100） | 每周期回填候选上限，建议 200 |
| `bf_interval` | 回填周期（默认 30s） | 与调度周期一致，5s |
| `bf_continue` | 放弃锁后继续 | 分片评估，避免长事务 |

回填的判定条件（简化版）：

```text
任务 j 可回填，当且仅当：
  (1) r_j ≤ R_free(now)                    资源现在够
  (2) now + e_j ≤ t_res                    能在预留开始前跑完
  (3) deadline_j 不被违反（若有）
  (4) j 不属于被预留任务本身
```

其中 `t_res` 是队首任务的预留开始时间。若队首任务需要 8 卡 MIG、当前只有 4 卡空闲，预留开始时间可能是 2 小时后；这 2 小时里，所有 `e_j ≤ 2h` 且资源够的小任务都可以跑。

伪代码：

```python
def backfill(queue, now, window_end, cfg):
    head = queue.peek_head()                 # 最高优先级待调度
    t_res = earliest_start(head, now)        # 预留开始时间
    if t_res is None:
        return []
    admit = []
    for j in queue.candidates(limit=cfg.bf_max_job_test):
        if j is head:
            continue
        if not fits(j.r, free_capacity(now)):
            continue
        if now + j.e > t_res:                # 会拖到预留之后
            continue
        if j.deadline and now + j.e > j.deadline:
            continue
        admit.append(j)
        reserve(j.r)                          # 临时占用，防止重复分配
    return admit
```

实现要点：

- **预留要落到时间轴**，不只是“当前空闲”。维护一个 `reservation_timeline`：`[(t_start, t_end, resource_vector, task_id)]`，回填时检查任务区间是否与任何预留重叠。
- **大任务要 gang 预留**。如果一个任务需要 8 个 MIG 切片，必须一次性预留齐，不能“先到先得”导致永远凑不齐。这与 Kueue 的 gang admission 理念一致。
- **回填不能饿死中任务**。如果小任务持续插队，中任务可能永远排不上；给每个任务一个“最大被插队次数”或“最晚开始时间”，超过则提升为新的预留头。
- **回填要与 headroom 联动**。回填放多少，仍受 `B_k` 限制；不能因为“能塞下”就无限放，否则 SLO 会被小任务打穿。
- **跨窗口回填**：如果当前窗口剩余时间不足以跑完任何候选，不要回填；直接把任务 `run_after` 设为下一窗口，避免“刚启动就被排空”。

### 5.3.5 任务分级、周末长任务与跨窗口续跑

按预计时长分四级，每级独立队列与配额：

| 级别 | 预计时长 | 典型任务 | 准入策略 | 窗口 |
|---|---|---|---|---|
| S | < 15 min | 单测、lint、短 review | 可回填，优先级低 | 任意窗口 |
| M | 15 min–2 h | 代码生成、文档整理 | 常规 DRF | 任意窗口 |
| L | 2–8 h | 大规模评测、数据清洗 | 需要预留，检查点必需 | 工作日夜间/周末 |
| XL | > 8 h | 全量训练评测、仓库级迁移 | 仅周末/长假，gang 预留 | 周末/节假日 |

分级的好处：S/M 任务填充碎片，L/XL 任务获得连续时间块；用户提交时根据 `e` 自动分级，也可以手动指定（但要受配额约束）。

**周末长任务**要有独立 lane：周五 20:00 开启，周一 08:00 关闭，容量按周末推理低谷配置（通常比工作日夜间更空）。XL 任务只在周末 lane 准入，且要求检查点；如果周一早上还没跑完，排空后下周末续跑。要防止“周末 lane 被工作日任务挤占”：周末 lane 的配额独立，工作日任务不能借用，除非显式开启 `borrow_idle`。

**跨窗口续跑**的语义：

```text
RUNNING -> CHECKPOINTED -> QUEUED(run_after=next_window_start) -> ADMITTED -> RUNNING(resume)
```

配额只计一次（按任务，不按启动次数）；CPU·h 按实际运行时间累计，跨窗口累加。检查点存储成本单独计量，避免用户用“反复续跑”逃避配额。若任务不支持检查点（`ck=false`），则不允许跨窗口，准入时就拒绝 L/XL 级别。

**截止时间与窗口的交互**：

- `d ≤ window_end` 且 `now + e > d`：标记 `AT_RISK`，提升到紧急 lane，或建议用户缩短范围。
- `d < now`：`EXPIRED`，释放资源，通知用户。
- `d` 在窗口之外（如截止到明天中午）：允许跨窗口，但要在控制台明确“将在 08:00 暂停，20:00 续跑”。

### 5.3.6 对 TidalAgent 的启示

1. **窗口用混合驱动**：日历定资格、headroom 定门禁、手动开关做例外；三者都进审计。
2. **滞回参数写进配置**，不要硬编码；`θ_start=0.35/θ_stop=0.20/T_dwell=60s/T_min_state=10min` 作为默认值，按集群调。
3. **排空预算按检查点 p95 反推**，并在 T-60min 做预测式 drain；15 分钟不是常数。
4. **回填先建预留再插队**，预留落到时间轴；大任务 gang 预留；回填受 headroom 与 `B_k` 双重约束。
5. **任务分 S/M/L/XL 四级**，XL 只在周末 lane；跨窗口续跑要求检查点，配额只计一次。
6. **窗口边界按完成时间算**，不按提交时间；准入时做 `now + e ≤ window_end - drain_budget` 检查。

---

## 5.4 综合落地建议

把前两节的结论落到《架构简报》的模块上，建议的职责与默认参数如下。

| 模块 | 职责 | 关键参数（默认） | 对应故事 |
|---|---|---|---|
| `mcp-gateway` | 六平面网关；工具 `tool_uid` 固定；凭据交换；审计哈希链 | token TTL 10m；工具 schema 变更即隔离；每租户 QPS 20 | US-013 |
| `apiserver/mcp` | 平台 MCP Server；submit/get/estimate；幂等 | `tail_lines≤500`；批量提交阈值 20/分钟 | US-022 |
| `tidal/fairshare` | 加权 DRF ＋ 老化 ＋ EDF tie-break；纯函数、可单测 | `α=0.2`；`T_ref=3600s`；score 保留 3 位小数 | US-007 |
| `tidal/queue` | 准入名额计算；批量领取；`SKIP LOCKED` | `β=0.5`；`B_max=500`；周期 5s | US-007/008 |
| `scheduler` | 三层调度；回填；预留时间轴 | `bf_max_job_test=200`；`bf_resolution=60s` | US-007 |
| `tidal/calendar` | 窗口状态机；节假日；滞回 | `θ_start=0.35`；`θ_stop=0.20`；`T_dwell=60s` | US-005/006 |
| `runner` | Job 渲染；租约；心跳；检查点；栅栏 | 租约 60s；心跳 15s；grace 120s | US-008/010 |
| `watchdog` | headroom 采集；SLO 门禁；紧急抢占 | 采样 30s；硬红线 2×SLO 持续 30s | US-006/015 |
| `agent-runtime` | journal 检查点；SIGTERM 处理；步骤幂等 | 每步/每 60s flush；检查点配额 5GB | US-010/011 |
| `console` | ETA 区间；窗口大盘；排队解释 | ETA P50/P90；EWMA α=0.3；MAPE 告警 25% | US-016/017 |

三条跨模块的约束：

1. **域核心不碰 I/O**。DRF、EDF、headroom、状态机全部放在 `platform/tidal/`，输入是纯数据，输出是决策；这样才能对“公平性”“滞回”做确定性单测，而不是靠集成测试碰运气。
2. **所有时间用数据库时间**。`now()` 来自 PG，避免多副本时钟漂移导致租约、`run_after`、窗口判断不一致。
3. **所有外部输入在边界校验**。MCP 工具参数、任务 payload、节假日表、headroom 采样都要 Pydantic 校验；非法输入直接拒绝并审计，不要“尽量解析”。

一个建议的压测口径（对应 US-020）：

```text
场景 A：10,000 任务在 20:00 后 10 分钟内提交，60% 为 S/M
  验收：p95 调度延迟 < 10s；无丢任务；ETA MAPE < 25%
场景 B：headroom 在 0.4/0.15 之间以 2 分钟周期振荡
  验收：窗口状态切换 ≤ 6 次/小时；无任务被反复抢占（同一任务 ≤ 2 次）
场景 C：30% 任务被抢占后跨窗口恢复
  验收：检查点恢复成功率 ≥ 99%；重复副作用 = 0
场景 D：单租户瞬时提交 2,000 任务
  验收：其他租户 p95 等待时间劣化 < 20%（公平性）
```

## 5.5 风险与开放问题

| 风险 | 影响 | 缓解 |
|---|---|---|
| MCP 规范快速演进（2026-07-28 不兼容） | 网关/Server 频繁改 | 协议适配层隔离；双栈；锁定版本；只依赖稳定子集 |
| 网关成为单点 | 全部工具调用不可用 | 多副本；按 Server 熔断；只读降级路径 |
| 工具 schema 漂移 | rug pull 或合法升级误伤 | `tool_uid` 隔离 ＋ 灰度白名单 ＋ 变更通知 |
| ETA 过度承诺 | 用户不信任 | 区间展示；MAPE 闭环；不可靠时显示“未知” |
| 公平性被套利 | 配额形同虚设 | 租户级计量；拆分检测；权重管理员审批 |
| 检查点成本失控 | 对象存储费用高 | journal 增量；配额；成功后快速清理 |
| K8s 控制面瓶颈 | 准入快但 Pod 起不来 | 两级准入；`pod_create_rate` 限速；etcd 调优 |
| 工具结果注入 | 数据外泄/越权操作 | 结果消毒；读写分域；写操作人工确认 |
| 跨窗口续跑状态不一致 | 重复执行 | 栅栏令牌；journal 重放幂等；恢复校验 hash |

待决策问题（建议在 `plans/QUESTIONS.md` 记录为 D-xxx，本章不代为决策）：

1. **是否在 P0 支持 MCP Tasks 扩展？** 建议 P1；P0 用 `next_poll_after_ms` ＋ `get_task` 轮询即可，避免绑定 Beta 特性。
2. **平台 MCP Server 默认是否开放写工具？** 建议默认只读 ＋ 提交任务；`cancel` 开放；`admin` 永不开放。
3. **租户权重的初值怎么定？** 建议按“团队人数 × SLA 系数”给初值，运行两周后按实际使用与等待时间校准；避免一开始就做复杂博弈。
4. **跨窗口续跑是否计入每日配额？** 建议只计一次任务数，CPU·h 按实际累加；否则用户会避免长任务。
5. **是否允许租户自带 MCP Server？** 建议 P1 开放“私有目录 ＋ 安全评审”，P0 只允许平台目录；自带 Server 的供应链风险太高。
6. **headroom 的 SLO 指标权重**：TTFT、TPOT、队列深度、SM 利用率如何归一？建议先用 `min` 取瓶颈，运行一个月后再考虑加权。

## 5.6 参考资料

以下为本章检索与引用的公开资料（检索日 2026-11-22）。标注“2026 厂商博客/二手整理”的条目，建议落地前以官方规范或原始论文复核。

**MCP 规范与路线**

1. Model Context Protocol — Authorization（2025-06-18）: https://modelcontextprotocol.io/specification/2025-06-18/basic/authorization
2. Model Context Protocol — Security Best Practices（2025-06-18）: https://modelcontextprotocol.io/specification/2025-06-18/basic/security_best_practices
3. Model Context Protocol — Specification index / releases: https://modelcontextprotocol.info/specification/ ；https://github.com/modelcontextprotocol/modelcontextprotocol/releases
4. Model Context Protocol — Roadmap: https://modelcontextprotocol.io/development/roadmap
5. Cloudflare Blog — The next generation of MCP（2026-07，2026-07-28 无状态修订解读）: https://blog.cloudflare.com/mcp-v2/
6. The Register — Model Context Protocol prepares to break with its stateful past（2026-07-23）: https://www.theregister.com/devops/2026/07/23/model-context-protocol-prepares-to-break-with-its-stateful-past/5276722
7. MCP 2026-07-28 迁移指南（二手整理）: https://mcpplaygroundonline.com/blog/migrate-mcp-server-2026-07-28-stateless
8. MCP Tasks 扩展总览: https://modelcontextprotocol.io/extensions/tasks/overview
9. SEP-1686 Tasks 提案: https://github.com/modelcontextprotocol/modelcontextprotocol/issues/1686
10. MCP Tasks 2026 现状（二手）: https://eseospace.com/blog/mcp-tasks-extension/

**MCP 注册中心与网关**

11. Official MCP Registry: https://registry.modelcontextprotocol.io/
12. MCP Registry 仓库: https://github.com/modelcontextprotocol/registry
13. Permit.io — MCP Registry vs MCP Gateway: https://www.permit.io/blog/mcp-registry-vs-mcp-gateway
14. Obot — What is an MCP Gateway: https://obot.ai/blog/what-is-an-mcp-gateway/
15. vdf.ai — MCP Gateway Comparison 2026: https://vdf.ai/blog/mcp-gateway-comparison/
16. Speakeasy — Best MCP Gateways for Enterprise 2026: https://www.speakeasy.com/blog/best-mcp-gateways-for-enterprise-2026
17. arXiv — A Gateway Architecture for Enterprise MCP Authentication: https://arxiv.org/html/2608.10760v1
18. WorkOS — MCP Registry Architecture: https://workos.com/blog/mcp-registry-architecture-technical-overview

**MCP 安全**

19. Invariant Labs — MCP Security Notification: Tool Poisoning Attacks（2025-04）: https://invariantlabs.ai/blog/mcp-security-notification-tool-poisoning-attacks
20. CSA Research Note — MCP Security Crisis（2026-05，引 OX Security 披露）: https://labs.cloudsecurityalliance.org/research/csa-research-note-mcp-security-crisis-20260504-csa-styled/
21. ACM — Confused Deputy Attack against Model Context Protocol: https://dl.acm.org/doi/10.1145/3830467
22. NeuralTrust — MCP Security Best Practices Checklist: https://neuraltrust.ai/blog/mcp-security-best-practices
23. Christian Schneider — Securing MCP: a defense-first architecture guide（2026-02）: https://christian-schneider.net/blog/securing-mcp-defense-first-architecture/

**MCP Server 实现**

24. GitHub MCP Server: https://github.com/github/github-mcp-server
25. Atlassian 官方远程 MCP Server: https://github.com/atlassian/atlassian-mcp-server
26. Atlassian MCP Server 使用文档: https://support.atlassian.com/atlassian-ai-gateway/docs/use-atlassian-mcp-server/
27. sooperset/mcp-atlassian（社区，支持 Server/DC）: https://github.com/sooperset/mcp-atlassian
28. Supabase MCP: https://github.com/supabase-community/supabase-mcp
29. postgres-mcp: https://github.com/crystaldba/postgres-mcp
30. Google MCP Toolbox for Databases: https://github.com/googleapis/genai-toolbox

**调度、队列与排队论**

31. Ghodsi et al. — Dominant Resource Fairness（NSDI'11）: https://static.usenix.org/events/nsdi11/tech/full_papers/Ghodsi.pdf
32. Volcano — DRF 设计文档: https://github.com/volcano-sh/volcano/blob/master/docs/design/drf.md
33. Kueue — Fair Sharing: https://kueue.sigs.k8s.io/docs/concepts/fair_sharing/
34. Kueue — Admission Fair Sharing: https://kueue.sigs.k8s.io/docs/concepts/admission_fair_sharing/
35. Kueue — Cluster Queue: https://kueue.sigs.k8s.io/docs/concepts/cluster_queue/
36. Slurm — Scheduling Configuration Guide（backfill 参数）: https://slurm.schedmd.com/sched_config.html
37. Slurm Backfill Scheduling 解释（2026）: https://www.abhik.ai/concepts/gpu-computing/slurm-backfill
38. HRB: A backfilling algorithm for heterogeneous clusters（2025）: https://www.sciencedirect.com/science/article/pii/S0167739X2500603X
39. PostgreSQL SKIP LOCKED 队列实践: https://mvpfactory.io/blog/replacing-your-message-queue-with-postgresql-listen-notify-skip-locked-queues/
40. Postgres vs Redis 作为 Job Queue 的基准（2026）: https://levelup.gitconnected.com/postgres-vs-redis-as-a-job-queue-postgres-enqueued-2-5x-faster-redis-drained-2x-faster-ebef92f98aba
41. Redis Streams vs Kafka（2025）: https://www.jusdb.com/blog/redis-streams-vs-kafka-event-streaming-comparison-2025
42. MIT 1.041 — Queueing Models（2023）: https://web.mit.edu/1.041/spring2023/lectures/L8-queuing-models-2023sp.pdf
43. Erlang C 公式与算例: https://soon.works/blog/erlang-c-traffic-model-for-non-mathematicians
44. M/M/1 vs M/M/c 应用指南: https://metricgate.com/blogs/queueing-theory-mm1-mmc-models/

---

### 附：本章关键公式速查

```text
主导份额        s_i = max_r (A_i[r] / C[r])
加权 DRF 目标   max min_i (s_i / w_i)
老化分数        score_i = s_i/w_i - α·(now - oldest_wait_i)/T_ref
WFQ 标签        tag_i = max(tag_prev, V) + cost_i/w_i
EDF 松弛度      L_i = d_i - t - e_i
EDF 可行性      Σ e_i/T_i ≤ 1
Erlang C        C = (a^c/c!)·(c/(c-a))·P0,  a=λ/μ, ρ=a/c
平均排队        W_q = C/(cμ-λ)
条件等待        W_q(n) = (n-c+1)/(cμ), n ≥ c
Little 定律     L = λW
容量下限        c ≥ λ·E[S]/ρ_target
检查点间隔      T_opt ≈ sqrt(2·C·M)
排空预算        D_req = ceil(R/U)·(t_ckpt + t_term)
准入名额        B_k = clamp(floor(β·(floor(h·N_max) - R)), 0, B_max)
```

（本章完）
