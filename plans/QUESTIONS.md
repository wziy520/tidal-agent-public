# TidalAgent 决策记录与待确认问题

> 用户授权全自动推进：所有决策由执行方选择推荐最优方案并记录于此。
> **D-xxx = 已自主决策**（含理由与备选，用户可否决）；**Q-xxx = 需要用户输入的问题**（不阻塞开发，按默认假设推进）。
> 调研/开发过程中持续追加。最终汇总见文末「交互清单」。

## 一、已自主决策（D）

### D-001 开发模型替代方案 ⚠️ 重要
- **问题**：用户指定用 `deepseek-v4.1-flash-1017` max effort 开发，但本环境 Agent 工具仅支持 Claude 系列模型，无该 DeepSeek 接入点。
- **决策**：开发阶段用本环境可用模型以 **max effort** 逐 user story 执行（TDD 流程不变）。
- **配套**：平台 model-gateway 采用 OpenAI 兼容协议，`deepseek-v4.1-flash-1017` 作为 Agent 大脑推理端点写入配置（`deploy/`  values 中 `modelGateway.endpoints`），用户提供内部端点 URL/API Key 后即可切换，代码零改动。
- **备选**：若用户有 DeepSeek API 网关，可提供端点后由平台自举（用平台跑平台的故事）。

### D-002 技术栈
- Python 3.12+/FastAPI/Pydantic v2 控制面 + PostgreSQL 16 + Redis 7 + Kueue + React18/AntD5 控制台 + gVisor 沙箱。
- **理由**：与 ML 平台生态一致、Agent 生态原生 Python、万级任务瓶颈在 K8s 数据面而非控制面语言；Kueue 为准入层社区主流，避免重造调度器。
- **备选**：Go 控制面（更高吞吐但生态割裂）；Volcano 替代 Kueue（gang 需求强时切换，Spec 中保留适配层）。

### D-003 「CPU 资源是 H800 的 GPU 资源」语义
- **解释**：Agent 任务使用 H800 GPU 节点上闲置的 **CPU/内存**，不占 GPU 卡；智能来自模型网关远程调用集群内推理服务。
- **理由**：推理 Pod 夜间释放大量 CPU；Agent 任务（代码/文档/数据）主要是 CPU 密集 + 远程 LLM 调用，此解释资源收益最大、对推理零 GPU 干扰。
- **备选**：若本意是共享 GPU 算力 → MIG 1g.10gb 切片/时间切片路线（调研报告已覆盖）。**Q-003 已确认不启用 MIG**，不排期。

### D-004 潮汐窗口默认值
- 工作日 **18:00–次日 08:00**（Asia/Shanghai，D-014 更新），周末/法定节假日全天；窗口关闭前 15 分钟 graceful-drain。
- 管理员可全局强制开/关；租户不可自行突破窗口（公平性）。
- **备选**：按部门差异化窗口（P1）；跟随推理负载自适应窗口（P2，watchdog 已具备信号基础）。

### D-005 隔离粒度
- Namespace per employee（`tidal-u-<uid>`）+ ResourceQuota + NetworkPolicy 默认拒绝 + gVisor RuntimeClass + 最小 RBAC SA。
- **理由**：员工间强隔离是硬需求；namespace 级隔离成熟、审计清晰；gVisor 防 AI 生成代码逃逸。
- **备选**：团队级共享 namespace（成本低但隔离弱，作为可选租户类型）；vCluster（更强隔离但运维重，万级租户下放弃）；Kata（更强隔离但启动慢/资源开销大，作备选 RuntimeClass）。

### D-006 队列与调度实现
- PG 事务队列（SKIP LOCKED）+ 平台 scheduler 控制准入时机（潮汐门禁），Kueue 控制资源配额上限；双层防护。
- **理由**：潮汐「何时跑」是业务策略，放平台层；「能跑多少」是资源治理，放 Kueue；职责清晰。
- **执行细节（research/02 回写）**：窗口开关由 Kueue ClusterQueue `stopPolicy: HoldAndDrain` +
  `lendingLimit` 执行，毫秒级可回滚、无需 drain 节点；Koordinator BE QoS 升为 P0 必需（干扰是真正约束）；
  TP=8 推理节点 headroom θ_start=0.35（默认 0.25，D-019）；MIG 与 NVLink P2P 互斥（Q-003 已确认不启用 MIG）。
