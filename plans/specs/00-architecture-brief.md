# TidalAgent 架构决策简报（Architecture Brief）

> 本文档是全项目的**唯一架构基准**。所有调研、用例、Spec、开发工作必须与本文档对齐；
> 如需偏离，先在 `plans/QUESTIONS.md` 记录决策（D-xxx）再修改本文档。
> 版本：v1.0 ｜ 日期：2026-11-22 ｜ 状态：已定稿（自主决策，待用户审阅）
>
> **文档路径约定**：本仓库所有 Markdown 交付物位于 `plans/` 目录下（环境钩子要求）。

## 1. 背景与目标

- 现有 **万卡 H800 集群**（约 1250 台 8 卡节点），承载模型推理（工作时间为主）与训练。
- 推理业务潮汐明显：工作时间高峰、夜间/周末低谷，**整体利用率低**。
- 目标：在现有机器学习平台之上构建 **TidalAgent 潮汐智能体调度平台**：
  1. 员工提交 Agent 任务（代码开发/代码评测/Review/文档处理/数据处理等）进入调度队列；
  2. **下班时间（默认 18:00–次日 08:00，D-014）与周末/节假日**批量调度执行，白天推理高峰自动让路；
  3. 支撑 **万级（10,000+）并发 Agent 任务** 的排队与调度；
  4. 员工间任务**强隔离**（计算、网络、数据、凭据、配额）；
  5. 提供**控制台**（任务配置/队列/大盘/产物）与 **MCP 接入**（连接内部业务系统）；
  6. 对万卡集群的**推理任务持续监控**，监控信号直接驱动潮汐调度（SLO 门禁）。

## 2. 关键语义解释（决策 D-003）

「tidal agent 平台使用的 CPU 资源是 H800 的 GPU 资源」解释为：
**Agent 任务消耗的是 H800 GPU 服务器上闲置的 CPU/内存资源**（GPU 节点通常配 2 路
Xeon/EPYC，192+ vCPU、1–2 TiB 内存；推理 Pod 往往只申请部分 CPU，夜间大量闲置）。

- Agent Pod **默认不申请 GPU**（`resources.requests` 仅 cpu/memory），通过**模型网关**
  远程调用集群内推理服务（vLLM/SGLang 部署的 DeepSeek 等模型）获得智能。
- **MIG 不启用**（用户确认 Q-003）：纯 CPU 路线，不做 GPU 共享。
- 备选解释（若用户本意是共享 GPU 算力）：走 MIG/时间切片路线，已在调研报告中覆盖，
  见 plans/QUESTIONS.md Q-003。

## 3. 总体架构（五层）

```
┌─────────────────────────────────────────────────────────────────────┐
│ 接入层  Console(React+AntD) │ OpenAPI │ CLI │ 平台MCP Server │ Webhook │
├─────────────────────────────────────────────────────────────────────┤
│ 控制面（独立 CPU 节点池 tidal-system，不占 GPU 节点）                  │
│  tidal-apiserver   任务/租户/模板/配额/审计 CRUD，OAuth2 认证          │
│  tidal-scheduler   队列引擎+潮汐窗口+DRF公平调度+准入控制              │
│  tidal-runner      K8s Job 渲染/下发/状态回写/重试/检查点/产物回收     │
│  tidal-watchdog    推理 SLO 探测→headroom 信号→暂停/恢复/紧急抢占      │
│  model-gateway     OpenAI 兼容代理→内部推理端点，限流/计量/路由        │
│  mcp-gateway       MCP注册/凭据代理(不进沙箱)/工具哈希钉住/白名单/审计 │
├─────────────────────────────────────────────────────────────────────┤
│ 调度底座  Kueue(配额/队列准入) + kube-scheduler + Koordinator(CPU QoS) │
│           PriorityClass: training > inference > tidal-agent(可抢占)   │
├─────────────────────────────────────────────────────────────────────┤
│ 数据面（H800 GPU 节点的闲置 CPU/内存）                                 │
│  每租户 Namespace + ResourceQuota + NetworkPolicy + RuntimeClass      │
│  Agent Pod(gVisor/Kata 沙箱) = agent-runtime + 任务处理器插件          │
├─────────────────────────────────────────────────────────────────────┤
│ 数据与可观测  PostgreSQL │ Redis │ 对象存储(产物/检查点) │ Loki        │
│  DCGM-exporter + Prometheus(+Thanos/VM) + Grafana + Alertmanager      │
│  OpenTelemetry + LLM 调用追踪 + Token/CPU 计费报表                    │
└─────────────────────────────────────────────────────────────────────┘
```

