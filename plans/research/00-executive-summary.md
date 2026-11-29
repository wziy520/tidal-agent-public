# 00 执行摘要 — TidalAgent 深度研究报告

> 报告全八章（01–08）+ 本摘要，合计 **100,484 汉字**（超出 4 万字目标，保留全部深度内容）。
> 阅读顺序：本摘要 → 02 K8s 调度 → 03 监控 → 05 队列/MCP → 04 隔离 → 01 厂商 → 06 案例 → 07 市场 → 08 数据主权。
> 架构基准：`plans/specs/00-architecture-brief.md`；决策与问题：`plans/QUESTIONS.md`。

## 0.1 项目定位与核心结论

TidalAgent 是在万卡 H800 集群（约 1250 台 8 卡节点）现有机器学习平台之上构建的
**时间维度调度器**：员工白天提交 Agent 任务入队，平台在夜间（18:00–次日 08:00，D-014）与周末/节假日
窗口内，利用 GPU 节点上闲置的 **CPU/内存**（不占 GPU 卡）批量执行万级隔离任务，
白天推理高峰自动让路。它与负责空间调度的 ML 平台互补而非替代（research/03）。

**五条核心结论**：
1. **容量不是约束，干扰才是**。10k 并发 Agent 仅占夜间闲置 CPU 约 4%（申请口径 16%），
   但无 QoS 防护时推理 TPOT p99 必然超标 —— Koordinator BE QoS 是 P0 硬要求（research/02）。
2. **没有厂商提供带优先级与公平性的万级 Agent 队列**，这是必须自研的差异化核心；
   行业共识架构（事件日志+推理循环+一次性沙箱解耦、步骤级检查点）可直接借鉴（research/01）。
3. **需求侧门禁是唯一可行杠杆**。推理冷启动 5–15 分钟追不上潮汐，弹性扩容无效；
   GPU util 与 HPA 不能用于容量判断，headroom 必须取各信号裕量的 **min()**（research/03/06）。
4. **经济性成立**：夜间闲置 CPU 的真实增量成本（满载功耗+散热）约为名义价值的 1%
   （测算 ~12 万元/月 vs 名义 1570 万），Agent 产出价值远超增量成本（research/06）。
5. **工程上完全可行**：万级任务峰值仅 ~1.7 任务/秒，PG SKIP LOCKED 足够（Kafka 过度设计）；
   万级租户只能 namespace 级隔离（vCluster 控制面需 ~3 万 vCPU，不可行）；
   窗口开关用 Kueue `stopPolicy: HoldAndDrain` 毫秒级可回滚，无需 drain 节点（research/02/04/05）。

## 0.2 八章调研发现摘要

**01 AI 厂商 Agent 平台**（12,024 字）：OpenAI Codex/Anthropic Claude Code/Google Jules/
Microsoft Copilot Studio/AWS AgentCore/GitHub Copilot agent/Cursor/Devin 及国内 Trae/Qoder/
CodeBuddy/Comate 等已形成一致范式：异步提交→沙箱执行→事件日志→产物回收。检查点应到步骤级；
DeepSeek 峰谷定价证明价格信号可引导错峰 → 引入 P1「潮汐积分」激励。对企业私有化的启示：
沙箱一次性、凭据不下发、token 计量内建。

**02 K8s 万卡调度**（11,989 字，66 来源）：Kueue 是准入/配额层（门卫），Volcano 是替换调度器
（gang 语义）；TidalAgent 选 Kueue + kube-scheduler，Volcano 留切换条件。潮汐混部真正切换的是
ClusterQueue 配额所有权而非物理节点。H800 削弱的是 NVLink（900→400GB/s）而非算力：
MIG 与 NVLink P2P 互斥不能全集群开启（Q-003 已确认不启用 MIG）；TP=8 推理节点需更高 headroom 阈值（0.35 vs 0.25，D-019）。
万级 Pod 需 etcd/apiserver 调优、Job TTL、informer 分片。