- **备选**：纯 Kueue（用 quota 置零模拟关窗，语义别扭）；纯自研（放弃社区配额治理）。

### D-007 抢占策略
- tidal-agent PriorityClass 低优先级（可被 inference/training 原生抢占）+ 平台主动 checkpoint→requeue；检查点存对象存储。
- **理由**：K8s 原生抢占兜底保推理 SLO；主动 checkpoint 让抢占代价≈分钟级恢复而非重跑。

### D-008 文档目录
- 环境钩子禁止在常规路径新建 .md；全部文档交付物置于 `plans/`（钩子白名单路径），README.md 在根目录。

### D-010 PyPI 镜像源
- 环境经 HTTP 代理访问 pypi.org 超时；改用阿里云镜像 `https://mirrors.aliyun.com/pypi/simple/`。

### D-011 依赖安装改用 pip（uv 网络栈卡死）
- uv（rustls/HTTP2）经代理持续卡死（小文件 curl 0.9s 成功而 uv 超时），改用 venv 内 pip（HTTP/1.1）+ 阿里云镜像安装全部依赖。
- 开发期运行命令用 `uv run --no-sync pytest` 或 `.venv/bin/python -m pytest`；uv.lock 待网络恢复后补生成。

### D-012 取消状态机补边（contract additive）
- **问题**：契约 TRANSITIONS 缺 ADMITTED/CHECKPOINTED/PREEMPTED→CANCELLED，用户取消这些状态的任务返回 409，且 K8s Job 继续运行。
- **决策**：为三个非终态补 CANCELLED 出边；用户取消须对一切非终态有效。apiserver 取消成功后经 EventSink 发布 CANCELLED `TaskEvent`，并写 outbox `task.cancel_requested`（含 from_state），由 scheduler/runner 据此撤销 Job。
- **备选**：仅给 PREEMPTED 补边（ADMITTED/CHECKPOINTED 仍会 409，语义不完整）；取消时直接调用 K8s API（破坏 apiserver 无 K8s 依赖的分层）。
- **兼容性**：纯 additive，不删除任何既有边；`tidal/statemachine.py` 与契约 §1 已同步。

### D-009 开发范围与优先级
- 本会话交付 P0 平台故事 US-001..US-028 的可运行实现（含测试/部署物料/压测）；业务故事 US-1xx/2xx/3xx/4xx 以任务处理器+模板覆盖代表场景，其余列入 backlog Spec。
- **理由**：先打通「提交→排队→潮汐调度→隔离执行→产物回收→监控计费」主链路，业务场景是主链路之上的配置化扩展。

## 二、待用户确认问题（Q）——按默认假设推进，不阻塞

| ID | 问题 | 当前默认假设 | 影响 |
|---|---|---|---|
| Q-001 | 现有机器学习平台是什么？（Kubeflow/自研/PAI 类/其他）K8s 版本？ | K8s ≥1.29，平台以 CRD+API 集成，不侵入现有平台 | 集成层适配 |
| Q-002 | H800 节点 CPU/内存规格？推理 Pod 的 CPU request 占比？ | 256 vCPU/2TiB/16TB SSD（Q-002 已答复，D-018），推理占 ~50% CPU | 容量估算与密度上限 |
| Q-003 | 「CPU 资源是 GPU 资源」是否如 D-003 解释？是否需要 GPU 切片？ | 已答复：仅用 CPU/内存，**不启用 MIG**（确认 D-003） | 资源模型 |
| Q-004 | 推理 SLO 指标与红线？（TTFT/TPOT p99 目标、可用率） | TTFT p99<5s、TPOT p99<200ms、错误率<1%，θ_start=0.25/θ_stop=0.15（D-019） | watchdog 阈值 |
| Q-005 | 企业 SSO/IdP 是什么？（OAuth2/LDAP/自研）员工 uid 体系？ | 自研 IdP，OAuth2 授权码流 + introspection/userinfo，uid 字符串（D-015） | 认证适配 |
| Q-006 | 需要接入哪些内部业务系统（MCP 目标清单）？Git/CI/制品库/知识库/工单？ | 先实现通用 MCP 注册框架 + Git/HTTP 两类示例连接器 | mcp-gateway 连接器 |
| Q-007 | `deepseek-v4.1-flash-1017` 内部推理端点 URL 与鉴权方式？ | OpenAI 兼容 /v1，Bearer key，配置占位 | model-gateway 上线 |
| Q-008 | 训练任务与 tidal agent 的优先级关系？夜间训练是否也让路？ | **training > inference > tidal-agent**（Q-008 已确认训练最高，D-013）；训练不主动让路但可被 tidal 借用空闲 CPU | 优先级体系 |
| Q-009 | 对象存储/镜像仓库/Vault 现状？ | MinIO 兼容 S3、Harbor、Vault（开发态有降级实现） | 部署依赖 |
| Q-010 | 合规要求？（代码出域限制、数据分级、审计留存期） | 代码不出集群、egress 白名单、审计留存 ≥180 天 | 安全策略 |
| Q-011 | 万级并发是「同时运行」还是「日提交总量」？ | 按 10k 同时运行设计（更严格），日总量 10 万级 | 容量与压测目标 |
| Q-012 | 节假日日历来源？（国务院安排/企业日历） | 内置 2026 中国节假日表 + 可配置覆盖 | 窗口引擎 |
| Q-013 | 控制台是否需要移动端/企微/飞书入口？ | P1 做 IM webhook 通知，P2 做小程序 | 接入层 |
| Q-014 | 计费是否真实结算（财务分摊）还是仅展示？ | 仅展示+报表导出（showback），chargeback 为 P1 | 计费模块 |