## 4. 技术栈决策（D-002）

| 层 | 选型 | 理由 |
|---|---|---|
| 控制面语言 | **Python 3.12+ / FastAPI / Pydantic v2** | 与 ML 平台生态一致；Agent 生态原生 Python；异步足够支撑万级任务（瓶颈在 K8s 而非控制面） |
| 域核心 | 纯 Python 无副作用域模型（`platform/tidal/`） | 可 100% 单测；Repository 模式隔离存储 |
| 持久化 | **PostgreSQL 16**（任务/租户/配额/审计）+ **Redis 7**（缓存/分布式锁/限流） | 事务性队列 `SELECT ... FOR UPDATE SKIP LOCKED`；万级队列对 PG 是小负载 |
| ORM/迁移 | SQLAlchemy 2.0 async + asyncpg + Alembic | 类型安全、异步 |
| K8s 交互 | kubernetes_asyncio；Job/IndexedJob 为执行单元 | 不重造 gang 调度；配额与准入交给 **Kueue** |
| 批量配额 | **Kueue**（ClusterQueue/LocalQueue/Cohort） | 准入层与调度器解耦，社区主流；Volcano 作为 gang 需求备选 |
| 混部 QoS | **Koordinator**（CPU Suppress/BE 驱逐）**P0 必需** | 调研结论：容量不是瓶颈、干扰才是；无 BE QoS 则推理 TPOT p99 必超标（research/02）；Katalyst 为备选 |
| 沙箱 | **gVisor**（RuntimeClass）默认；Kata 备选 | AI 生成代码不可信，需内核级隔离；性能损耗可接受 |
| 控制台 | **React 18 + TypeScript + Vite + Ant Design 5 + TanStack Query** | 企业中后台事实标准，中文生态好 |
| Agent 运行时 | Python 容器镜像 + 可插拔任务处理器（code_dev/code_eval/review/doc/data） | 统一执行协议：领任务→执行→检查点→上报→产物上传 |
| 模型接入 | **OpenAI 兼容协议**；`deepseek-v4.1-flash-1017` 等端点写入配置 | 厂商无关；本环境开发用 Claude max effort（D-001） |
| 认证 | **OAuth2 自研 IdP**（授权码+introspection/userinfo）；服务间 client_credentials；开发态 HMAC | 边界校验一切输入（D-015） |
| 部署 | **Helm chart + Kustomize overlays + docker-compose 本地栈**；GitOps(ArgoCD) 就绪 | 完整部署架构见 Spec 06 |
| 测试 | pytest + pytest-asyncio + httpx；域核心覆盖率 ≥80%（目标 95%） | TDD 强制；集成测试用 Docker PG/Redis，无 Docker 时自动 skip |

## 5. 潮汐调度模型

### 5.1 窗口引擎
- 默认窗口：工作日 `18:00–次日08:00`；周末/节假日全天。时区 `Asia/Shanghai`（Q-012）。
- **健康水位触发（D-014）**：日历开启 **OR** 使用量持续低于健康水位（负载触发，双滞回），
  最终准入仍须 AND headroom 门禁。存量训练任务高优先级。
- 窗口 = 日历规则（cron 风格 + 节假日表）∪ 手动开关（平台管理员强制开/关）。
- 窗口关闭：停止准入新任务；运行中任务收到 **graceful-drain** 信号（默认提前 15 分钟）。
- **执行机制（research/02）**：窗口开关 = Kueue ClusterQueue `stopPolicy: HoldAndDrain`
  （暂停准入+排水运行中）+ `lendingLimit` 控制 cohort 借调；毫秒级、可回滚、**无需 drain 物理节点**。
  平台 scheduler 只决定业务策略，Kueue 执行资源动作。

### 5.2 SLO 门禁（watchdog）
- 每 30s 采集推理 SLO：TTFT p99、TPOT p99、**推理队列深度、KV 缓存占用率**、节点 CPU/内存压力
  （**PSI pressure stall**，research/06）、延迟劣化趋势。
  （调研结论：GPU util 与 HPA 不能用于容量判断；冷启动 5–15min 追不上潮汐，弹性扩容不是杠杆，
  需求侧门禁才是 —— 见 research/03。）
- 各信号归一化为裕量 `margin_i ∈ [0,1]`（相对 SLO 红线/容量上限），
  **`headroom = min(margin_i)`（短板决定，禁止加权平均）**。