**03 ML 平台与 GPU 监控**（10,268 字）：平台定位为时间维度调度器，经 Kueue Cohort 旁路借用
空闲配额。监控主信号 = 推理队列深度 + TTFT p99 + KV 缓存占用率（GPU util 有误导性）；
headroom 用 min() 合成。训练侧关注慢节点/NCCL 超时，与 tidal 共存靠优先级链
training > inference > tidal-agent（Q-008/D-013）。

**04 Agent 隔离与多租户**（9,476 字）：gVisor 为默认沙箱（Kata 备选）；namespace-per-employee
+ 默认拒绝 NetworkPolicy + 最小 RBAC；**MCP 凭据由网关代理、绝不下发进沙箱**；
挖矿检测黄金信号 = CPU 持续满载且 LLM 调用为零；审计用哈希链防篡改。

**05 MCP 与调度理论**（14,378 字）：MCP 2026-07-28 规范转无状态，网关可在 HTTP 层治理；
tool_uid 哈希钉住防 rug pull。公平性分层：租户间加权 DRF+老化防饥饿、租户内 EDF、
回填先建预留。窗口 = 日历资格 + headroom 门禁 + 滞回防抖；检查点-恢复让抢占代价≈分钟级。

**06 可观测与混部案例**（14,059 字）：阿里混部 4 年把 CPU 日利用率 10%→40%（干扰<5%），
Google 8 年提 20–40% —— 必须设渐进目标（6 个月 25%、12 个月 35%）。推荐两档让路：
常态同机细粒度混部 + 红线触发整机紧急让路；告警抑制与窗口状态耦合。
可观测栈：Prometheus+VictoriaMetrics/Thanos、Loki、OTel、LLM 调用追踪与 token 计费。

**07 市场扫描**（14,137 字）：扫描 8 大类、60 余个产品与开源项目，产出 32 条可落地借鉴项。
核心判断：没有产品同时覆盖「时间窗口 + 万级公平队列 + 用户托管凭据分发」，TidalAgent 落在空白区；
调度层应「不替换调度器，只做策略层」（Kueue 准入 + kube-scheduler 放置 + Koordinator QoS）；
竞争焦点已从模型能力转向 Agent 控制平面（清单/模型钉住/MCP 允许列表/凭据治理）。

**08 数据主权与超大型企业**（12,119 字）：数据主权 = 管辖 + 控制面 + 供应链 + 审计四件事域内闭环；
egress 五层默认拒绝、模型端点启动期硬校验、气隙 A/B/C、180 天热 + 1 年温 + 3 年冷审计留存。
30 万员工不能一人一 namespace：两层租户（治理租户 + 执行 namespace 池 ≤5000），跨 BU 用七道边界隔离；
MCP 全量集成约 60 系统族 / 105–120 adapter，P0 9、P1 22、P2 15、P3 14，分五波 12–18 个月落地。

## 0.3 架构概览

五层：接入层（Console/OpenAPI/CLI/平台 MCP Server）→ 控制面（apiserver/scheduler/runner/
watchdog/model-gateway/mcp-gateway，独立 CPU 节点池）→ 调度底座（Kueue+kube-scheduler+
Koordinator）→ 数据面（GPU 节点闲置 CPU，租户 namespace+gVisor 沙箱）→ 数据与可观测
（PG/Redis/对象存储/Prometheus/Grafana/审计）。技术栈：Python 3.12+/FastAPI/Pydantic v2 +
React18/AntD5。关键机制：窗口引擎（日历+手动开关）、SLO 门禁（min-headroom+滞回）、
分层公平调度、步骤级检查点抢占恢复、凭据网关代理、哈希链审计。详见架构基准与 Spec 01–11。

## 0.4 经济性与成功指标

增量成本≈名义 1%（~12 万/月）；按 10k 任务/夜、每任务替代 0.5–2 人时估算，月产出价值
数百万量级，ROI 显著。渐进目标：3 个月利用率 +10pp、6 个月 25%、12 个月 35%；
干扰率 <5%、推理 SLO 达标 ≥99.9%、任务成功率 ≥95%、抢占恢复 ≥99%、调度延迟 p95 <10s。

## 0.5 风险与缓解