## 三、过程问题记录（调研/开发中持续追加）

- **P-001（调研回写）**：research/03 指出 GPU util/HPA 不适合容量判断、推理冷启动 5–15min 无法跟随潮汐。
  已回写基准 §5.2：headroom 改为 `min(各信号裕量)`（短板决定），主信号增加推理队列深度与 KV 缓存占用率。
  这验证了「需求侧门禁」而非「弹性扩容」的路线正确性。
- **P-002（调研回写）**：research/01 指出行业共识为「事件日志+推理循环+一次性沙箱」解耦、检查点应到步骤级；
  且无厂商提供带优先级/公平性的万级队列（TidalAgent 自研调度器是差异化核心）。已回写基准 §5.3/§5.4：
  检查点粒度定为步骤级；新增 P1「潮汐积分激励」（借鉴 DeepSeek 峰谷定价引导错峰）。
- **P-003（调研回写）**：research/02 量化 10k Agent 仅占夜间闲置 CPU ~4% → 干扰是真正约束，
  Koordinator BE QoS 升 P0；窗口开关用 Kueue `stopPolicy: HoldAndDrain`+`lendingLimit`（毫秒级可回滚）；
  TP=8 节点 θ_start=0.35（D-019 最终值）；MIG 与 NVLink P2P 互斥。已回写基准 §2/§4/§5/§7 与 D-006。
- **P-004（调研回写）**：research/06 给出经济性核心（增量成本≈名义 1%）与渐进利用率目标
  （6 个月 25%/12 个月 35%，阿里 4 年/Google 8 年教训）；headroom 信号增加节点 PSI 与延迟趋势；
  两档让路（细粒度混部+整机紧急让路）、告警抑制与窗口耦合。已回写基准 §5.2 与新增 §11。
- **P-005（调研回写）**：research/04 证实万级租户只能 namespace 级（vCluster 控制面需 ~3 万 vCPU，不可行，
  验证 D-005）；MCP 凭据改为网关代理、不进沙箱；新增挖矿检测信号（CPU 满载+零 LLM 调用）。已回写基准 §6。
- **P-006（调研回写）**：research/05 验证 PG SKIP LOCKED 足够（峰值 ~1.7 任务/秒，Kafka 过度设计，验证 D-006）；
  公平性分层定为租户间加权 DRF+老化、租户内 EDF、回填先预留；MCP 2026-07-28 规范转无状态，
  网关 HTTP 层治理 + tool_uid 哈希钉住防 rug pull。已回写基准 §3/§5.3。
- **调研阶段小结**：6 章合计 72,194 汉字（超出 4 万字目标，保留全部深度内容）；
  用例 113 条（技术岗 57 + 职能岗 56）合计 42,046 汉字。全部发现已回写架构基准。
- **P-007（开发环境限制）**：Docker Hub 拉镜像经代理 TLS 超时，本地无 PG → PG 集成测试 7 条按
  TIDAL_TEST_PG_DSN 自动 skip（PG 仓储逻辑已用假 Session 单测覆盖）。e2e 采用 fake-first（内存适配器）。
  **上线前必须在真实集群跑 PG 集成与 K8s e2e**（列入 runbook）。fakeredis Lua 需 lupa（已补进 pyproject）。