- 准入条件：`窗口开启(日历 OR 水位) AND headroom ≥ θ_start`；θ_start 默认 **0.25**、
  TP=8 推理节点 **0.35**（Q-004 放宽，D-019）；SLO 红线默认 TTFT p99 **5s**/TPOT p99 **200ms**/错误率 1%。
- **训练节点池**（D-013）：信号为 CPU PSI/dataloader 停顿/吞吐劣化（无 TTFT/TPOT），headroom 按池独立计算。
  暂停条件：`headroom < θ_stop(默认0.15)` 持续 2 个采样周期（滞回防抖，D-019）。
- 紧急抢占：推理 SLO 击穿红线 → 立即按优先级逆序抢占 tidal Pod（K8s PriorityClass 原生抢占 + 平台主动 checkpoint）。
- **两档让路设计（research/06）**：常态 = 同机细粒度混部（Koordinator BE QoS 抑制）；
  紧急 = Katalyst 式整机让路（红线触发时整节点 tidal Pod 快速 checkpoint+驱逐）。
  告警抑制与窗口状态耦合（窗口内预期内的抢占不告警）。

### 5.3 公平调度
- 队列：每租户逻辑队列（PG 表）。**分层公平（research/05）：租户间加权 DRF + 老化防饥饿；
  租户内 EDF（截止时间优先）**；回填（backfill）须先建预留再插入短任务。
  容量验证：万级任务峰值仅 ~1.7 任务/秒，PG SKIP LOCKED 足够，无需 Kafka。
- 批量出队：每调度周期（默认 5s）按 headroom 计算可准入名额，`SKIP LOCKED` 批量取任务。
- 租户配额：并发上限、每日 CPU·h、每日 token 上限；超限排队不拒绝（除非硬配额）。
- **P1  roadmap：潮汐积分激励**（借鉴 DeepSeek 峰谷定价，research/01）——主动选择低谷窗口/
  可延迟截止时间的任务获积分，积分兑换更高优先级或配额，用价格信号引导需求侧错峰。
- 检查点粒度：**步骤级**（行业共识：事件日志+推理循环+沙箱解耦，research/01），非仅任务级。

### 5.4 抢占与检查点
- Agent 任务必须实现 **checkpoint 协议**（状态快照→对象存储），被抢占后重新排队、从检查点恢复。
- 状态机：`DRAFT→QUEUED→ADMITTED→RUNNING→{SUCCEEDED|FAILED|CANCELLED}`，
  `RUNNING→CHECKPOINTED→PREEMPTED→QUEUED`（恢复路径），`QUEUED→EXPIRED`（超截止时间）。
- 重试：可重试错误指数退避 ≤3 次；不可重试直接 FAILED 并保留产物/日志。

## 6. 多租户隔离模型（D-005）

- **Namespace per tenant**（员工级，命名 `tidal-u-<uid>`；团队共享租户可选）。
- 每租户：ResourceQuota（cpu/mem/pods/pvc）、LimitRange（默认 2vCPU/4GiB）、NetworkPolicy（默认拒绝东西向；
  仅放行 model-gateway/mcp-gateway/对象存储/DNS）、专用 ServiceAccount（最小 RBAC）。
- 不可信代码执行（code_dev/code_eval/data）：RuntimeClass `gvisor`；
  只读根文件系统 + 非 root + drop ALL capabilities + seccomp。
- 凭据：租户 MCP/API 凭据存 Vault（开发态：加密 PG 表）；**凭据由 mcp-gateway 代理、绝不下发进沙箱**
  （research/04）——Agent 仅持平台短时令牌，网关在服务端注入真实凭据转发工具调用。
- **用户托管凭据（git/业务系统）入用户级保险箱，结果分发由 distributor 服务端代理，
  owner_uid 强绑定 fail-closed**（N-001/D-017，详见 Spec 09）。
- 滥用检测：挖矿黄金信号 = **CPU 持续满载 AND LLM 调用为零**（research/04），watchdog 采集告警。
- 出口流量：egress 白名单（内部 Git/制品库/业务系统域名），经 egress gateway 审计。
- 平台级 RBAC 角色：`employee / tenant-admin / platform-admin / auditor`。
- 审计：所有提交/取消/配置变更/工具调用追加写入审计表（哈希链防篡改）。

## 7. 规模估算（万级可行性）