| 风险 | 缓解 |
|---|---|
| 混部干扰击穿推理 SLO | Koordinator BE QoS（P0）+ min-headroom 门禁 + 两档让路 + TP8 节点高阈值 |
| AI 生成代码逃逸/滥用 | gVisor + 默认拒绝网络 + 凭据不进沙箱 + 挖矿信号检测 + 哈希链审计 |
| 万级规模控制面压力 | PG 事务队列（峰值 1.7/s）+ informer watch + Job TTL + 密度上限 96/节点（D-018） |
| 抢占导致任务重跑浪费 | 步骤级检查点 + exit75 协议 + 恢复成功率监控 |
| 组织推广阻力 | 潮汐积分激励 + 零代码模板（职能岗）+ 渐进灰度 1%→10%→全量 |
| 激进利用率目标反噬 | 阿里 4 年/Google 8 年教训 → 渐进目标 + 干扰率硬约束 |

## 0.6 路线图

- **P0（本会话交付）**：US-001..028 主链路 —— 提交→排队→潮汐调度→隔离执行→检查点抢占→
  产物回收→监控计费审计；5 类任务处理器；控制台；Helm/compose 部署；万级压测。
- **P1（3 个月）**：潮汐积分、IM 通知、更多 MCP 连接器、chargeback 结算、差异化部门窗口、
  业务故事 backlog（US-1xx/2xx/3xx/4xx 中 P1 项）。
- **P2（6–12 个月）**：负载自适应窗口、利用率 35% 目标达成（MIG 已按 Q-003 移出范围，不排期）。

## 0.7 交付物地图

研究报告 `plans/research/00-08`；用例 `plans/usecases/`（276 条故事：平台 28 + 业务 248）；
Spec `plans/specs/00 基准、01a 域契约、01-11 各域（含企业增强与自助 MCP）`；代码 `platform/ agent-runtime/ console/ deploy/ scripts/`；
决策与问题 `plans/QUESTIONS.md`（D-001..019 已决策，Q-001..014 已答复或按默认推进）。

## 0.8 需要用户拍板的关键问题（详见 QUESTIONS.md）

最优先：Q-003 CPU 语义解释确认、Q-007 DeepSeek 端点、Q-001 现有 ML 平台与 K8s 版本、
Q-004 推理 SLO 红线、Q-005 SSO 体系。其余按默认假设推进，不阻塞开发。

## 0.9 企业级增强与超大型企业预研（E1–E6）

Spec 10/11 把企业级能力拆成六个工作流，作为 P0 主链路之上的 additive 增强：

- **E1 层级多租户 + ABAC**：OrgUnit/Membership/ProjectGrant/Clearance、四决策点 PEP（提交/放置/工具凭据/数据读取）、
  层级配额树、namespace 池；生产默认 `enforce` + fail-closed。
- **E2 数据主权强制**：L1–L4 分级、五层 egress 默认拒绝、气隙 A/B/C、WORM/Merkle 锚定、本地遥测与域内供应链。
- **E3 模型网关加固 + 凭据生命周期**：预算 fail-closed、虚拟密钥/模型白名单、credential lease/审批/批量吊销。
- **E4 多仓 changeset + runner 生产装配**：plan/preview/partial/reconcile、500 repo、真实 K8s 网关与 PG 适配器。
- **E5 HA/DR + 可观测**：PG HA/备份/PITR、真实 failover 演练、告警与大盘。
- **E6 用户自助 MCP/API**：控制台/API/AI 三方式自助、PAT、平台 MCP Server 扩展、41 连接器目录。

**超大型企业预研（研究 08）**：30 万员工规模的正确模型是「组织层级治理租户 + 执行命名空间池」，
而非一人一 namespace；跨 BU 强隔离靠七道边界（节点池/NetworkPolicy/出口网关/KMS/对象存储/模型配额/独立集群）；
MCP 全量集成按 60 个系统族、约 105–120 个 adapter 分五波推进。

**当前状态（迭代 3 末）**：E1–E5 核心已实现并有测试锚定；剩余缺口集中在独立 policy Deployment、
出口网关真实转发、真实 KMS/HSM、默认 HA/备份、控制台计划页与真实 MCP adapter，详见 Spec 10 §0.1.1。