- **P-008（评审修复，对应 D-012）**：代码评审发现取消契约缺口——ADMITTED/CHECKPOINTED/PREEMPTED
  无 CANCELLED 出边，用户取消被 409 拒绝且 Job 未被撤销。已按 D-012 additive 补边，并在
  apiserver cancel 路径确认发布 `TaskEvent(CANCELLED)` + outbox `task.cancel_requested`（含 from_state），
  scheduler/runner 消费该事件后撤销 Job；同步补域状态机与 API 回归测试。
- **Wave 1 完成**：域核心+适配器 34 文件，402 测试通过，域核心覆盖率 99.36%，ruff 全绿。
- **Wave 2 完成（后端全量）**：runner+runtime 236 测试/86.37%；scheduler+watchdog 297/93.6%；
  apiserver 195/93%；gateways 323/93.7%。全仓 **1453 通过/7 跳过**，ruff 全绿。
  覆盖平台故事 US-001..015/018/019/022 + 20 条业务故事（处理器映射）。
- **技术债清单（Wave 3 集成处理中/后续）**：
  ① PG 仓储/DDL/Alembic 接线（集成工程师处理中）；② MCP 管理 API 挂载 apiserver（处理中）；
  ③ OAuth2 JWKS/RS256（当前 HS256 开发态，生产前必接 Q-005）；④ gateway TokenBucket 与 tidal.redisx
  Lua 重复（服务内同款实现，待重构统一）；⑤ RunMetadata/MCP 表旁路存储→统一 PG（处理中）；
  ⑥ StaticCapacitySource→真实 K8s 容量源 + TP8 阈值开关（处理中）；⑦ 真实 K8s/S3/LLM 仅 fake 测试，
  **上线前真实集群验证清单见 runbook**；⑧ docx/PDF 轻量实现、SQL 守卫保守词法（MVP 可接受）。
- **P-009（代码评审闭环）**：聚焦评审发现 5 CRITICAL+4 HIGH+4 MEDIUM（HTTP launch 恒 404、
  PG dequeue 未 commit、双 leader 双写、ADMITTED 卡死、跨租户 drain IDOR、租户超发、取消 409、
  过期/排水首页遮蔽、MCP pin 绕过、SSE 脱敏绕过、幂等越权、事件 fail-open、trust_level 忽略、body OOM）。
  **两路修复全部闭环 + D-012 状态机增补**，新增 66 回归测试（含 ASGITransport 真实 HTTP 主链路 e2e）。
  当时全量 **1544 通过/10 跳过**（迭代 3 末已增至 2515 通过/27 跳过），ruff 全绿。遗留：生产 OAuth2 服务令牌需部署侧注入（dev HMAC 已通）。

## 四、交互清单（最终汇总，待用户回复）

### A. 最优先拍板（影响主链路正确性）
1. **Q-003 CPU 语义（已答复）**：Agent 仅用 GPU 节点 CPU/内存（D-003），**不启用 MIG**；若未来需共享 GPU 算力须重新评估。
2. **Q-007 DeepSeek 端点**：提供 `deepseek-v4.1-flash-1017` 内部推理 base_url + 鉴权方式，填入 helm values `modelGateway.endpoints`（当前占位，代码零改动切换）。
3. **Q-001 现有 ML 平台/K8s 版本**：确认集成方式（CRD/API）与 Kueue/Koordinator 可安装性。
4. **Q-004 推理 SLO 红线**：确认 TTFT/TPOT p99 目标（当前默认 2s/80ms），校准 watchdog 阈值。
5. **Q-005 SSO/IdP**：提供 OAuth2 issuer/client_id，切换 RS256/JWKS（当前 HS256 开发态，**生产前必接**）。

### B. 其余待确认（按默认假设已推进，可否决）
Q-002 节点规格 / Q-006 MCP 目标系统清单 / Q-008 训练优先级 / Q-009 对象存储/镜像仓库/Vault /
Q-010 合规留存 / Q-011 万级并发口径 / Q-012 节假日来源 / Q-013 IM 入口 / Q-014 计费结算。详见§二表格。