- 10,000 并发 Agent × (2 vCPU, 4 GiB) = 20,000 vCPU / 40 TiB（**10k = 同时运行上限**，Q-011）。
- 节点规格 **256 vCPU / 2 TiB RAM / 16 TB SSD**（Q-002）：1250 节点 × 256c = 32 万 vCPU 总量，
  10k Agent 仅 ~6%；训练/推理时 CPU 大量空闲、非工作时间更甚 → **CPU 侧余量充足**。
  调研量化：10k Agent 仅占夜间闲置 CPU ~4%（申请口径 16%）——**容量不是约束，干扰才是约束**，
  故 Koordinator BE QoS + 每节点密度上限为 P0 硬要求（research/02）。
- 每节点 Agent 密度上限默认 **96 Pod**（D-018，256c 节点；保护推理/训练 dataloader/NCCL 线程），
  1250 × 96 = 120,000 Pod 容量上限，10k 并发占用 ~8%。本地 16TB SSD 用于 workspace/检查点临时存储。
- K8s 控制面：万级 Pod 在单集群承受范围内（默认 5000 节点/150k Pod 上限），
  需调优 etcd（SSD/独立盘）、apiserver QPS、Job TTL（完成 1h 后清理）、informer 分片。
- 控制面：PG 队列 10k 行级别毫无压力；调度周期 5s、每批 ≤500 任务准入；
  runner 用 informer watch 而非轮询；watchdog 30s 周期。
- 压测验收（US-020）：模拟 10,000 排队 + 1,000 运行，调度延迟 p95 < 10s，无丢任务。

## 8. P0 平台用户故事（开发范围，US-001..US-028）

| ID | 故事 | 主要模块 |
|---|---|---|
| US-001 | 员工 SSO 登录控制台，查看个人任务 | apiserver/auth, console |
| US-002 | 控制台表单提交任务（类型/参数/截止时间/优先级） | console, apiserver |
| US-003 | API/CLI 幂等提交任务 | apiserver |
| US-004 | 任务入租户队列，可见排队位置与预计执行窗口 | scheduler, apiserver |
| US-005 | 潮汐窗口引擎（日历+节假日+手动开关） | tidal/calendar |
| US-006 | 推理 SLO 门禁（headroom 计算、滞回暂停/恢复） | watchdog |
| US-007 | DRF 公平调度+老化+截止时间，批量出队 | tidal/fairshare, scheduler |
| US-008 | K8s Job 渲染下发（租户 ns/quota/priority/runtimeClass） | runner |
| US-009 | 任务状态机与事件流（重试/取消/超时） | tidal/statemachine, runner |
| US-010 | 抢占→检查点→重新排队→恢复 | runner, agent-runtime |
| US-011 | Agent 运行时与 5 类任务处理器插件 | agent-runtime |
| US-012 | 模型网关（OpenAI 兼容/租户限流/token 计量/路由） | model-gateway |
| US-013 | MCP 网关（注册/凭据/白名单/审计） | mcp-gateway |
| US-014 | 租户隔离资源自动化（ns/quota/netpol/rbac） | runner/tenant |
| US-015 | 推理监控数据接入（Prometheus/DCGM 查询适配） | watchdog/metrics |
| US-016 | 控制台：任务列表/详情/日志/产物 | console |
| US-017 | 控制台：潮汐大盘（窗口/headroom/队列/吞吐） | console, apiserver |
| US-018 | 配额与计费（token/CPU·h 租户报表） | apiserver/billing |
| US-019 | 审计日志（哈希链追加、查询） | apiserver/audit |
| US-020 | 万级任务压测脚本与容量报告 | scripts/loadgen |
| US-021 | 部署：Helm chart + compose 本地栈 + 健康检查 | deploy |
| US-022 | 平台 MCP Server（IDE 内提交/查询任务） | apiserver/mcp |
| US-023 | 用户凭据保险箱（注册/吊销/审计，信封加密） | distributor/vault, apiserver |
| US-024 | 结果分发（git push 代理/文件同步/webhook，owner 绑定） | distributor |
| US-025 | JIT scoped 令牌（沙箱内 clone 等，短时最小权限） | distributor/vault |
| US-026 | 按 uid 通知（生命周期事件多渠道） | notifier |
| US-027 | 真实结算 chargeback + 结算状态登记 | apiserver/billing |
| US-028 | OAuth2 自研 IdP 对接 + 健康水位窗口触发 | apiserver/auth, scheduler |