### C. 已自主决策（D-001..019，可否决）
见§一、§五与 `plans/adr/ADR-001-011.md`、`plans/adr/ADR-012-015-iter3-4.md`（D-012 见本文件）。关键：D-001 开发模型替代、
D-002 技术栈、D-005 隔离粒度、D-006 双层调度、D-011 pip 替代 uv、D-012 取消补边、D-013 训练最高优先级、
D-014 18:00 窗口、D-015 OAuth2、D-017 凭据模型、D-018 节点 256c/96 密度、D-019 SLO 阈值。否决任一决策请指明编号，
将评估返工范围。

### D. 上线前必须完成（真实集群验证清单，runbook 详列）
- [ ] 真实 PG 集成测试（TIDAL_TEST_PG_DSN，当前 10 条 skip）+ Alembic 迁移演练
- [ ] 真实 K8s e2e：gVisor RuntimeClass 可用性、Kueue/Koordinator 安装、PriorityClass 抢占链
- [ ] OAuth2/JWKS 接入 + RBAC 渗透测试
- [ ] Vault/External Secrets 接入（当前加密 PG 降级）+ 真实 S3 对象存储
- [ ] DeepSeek 端点连通 + 模型网关压测
- [ ] 推理 SLO 埋点确认（TTFT/TPOT/队列深度/KV缓存/PSI 指标存在）
- [ ] 灰度 1%→10%→全量 + 干扰率监控（<5% 硬约束）

### E. 已知技术债（MVP 可接受，P1 处理）
TokenBucket Lua 双实现统一 / 审计扩展字段规范化 / PG 适配器接生产 main /
OAuth2 RS256 / docx-PDF 增强 / SQL 守卫升级 sqlglot / 控制台产物 HEAD 预校验。

### F. 开发过程关键问题回顾（P-001..009）
调研回写 6 项（headroom min/Koordinator P0/凭据代理/DRF-EDF 分层/渐进目标/PSI）；
环境限制 1 项（Docker/PG 不可用 → fake-first，真实验证列入 D）。全部已闭环或列入上线清单。

## 五、用户答复与新需求（2026-11-22，权威输入，覆盖§二默认假设）

| Q | 答复 | 处理 |
|---|---|---|
| Q-001 | 自研 K8s ML 平台 | CRD/API 非侵入集成（确认） |
| Q-002 | 节点 **256 vCPU / 2 TiB RAM / 8×H800 / 16 TB SSD**；训练推理时 CPU/内存大量空闲，非工作时间更甚 | 容量重算，密度上限上调（D-018） |
| Q-003 | **不启用 MIG** | GPU 共享路线移除，纯 CPU（确认 D-003） |
| Q-004 | 推理红线可放宽、SLA 要求较低 | 默认 TTFT p99 **5s** / TPOT p99 **200ms** / 错误率 1%；θ_start **0.25**（更积极），保留 fail-closed+滞回 |
| Q-005 | 自研 IdP，**OAuth2** | 授权码流 + introspection/userinfo；服务间 client_credentials；JWKS 可选（D-015） |
| Q-006 | 需按角色推荐 MCP 连接器 | 交付 `plans/specs/08-mcp-connector-catalog.md` |
| Q-008 | **训练最高优先级**；训练整机空闲 CPU/内存可部署 tidal pod | 优先级链 **training > inference > tidal-agent**；数据面含训练节点（D-013） |
| Q-009 | 自建对象存储+文件存储（**按租户、非公开**）；**Harbor** 镜像仓库 | 租户级 bucket/prefix + imagePullSecrets |
| Q-010 | 统一代码仓库 + 事业部/部门自建 | 多 Git host 注册表，凭据按 (uid, host) 绑定 |
| Q-011 | 万级并发 = **同时运行上限** | 确认设计目标（10k 并发） |
| Q-012 | 窗口工作日 **18:00–次日 08:00** + 周末/节假日；**叠加使用量健康水位触发**；存量训练高优先级 | 日历 OR 持续低水位，AND headroom 门禁（D-014） |
| Q-013 | **按 user id 通知** | 通知服务：生命周期事件→owner uid 多渠道 |
| Q-014 | **真实结算 + 结算状态登记** | chargeback 结算单状态机（D-016） |

### N-001 核心新需求：结果分发与用户托管凭据管理
夜间数万任务完成后：① git 类任务用**用户托管的 git 凭证**将 changes push；② 文件类任务获取
用户上下文并将最终结果同步给用户；③ 凭据管理须**安全且互不错乱**。
→ 设计：`plans/specs/09-result-distribution-credentials.md`（用户级凭据保险箱 + 服务端代理分发 +
JIT scoped 令牌 + owner_uid 强绑定 fail-closed + 分发状态机 + 按 uid 通知）。

### 新增决策
- **D-013** 优先级链 training(1000000) > inference(500000) > tidal-agent(100)；训练/推理节点空闲 CPU 均可承载 agent（Q-008）。
- **D-014** 窗口 = 工作日 18:00–08:00 + 周末/节假日（日历）**OR** 使用量健康水位持续低于阈值（负载触发），**AND** headroom 门禁；双滞回防抖（Q-012）。
- **D-015** OAuth2 自研 IdP：用户授权码流 + token introspection/userinfo；服务间 client_credentials；RS256/JWKS 可选（Q-005）。
- **D-016** 真实结算 chargeback：结算单状态机 pending→confirmed→settled→disputed，状态登记+审计（Q-014）。
- **D-017** 凭据模型（N-001）：用户级加密保险箱（信封加密）+ 分发服务端代理（凭据不进沙箱）+ 必要时 JIT scoped 短令牌 + **owner_uid 强绑定 fail-closed** + 全量访问审计 + 任务结束即吊销。
- **D-018** 节点规格 256c/2TiB/16TB SSD；每节点密度上限上调至 96 pod；本地 SSD 用于 workspace/检查点临时存储（Q-002）。
- **D-019** 推理 SLO 默认放宽：TTFT p99 5s/TPOT p99 200ms/错误率 1%；θ_start 0.25/θ_stop 0.15（Q-004）。
- **D-020 本机资源约束（事故教训）**：开发机仅 16GB 内存，迭代4 多个 kind 集群（5 节点）+多容器+并行 Agent 致内存耗尽 swap thrashing（load 634），3 Agent API ECONNREFUSED 失败。已重启 Docker 清除 kind 恢复。**后续严禁创建 kind 集群/多节点重型容器**；复用 tidal-pg(55432)/tidal-redis(6379)；真实 K8s 验证证据已落盘（infra-verification/scale-verification），CNPG 演练用轻量 PG 主从+pgBouncer；临时容器用后即删。真实 10k/多节点验证留待生产集群。

## 六、产品定位澄清（owner 答复，2026-11-23，权威产品输入）

1. **需求未验证**：尚无验证过的刚需，需持续推广教育。→ adoption 是真正瓶颈，非技术。先楔子场景+标杆案例验证价值。
2. **交付模型=用户自主审核**：用户随时自助审核 AI 产物质量（不限早晨），采纳后分发，再主动度量反馈。→ 核心循环「夜间批量执行→用户自主审核→采纳→用户度量反馈」，须优化此循环（自主审核工作台 + 用户反馈闭环）。
3. **零边际成本**：推理由内部已购 GPU 部署，token 成本=GPU 沉没成本，**无额外边际成本**；CPU 亦闲置。→ 每个自主完成任务≈纯价值创造。chargeback 是内部核算非真实边际成本。
4. **资源充足**：CPU 空闲万级/数万级，1000 agent job 完全够用，具体可用量需实测。→ 近期按 100-1000 并发验证价值，10k 为远期上限，勿过度工程。
5. **组装而非全自建**：当前即组装（开源组件），仅潮汐调度自研；135 工作流须合并共性；**服务用 AI 维护**。→ 维护成本由 AI+组装缓解，共性合并是重点（进行中）。
6. **精简运营**：owner 运营，平台团队≤10 人；**不必担心 BU 配额公平**（空闲资源用起来即创造价值）。→ 简化治理：showback 价值追踪即可，不做 BU 政治仲裁/复杂 chargeback。
7. **多模型内部推理**：先不管 deepseek 端点；GPU 上自部署多个模型，deepseek 仅其一。→ model-gateway 路由到多个内部模型（能力路由+降级），Q-007 重定义为内部多模型推理服务接入。

**据此调整的产品优先级**：P0 晨审工作台（核心循环）+ 楔子场景标杆 + 采纳率/节省人时度量 + 推广教育物料；
简化 chargeback→showback；近期 100-1000 并发；多模型路由；135 工作流共性合并（进行中）。