业务侧故事（US-1xx 技术岗 / US-2xx 职能岗 / US-3xx 大型科技制造企业 / US-4xx 大型科技制造企业）见 `plans/usecases/`，P0 业务故事通过
US-011 的任务处理器 + 模板覆盖代表性场景，其余进入 P1/P2 backlog。

## 9. 仓库结构约定

```
tidalAgent/
├── plans/{research,usecases,specs,adr}/  # 文档交付物（中文；环境钩子要求 .md 位于 plans/）
├── plans/QUESTIONS.md                    # 决策记录 D-xxx + 待确认问题 Q-xxx
├── README.md                             # 项目入口
├── platform/                             # Python uv 项目
│   ├── pyproject.toml
│   ├── tidal/                            # 纯域核心（无 I/O）：models/calendar/fairshare/queue/statemachine/headroom/errors
│   ├── services/{apiserver,scheduler,runner,watchdog,modelgateway,mcpgateway}/
│   └── tests/{unit,integration,e2e}/
├── agent-runtime/                        # Agent 镜像源码 + handlers/{code_dev,code_eval,review,doc,data}
├── console/                              # React+TS+AntD
├── deploy/{helm,kustomize,compose,grafana,prometheus}/
└── scripts/                              # bootstrap/loadgen/dev 工具
```

## 10. 开发规范（全体开发 Agent 强制）

1. **TDD**：先写失败测试→最小实现→重构；域核心覆盖率 ≥80%。
2. **不可变**：域对象 frozen dataclass / Pydantic frozen model；更新返回新对象。
3. **小文件**：单文件 ≤400 行为宜、800 行上限；函数 <50 行；嵌套 ≤4 层。
4. **Repository 模式**：域逻辑只依赖抽象接口；PG/Redis/K8s 为可替换适配器。
5. **边界校验**：一切外部输入 Pydantic schema 校验；错误显式处理，禁止静默吞错。
6. **无硬编码**：常量进 config（Pydantic Settings，环境变量覆盖）。
7. **API 响应统一信封**：`{success, data, error, meta}`；分页 meta `{total,page,limit}`。
8. 每个服务暴露 `/healthz` `/readyz` `/metrics`（Prometheus 格式）。
9. 提交信息 conventional commits（feat/fix/refactor/docs/test/chore/perf/ci）。
10. 开发 Agent 只改自己负责的目录（见各 Spec 的文件边界），避免并行冲突。
11. **文档钩子**：新建 .md 只能位于 `plans/` 下或命名为 README.md；代码注释不受限。

## 11. 成功指标与渐进目标（research/06）

- **经济性**：夜间闲置 CPU 增量成本≈名义价值 1%（仅满载功耗+散热，测算 ~12 万元/月 vs 名义 1570 万），
  Agent 产出价值远超增量成本 → 项目经济性成立。
- **利用率渐进目标**（阿里混部 4 年 10%→40%、Google 8 年的教训，不可激进）：
  上线 3 个月 CPU 日利用率 +10pp；6 个月 25%；12 个月 35%；干扰率 <5%、推理 SLO 达标率 ≥99.9%。
- **平台指标**：任务成功率 ≥95%、抢占恢复成功率 ≥99%、调度延迟 p95 <10s、人工接管率逐季下降。

## 12. 结果分发与凭据管理（N-001，详见 Spec 09）

数万任务夜间完成后的结果分发与用户托管凭据安全：
- **用户级凭据保险箱**：信封加密（KMS 主密钥+每凭据 DEK），按 (uid, host, purpose) 绑定，注册需用户授权同意。
- **凭据不进沙箱**：git push/文件同步由控制面 **distributor** 服务端代理执行（JIT 解密、用后即焚）；
  沙箱内确需的操作（clone 私有库）注入 **JIT scoped 短令牌**（TTL≤任务时长、repo/branch 最小权限、结束即吊销）。
- **owner_uid 强绑定 fail-closed**：分发凭据查找键取自**不可变任务记录**的 owner_uid，worker 校验
  task.owner_uid == credential.owner_uid，不符即拒绝+告警；杜绝跨用户错乱。
- **分发状态机**：pending→distributing→delivered/failed，幂等 distribution_id、可重试、冲突走 MR 回退（绝不 force-push）。
- **按 uid 通知**：分发结果/任务生命周期→owner 多渠道（IM/邮件/站内）。
- **全量审计**：每次凭据访问/分发操作写哈希链审计；异常（任务窗外使用）即吊销。
