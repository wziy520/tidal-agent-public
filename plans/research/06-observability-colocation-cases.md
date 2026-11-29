# 第六章 大规模可观测性、LLMOps 成本治理与业界潮汐算力案例

> 本章回答三个互相咬合的问题：
> 1. 当 1,250 台 H800 节点上同时跑着推理、训练和 **一万个 Agent Pod** 时，监控系统要采集什么、采多大、怎么存、怎么查、怎么告警，才不会自己先崩掉？
> 2. Agent 的每一次 LLM 调用都要计费、要归因到人、要被评估"到底有没有用"，这套 LLMOps 闭环的最小可行形态是什么？
> 3. "夜间闲置 CPU 拿去跑 Agent" 这件事，业界的 Google、阿里、字节、腾讯、Meta、微软、AWS 都干过，他们拿到了什么数字、付出了什么代价？TidalAgent 能抄什么、不能抄什么？
>
> 文中外部事实均标注来源 URL；标注"（测算）"的条目为本文基于公开参数推导，标注"（内部知识）"的为工程经验推断，均需在真实集群复核。

---

## 6.0 结论先行

1. **可观测栈的选型不是"三选一"，而是"按基数分层"。** 4–5 百万活跃序列的规模下，VictoriaMetrics 与 Mimir 都能单集群承载，Thanos 的侧车模型在 1,250 节点上会退化成运维负担。真正的决策点是**多租户隔离强度**与**团队既有技能栈**，而不是查询延迟的毫秒差。

2. **指标基数的头号杀手是标签设计，不是存储引擎。** 一个 `task_id` 进 label，一万个并发任务就能把序列数放大两个数量级。TidalAgent 必须在 SDK 层强制"任务 ID 只进 exemplar / trace，不进 metric label"。

3. **LLM 计费的难点不在算钱，而在"口径共识"。** 输入/输出/缓存命中/推理 token 四类计价、网关侧与 Pod 侧两本账、抢占重跑导致的重复计费——任何一处口径不一致，租户就会拒绝认账，整套成本治理随即失效。

4. **混部收益的量级已被反复验证：CPU 日利用率从 10% 提到 40% 是阿里公开的实数，Google 用统计复用把中位利用率提了 20–40%，Autopilot 把资源 slack 从 46% 压到 23%。** 但这些收益无一例外以"可抢占、可重试、可降级"为前提——恰好是 Agent 批处理负载的天然属性。

5. **TidalAgent 的成本论证应该用"增量成本"而非"名义成本"。** 名义上夜间 8 小时闲置 100 vCPU/节点值约 52 万元/夜，但节点本来就为推理开机，Agent 负载带来的**真实增量**只有 CPU 从 idle 到 busy 的那部分功耗与散热，量级在 2–3 万元/夜，约为名义值的 5%。用 5% 的成本撬动产出，才是这笔生意成立的根本原因。

6. **最大的风险不是技术，而是"没有退出机制"。** 所有混部事故的共同结构是：干扰已经发生、但系统没有能力在秒级把侵入者赶走。TidalAgent 的 `watchdog + PriorityClass 抢占 + checkpoint` 三件套，本质上是为混部买的保险，不是可选项。

---

## 6.1 万级规模可观测栈

### 6.1.1 先算账：TidalAgent 到底要采多少序列

选型之前必须把基数算清楚，否则一切对比都是空谈。按架构简报的规模假设（1,250 节点、每节点 48 个 Agent Pod 上限、10,000 并发任务）估算：

| 指标来源 | 单节点序列数（估） | 集群总量 | 说明 |
|---|---|---|---|
| node_exporter | ~900 | 1.13 M | CPU/内存/磁盘/网络/文件系统，默认采集集 |
| kubelet / cAdvisor | ~2,000 | 2.50 M | 48 Pod × ~40 序列（容器级 CPU/内存/网络/重启计数） |
| DCGM-exporter | ~320 | 0.40 M | 8 GPU × 40 指标（利用率、显存、温度、功耗、XID、ECC、NVLink） |
| kube-state-metrics | ~150 | 0.19 M | Pod/Job/Deployment 状态，与对象数成正比 |
| 控制面服务（apiserver/scheduler/runner/watchdog/gateway） | — | ~0.15 M | 各服务 `/metrics` + 业务指标 |
| Kueue / Koordinator / 控制器 | — | ~0.10 M | 队列、配额、QoS 类 |
| **合计** | | **≈ 4.5 M 活跃序列** | 与第三章对纯推理集群 400–500 万的估算同量级 |

按 15s 采集间隔折算，写入速率约 **300 K samples/s**；若关键 SLO 指标下探到 5s，峰值可到 600–900 K samples/s。这个量级恰好落在"单机 VictoriaMetrics 撑不住、集群版轻松吃下"的区间，也落在"Mimir 两三个 ingester 就够"的区间。

存储侧按 1.5–2 bytes/sample（压缩后）估算：300 K samples/s × 86,400 s ≈ 26 G samples/天 ≈ **40–55 GB/天**（单副本）。30 天原始精度 + 180 天 1 分钟降采样 + 3 年 1 小时降采样，双副本后总占用约 **6–8 TB 对象存储**。这是一个"任何方案都便宜"的量级——**存储成本不构成选型理由，运维复杂度和查询并发才是**。

### 6.1.2 Prometheus + Thanos vs VictoriaMetrics vs Grafana Mimir

| 维度 | Prometheus + Thanos | VictoriaMetrics | Grafana Mimir |
|---|---|---|---|
| 架构形态 | 每分区 Prometheus + sidecar → 对象存储；Querier/Store/Compactor 分离 | 单机版单二进制；集群版 vminsert / vmselect / vmstorage 三角色 | 微服务：distributor / ingester / querier / query-frontend / store-gateway / compactor |
| 写入吞吐（公开口径） | 受限于所挂 Prometheus；sidecar 额外 ~10% CPU | 单机 8 vCPU 约 1 M samples/s；集群版 10 M+ samples/s | 每 ingester 约 500 K–2 M samples/s |
| 查询延迟（中位） | 近 2h 50–100 ms；>24h 200 ms–2 s（受对象存储延迟影响） | 近 2h 20–50 ms；>24h 100–500 ms | 有缓存 30–80 ms；>24h 150 ms–1 s |
| 压缩率（相对原生 Prometheus） | 2–4×（依赖 5m/1h 降采样） | 最高 ~10× | 2–3× |
| 内存效率 | 无公开对比 | 比 Prometheus/Thanos 低约 50% | 微服务开销较大，组件多则总内存高 |
| 多租户隔离 | 弱：靠 external label + 查询侧过滤，配错即泄漏 | 中：tenant ID 隔离，但 per-tenant 限额能力弱 | 强：per-tenant 配额、限流、保留期，一等公民 |
| 运维复杂度 | 中高：1,250 个 sidecar 是大问题 | 低：组件少、单二进制可起步 | 高：组件多，通常必须跑在 K8s 上 |
| 横向扩展 | Querier/Store 可扩，写入侧受 Prometheus 分片约束 | 三角色均可扩，vmstorage 需重分片 | 全组件可扩，shuffle sharding / ingest storage |
| 公开规模案例 | 大量中等规模 | 单集群千万级序列常见 | 5 亿活跃序列案例：100+ ingester、30 compactor、50 store-gateway、20 query-frontend |

（数据来源：Onidel 2025 年对比、Grafana 官方容量规划文档与 5 亿序列案例、VictoriaMetrics 官方 benchmark。这些数字多为厂商或社区口径，应视为量级参考而非验收标准。）

**关键的架构判断：Thanos 的侧车模式在 1,250 节点上不成立。** 侧车模型的隐含假设是"Prometheus 实例数在几十个量级"。1,250 个节点若每节点一个 Prometheus，就是 1,250 个 sidecar、1,250 份 WAL、1,250 个需要独立升级的配置；即便改成"每 50 节点一个 Prometheus"（25 个分片），也要处理分片再平衡、单分片热点（某台机器指标暴涨拖垮同分片其他 49 台）。Thanos 真正适合的是**已经深度绑定 Prometheus 生态、且分片数可控**的组织。

**VictoriaMetrics 的性价比优势在中等规模最明显。** 单机版就能吃下 100 K samples/s，意味着 TidalAgent 的**开发态与预发态**可以用一个二进制跑完，生产态再切集群版；同一套 PromQL 兼容语法，迁移成本低。代价是多租户治理偏弱——租户配额要靠上层网关做，不能指望 VM 自己限流。

**Mimir 的优势是"多租户 + 超大规模"这两件事同时要。** TidalAgent 天然是多租户的（每员工一个 namespace），如果未来要把监控能力作为平台能力开放给租户（租户自查自己的 Agent 指标），Mimir 的 per-tenant 配额与查询隔离是刚需。5 亿序列案例给出的组件配比（每 20 M 序列 1 个 compactor）可以直接用来做容量规划。

**推荐路径（渐进式，不押注）：**

- **P0（MVP）**：VictoriaMetrics 集群版（或单机版 + 足够磁盘）承载全部指标，Grafana 直连。理由是组件少、上手快、300 K samples/s 绰绰有余。
- **P1（多租户开放）**：若需要向租户暴露查询能力或出现单集群扩容瓶颈，再引入 Mimir，或采用"VM 存短期热数据 + 对象存储存长期"的双层。
- **不推荐**：从零自建 Thanos 分片体系。除非组织已有 Thanos 运维经验与现成工具链。

### 6.1.3 采集分片：Agent 模式优于 Sidecar 模式

无论后端选谁，采集侧的正确形态是 **Prometheus Agent 模式（或 Grafana Alloy）做无状态分片 + remote_write**：

- 按节点名哈希把 1,250 个 node-exporter / kubelet / DCGM 目标分配到 **8–16 个采集分片**，每分片 2 副本（避免单点）。
- 分片只做 scrape + remote_write，**不落本地 TSDB**，因此可以随时重启、随时扩缩，不存在"分片数据丢失"问题。
- 每个分片前置一个网关（如 vmagent 的 `-remoteWrite.url` 多副本，或 Mimir 的 distributor），做去重与背压。
- 关键取舍：**去重依赖 `external_labels`（replica 标签）**，必须保证同分片的两个副本写入完全相同的序列集合，否则会出现"双写放大"。

这套结构把"1,250 个有状态 Prometheus"降级为"16 个无状态采集器"，是可观测性侧唯一真正影响可用性的架构决策。

### 6.1.4 Loki：日志的坑在"量"不在"查"

10,000 个并发 Agent Pod，若每个 Pod 每秒输出 2 KB 日志，就是 **20 MB/s ≈ 1.7 TB/天**（未压缩）。这个量级会直接击穿任何"全量采集"的方案。TidalAgent 的日志策略必须是**分层 + 采样 + 结构化**：

| 日志类型 | 采集策略 | 保留 | 估算量 |
|---|---|---|---|
| Agent 任务结构化事件（阶段流转、工具调用、LLM 调用摘要） | 全量，JSON 结构化，走 Loki | 30 天 | ~200 GB/天 |
| Agent 容器 stdout（调试输出） | 仅 ERROR/WARN + 1% 采样 INFO | 7 天 | ~80 GB/天 |
| 控制面服务日志 | 全量 | 30 天 | ~5 GB/天 |
| 推理服务日志（vLLM/SGLang） | 全量（量小但关键） | 30 天 | ~10 GB/天 |
| 审计日志 | 全量，独立留存 | 3 年（对象存储） | 极小 |

Loki 的关键配置经验：

- **标签只放低基数维度**：`namespace`、`app`、`level`、`task_type`、`window_id`。**绝不放** `task_id`、`pod_name`（Pod 名带随机后缀，一万任务就是一万个流）。
- **用 structured metadata 承载高基数字段**（Loki 3.x 能力），查询时用 `| task_id="..."` 过滤，而不是靠标签索引。
- **按租户做 limits_config**：`max_streams_per_user`、`max_query_series`、` ingestion_rate_mb`，防止单租户刷爆。
- **对象存储 + 单二进制模式起步**（Loki 3.x 的 `-target=all` 可支撑中小规模），超过 500 GB/天再拆 microservices。

### 6.1.5 OpenTelemetry 追踪：Agent 调用链是"三层嵌套"

Agent 任务的追踪结构与传统微服务不同，它是**任务 → 步骤 → LLM 调用/工具调用**的三层嵌套，且一次任务可能产生数百个 span：

```
task.run (task_id, tenant, task_type, window)
├── step.plan
├── step.tool_call (tool=git.clone)
├── step.llm_call (gen_ai.request.model, input_tokens, output_tokens)
├── step.code_exec (exit_code, duration)
├── step.review
└── step.artifact_upload
```

采样策略必须**按任务整体采样**（tail-based），而不是按 span 随机采样——否则一条链路只有一半 span，无法定位问题。推荐：

- 全量保留 **失败任务** 与 **耗时 > p99 的任务**；
- 成功任务按 **5–10%** 采样；
- 每个任务至少保留根 span 与所有 `llm_call` span 的**摘要属性**（不含完整 prompt），用于成本归因。

一个必须提醒的现实：**OpenTelemetry 的 GenAI 语义约定截至 2026 年 11 月仍全部处于 Development 状态**，且已从主 semconv 仓库迁出到独立仓库 `semantic-conventions-genai`；token 计量相关的属性（尤其是 cache token、reasoning token、多模态拆分）仍在重新设计中。这意味着 TidalAgent **不能把 `gen_ai.*` 属性名当成稳定契约**，必须在 `model-gateway` 内部定义一层自有 schema，再映射到 OTel 属性，版本锁定并随 semconv 演进而调整。

### 6.1.6 Grafana 大盘设计：三张盘，各有各的时间尺度

大盘设计最常见的错误是"把所有指标堆在一张盘上"。TidalAgent 需要三张职责清晰的大盘，对应三种不同的使用者与决策节奏。

**盘一：集群推理大盘（给 SRE / 推理 owner，刷新 30s，时间范围 1h–7d）**

| 分区 | 面板 | 为什么必须 |
|---|---|---|
| 黄金信号 | TTFT p50/p95/p99、TPOT p99、端到端延迟 p99、请求成功率、QPS | 推理 SLO 的唯一真相源，watchdog 的输入 |
| 容量 | 推理队列深度、KV cache 使用率、running/waiting 请求数、prefill:decode 比 | 队列比利用率更早反映饱和（见第三章） |
| GPU 硬件 | SM 利用率、显存、温度、功耗、XID 错误计数、ECC 错误、NVLink/IB 带宽 | XID/ECC 是硬件故障的领先指标 |
| 节点压力 | CPU PSI（`node_pressure_cpu_waiting_seconds_total`）、内存 PSI、load average、steal time | **混部干扰的第一现场**，比应用延迟早 30s–2min |
| 副本与弹性 | 期望/就绪副本数、HPA 伸缩事件、冷启动耗时 | 解释"为什么突然慢了" |
| 变更 | 最近 24h 的 Deployment/ConfigMap 变更标注（Grafana annotations） | 80% 的故障由变更引起 |

**盘二：潮汐调度大盘（给平台 owner，刷新 10s，时间范围 24h–30d）**

| 分区 | 面板 | 说明 |
|---|---|---|
| 窗口状态 | 当前窗口开关、距下次切换倒计时、节假日表命中、手动覆盖标记 | 一眼判断"现在该不该有任务在跑" |
| Headroom | `headroom` 时序 + `θ_start`/`θ_stop` 参考线 + 滞回区间填充 | 最重要的单一面板；建议用 state timeline 显示"准入/暂停/紧急抢占"三态 |
| 队列 | 排队数、按租户/任务类型的堆叠、排队时长 p50/p95/p99、最老任务年龄 | 判断公平性与饥饿 |
| 吞吐 | 准入速率、完成速率、失败速率、按任务类型分列 | |
| 抢占 | 每分钟抢占次数、抢占原因分布、checkpoint 成功/失败率、恢复耗时 p95 | checkpoint 失败率是最容易被忽视的隐患 |
| 排空 | graceful-drain 进度、剩余 Pod 数、超时未退出的 Pod | 窗口关闭前 15 分钟的核心视图 |
| 成本 | 当前 token/s、CPU·h/h、折算 RMB/h、本夜累计 | 让"烧钱速度"可见 |

**盘三：租户大盘（给员工/团队 lead，刷新 60s，时间范围 7d–90d）**

| 分区 | 面板 | 说明 |
|---|---|---|
| 配额 | 并发使用/上限、今日 CPU·h、今日 token、剩余额度（进度条 + 预测耗尽时间） | 预测比现状更有用 |
| 我的任务 | 运行中/排队/今日完成/失败，按类型分列 | |
| 质量 | 成功率、一次通过率、人工接管率、产物采纳率（若已接入 Git） | 见 6.2.3 |
| 效率 | 任务时长 p50/p95、排队时长 p95、单位成功任务成本 | |
| 公平性 | 我的 DRF 份额 vs 应得份额、同队列相对位置 | 让"为什么我的任务排后面"可解释 |
| 异常 | 外联被拒次数、凭据刷新失败、沙箱逃逸拦截 | 安全信号对租户可见能提升信任 |

三张盘共享同一套变量（`$cluster`、`$tenant`、`$window`），但**不要共享时间范围**——SRE 看 1 小时，平台看 24 小时，租户看 7 天，强行统一会让每张盘都难用。

### 6.1.7 Alertmanager：分级、分组、抑制

告警设计的目标不是"发现所有异常"，而是"让该被叫醒的人被叫醒，且只被叫醒一次"。

**分级（按"人需要多快响应"而非"多严重"）：**

| 级别 | 定义 | 通道 | 响应时限 | 示例 |
|---|---|---|---|---|
| P0 | 推理 SLO 已击穿或即将击穿，业务受损 | 电话 + IM + 工单 | 5 分钟 | TTFT p99 > 阈值持续 5m；GPU XID 79（掉卡）；watchdog 失联；apiserver 不可用 |
| P1 | 平台能力退化，但有降级路径 | IM + 工单 | 30 分钟 | headroom < θ_stop 但窗口仍开；抢占率 > 10 次/分；checkpoint 失败率 > 5%；Loki 丢弃日志 > 1% |
| P2 | 需要处理但不紧急 | 工单 | 1 个工作日 | 租户配额 > 90%；单模板失败率 > 20%；etcd 磁盘 > 70% |
| P3 | 趋势与容量 | 仅大盘 | 周会 | 序列数周环比 > 20%；存储 30 天预测打满 |

**分组（group_by）**：`[cluster, service, severity]`，`group_wait: 30s`，`group_interval: 5m`，`repeat_interval`: P0 1h / P1 4h / P2 24h。分组的目的是把"一次故障引发的 50 条告警"压成 1 条。

**抑制（inhibit_rules）——这是最容易被忽略、也最能减少告警疲劳的部分：**

| 源告警 | 被抑制告警 | 理由 |
|---|---|---|
| `ClusterDown` | 该集群所有 `*Down`、`HighLatency` | 根因已知，下游全是噪声 |
| `InferenceSLOBreach` | `TidalTaskFailed`、`TidalTaskSlow` | 任务失败是**结果**不是原因，先修推理 |
| `NodeNotReady` | 该节点所有 Pod 级告警 | 节点没了，Pod 告警无意义 |
| `WindowClosed` | `QueueBacklog`、`NoAdmission` | 窗口关闭时排队是**预期行为** |
| `MaintenanceSilence` | 全部 P1/P2 | 维护窗口 |
| `WatchdogStale` | `HeadroomLow` | 指标过期时 headroom 不可信，报"数据源故障"而非"容量不足" |

**一个反直觉但重要的实践：给"告警本身"做 SLI。** 统计每周 P0 告警中"真实需要人工介入"的比例（precision）与"漏报"次数（recall）。若 precision < 50%，说明阈值需要调整或抑制规则缺失；持续跟踪这个指标，比不断加告警更能提升可观测性。

### 6.1.8 对 TidalAgent 的启示

1. **选 VictoriaMetrics 起步，把 Mimir 作为"多租户开放"时的升级路径**，不要在 P0 阶段为 5 亿序列的架构付复杂度税。
2. **采集侧用 Agent 模式分 8–16 片无状态部署**，坚决避免 1,250 个 sidecar；这是可用性红线。
3. **在 SDK 层硬性禁止高基数标签**：`task_id`、`pod_name`、`trace_id`、`prompt_hash` 一律不得进入 metric label，只允许进 exemplar / structured metadata / trace。建议在 CI 里加一条 lint 规则检查 dashboard 与 recording rule 的 label 使用。
4. **`node_pressure_cpu_waiting_seconds_total` 是混部干扰的第一预警信号**，必须与推理 TTFT 同图对照，并在 watchdog 中作为 headroom 的输入之一。
5. **三张盘三种时间尺度**，不要把 SRE 盘和租户盘合并；共享变量但不共享时间范围与刷新率。
6. **告警抑制规则要和窗口状态耦合**：窗口关闭时的队列积压不是故障，必须抑制，否则每晚都会产生一轮无效告警，两周内团队就会开始忽略所有告警。

---

## 6.2 LLMOps：追踪、计量、评估、路由

### 6.2.1 LLM 调用追踪：三种形态的取舍

| 方案 | 形态 | 优势 | 局限 | 适用 |
|---|---|---|---|---|
| **Langfuse**（自建 OSS） | 完整平台：trace、prompt 管理、dataset、eval、成本看板；2025 年 6 月转 MIT 许可后核心功能全部开源 | 开箱即用、UI 对产品/业务方友好、原生 token 成本聚合、支持自托管满足数据不出域 | 需要额外维护一套 Postgres + ClickHouse + Redis + S3；深度定制要改源码 | **TidalAgent 的首选**：作为"业务侧追踪 + 评估"的界面层 |
| **OpenLLMetry**（Traceloop SDK） | 纯 instrumentation：把 OpenAI/LangChain/LlamaIndex 调用自动转成 OTel span | 厂商中立、标准 OTel 出口、可接入任意后端（Tempo/Jaeger/Datadog） | 只是埋点层，不含存储/UI/评估；属性命名随 semconv 漂移 | **作为埋点标准**：所有 Agent runtime 统一用它（或等价 OTel SDK）产生 span |
| **自建（gateway 侧埋点）** | 在 `model-gateway` 内记录每次调用 | 与计费同源、无法绕过、可强制注入租户/任务上下文 | 只能看到经过网关的调用；Agent 内部的工具调用看不到；UI 要自己写 | **必须做**：作为"计费与审计"的权威账本，与追踪互为校验 |

**推荐组合：三层并存，各司其职。**

```
Agent Runtime ──(OpenLLMetry/OTel SDK)──► OTel Collector ──► Tempo/Jaeger（技术排查）
                                    └────► Langfuse（业务/产品视角、评估）
Model Gateway ──(自有计量中间件)──────► ClickHouse（计费权威账本）+ Prometheus（实时速率）
```

三者的关系必须明确：**gateway 账本是"钱"的真相，Langfuse 是"行为"的真相，Tempo 是"性能"的真相。** 三者对不上是常态（采样、重试、超时），差异要能被解释，而不是强行对齐。

**一个容易踩的坑**：Agent 的 LLM 调用往往是**流式**的，token 计数在流结束时才确定；若任务在流中途被抢占，gateway 侧只能记录"已产生但未完成"的部分。这部分**必须计费**（GPU 已经烧了），但不应计入"成功调用"。账本要区分 `billed_tokens` 与 `successful_tokens` 两个字段，否则重跑会造成租户看到的数字凭空翻倍。

### 6.2.2 Token 计量与成本分摊

**计量维度（最小集合）：**

| 字段 | 含义 | 来源 |
|---|---|---|
| `prompt_tokens` | 输入 token（含 system prompt、历史、工具返回） | 推理服务返回的 usage |
| `completion_tokens` | 输出 token | 同上 |
| `cached_tokens` | 前缀缓存命中（vLLM APC / SGLang RadixAttention） | 推理服务扩展字段；若无则按 0 |
| `reasoning_tokens` | 思维链 token（若模型区分） | 同上 |
| `model`、`endpoint`、`tenant`、`task_id`、`template_id` | 归因维度 | gateway 注入 |
| `billed` vs `successful` | 是否计入成功调用 | gateway 判定 |

**内部结算价的推导（测算）。** 内部推理没有"每百万 token 单价"这种现成价格，必须从 GPU 成本反推，否则计费就是拍脑袋。

单节点 H800（8 卡）成本：

| 项目 | 取值 | 说明 |
|---|---|---|
| 采购价 | 210 万元/台 | 2025 年国内 8 卡 H800 整机口径（约 29 万美元） |
| 折旧年限 | 5 年 | 直线折旧，残值按 0 |
| 年折旧 | 42 万元 | 210 / 5 |
| 年运维（保修、备件、网络分摊） | 约 8 万元 | 按采购价 4% 估 |
| 整机功耗 | 4–5 kW | 8 × 350 W GPU + 2 路 CPU + 内存/风扇 |
| PUE | 1.3 | 国内新建数据中心常见值 |
| 电价 | 0.6 元/kWh | 工商业口径 |
| 年电费 | 5 kW × 1.3 × 8,760 h × 0.6 ≈ 3.4 万元 | |
| **年总成本** | **≈ 53.4 万元** | |
| **每小时成本** | **≈ 61 元/节点·h** | 53.4 万 / 8,760 |
| **每 GPU·h** | **≈ 7.6 元** | 61 / 8 |

若该节点以 TP8 部署一个 671B 级 MoE 模型，批处理下聚合吞吐按 **2,000 tok/s**（输出侧）估算：

```
每百万输出 token 成本 = 7.6 元/GPU·h × 8 GPU ÷ (2000 × 3600 / 1e6)
                     = 60.8 ÷ 7.2
                     ≈ 8.4 元 / 百万 token
```

再考虑实际吞吐波动（1,000–3,000 tok/s），内部成本区间约 **5.6–17 元/百万输出 token**。作为对照，公有 API 的同级别模型价格通常在数十至上百元/百万 token 量级，**内部推理的成本优势在 3–10 倍**——这也是"把 Agent 跑在自己的卡上"而不是调外部 API 的根本理由。

（口径说明：本节 61 元/节点·h 是**单机自持成本**，只含折旧、电费与整机保修，不含网络/存储/运维人力分摊；6.4.1 从集群总账反算出的 55 元/节点·h 已包含这些分摊项，两者相差约 10%，属正常口径差异。做计费时建议以 6.4.1 的集群口径为准，本节数字仅用于推导 token 成本的数量级。）

**分摊模型（三层）：**

```
任务成本 = Σ(llm_calls) [ (prompt_tokens × p_in + completion_tokens × p_out
                          + cached_tokens × p_cache) / 1e6 ]
         + cpu_hours × p_cpu
         + 存储/网络分摊（按产物大小，可选）
```

其中 `p_cpu` 由"节点小时成本 ÷ 可分配 vCPU 数"得出：61 元/h ÷ 192 vCPU ≈ **0.32 元/vCPU·h**（按满载可分配计）。但**计费不应按满载计**——若按 0.32 计，夜间一个 2 vCPU × 8h 的任务就是 5.1 元，看起来不贵，但会让租户误以为"CPU 很值钱"，从而不敢提交任务。

**关键设计：CPU 计费采用"象征性价格 + 配额约束"而非"成本回收"。** 建议 `p_cpu` 定为真实成本的 **10–20%**（约 0.03–0.06 元/vCPU·h），理由是：夜间 CPU 的增量成本接近于零（见 6.4.2），计费的目的不是回收成本，而是**制造稀缺感、防止滥用、提供公平性依据**。真正的成本约束应通过**配额**（并发上限、每日 CPU·h 上限）实现，而不是通过价格。

**成本分摊的四个必须回答的问题：**

1. **空闲成本归谁？** 集群整体空闲（无任务）的成本归平台，不摊给租户。否则租户会为"平台没排满"买单，激励完全错误。
2. **抢占重跑怎么算？** 第一次执行（被抢占）按实际消耗计费，但打 **50% 折扣**或计入平台侧"可靠性成本"。理由：抢占是平台行为，不是租户过错；全额计费会让租户不敢提交长任务。
3. **共享资源（embedding 服务、向量库）怎么摊？** 按调用次数摊，不按时间摊。
4. **showback 还是 chargeback？** **先 showback 至少一个季度**。让租户看到数字、提出异议、修正口径，再谈扣预算。跳过 showback 直接 chargeback 是成本治理项目失败的头号原因。

### 6.2.3 Agent 任务质量评估：四个层级、九个指标

Agent 的"成功率"是个陷阱指标——任务"完成了"不等于"有用"。建议按四个层级定义指标：

| 层级 | 指标 | 定义 | 目标值（建议） | 采集方式 |
|---|---|---|---|---|
| L1 执行 | 任务成功率 | 状态机到达 SUCCEEDED / 总提交 | ≥ 90% | 平台原生 |
| L1 执行 | 一次通过率 | 无重试即成功 / 总提交 | ≥ 75% | 平台原生 |
| L1 执行 | 抢占恢复成功率 | 从 checkpoint 恢复并最终成功 / 被抢占任务 | ≥ 95% | 平台原生 |
| L2 质量 | 产物合格率 | 通过自动校验（编译/测试/lint/schema） / 成功任务 | ≥ 80% | 任务处理器内置 |
| L2 质量 | 人工接管率 | 需要人工修改或重做的任务 / 成功任务 | ≤ 25% | 控制台"需要修改"按钮 + Git 回滚信号 |
| L2 质量 | 返工率 | 同一需求 7 天内被重新提交 / 总需求 | ≤ 15% | 需求指纹去重 |
| L3 价值 | 产物采纳率 | PR 被 merge / 提交的 PR；文档被归档 / 生成的文档 | ≥ 55% | Git/文档系统 webhook |
| L3 价值 | 单位成功任务成本 | 总成本 / 被采纳产物数 | 持续下降 | 计费 + 采纳数据 join |
| L4 体验 | 排队时长 p95 | 从 QUEUED 到 ADMITTED | ≤ 30 min（夜间） | 平台原生 |

**为什么"人工接管率"比"成功率"更重要：** 一个成功率 95%、但 40% 需要人工大改的系统，其净价值可能为负——因为人工审查的时间成本超过了节省的时间。业界对 Agent 能力的公开测量也支持这种谨慎：SWE-bench Verified 在 2025 年已被认为饱和（头部 >70%），但同批模型在更长程的 SWE-Bench Pro 上只有约 23%，说明**基准分数与真实长任务可用性之间存在约 3 倍的落差**。TidalAgent 不能用公开 benchmark 分数替代自有任务集上的实测。

**评估的最小可行闭环：**

1. **黄金任务集**：从真实提交中抽样 200–500 个任务，人工标注"期望产物"，作为回归测试集。每次模型/提示词/运行时升级都跑一遍。
2. **LLM-as-judge 做初筛**（成本低、覆盖广），**人工抽检 5%** 校准 judge 的准确率。judge 与人工的一致率（Cohen's kappa）低于 0.6 时，judge 结果不可用于决策。
3. **在线信号优先于离线评估**：采纳率、接管率是"用脚投票"的真实信号，权重应高于任何离线分数。

### 6.2.4 模型路由与降级

**路由维度（按决策成本从低到高）：**

| 维度 | 规则示例 | 收益 |
|---|---|---|
| 任务类型 | code_eval → 强模型；doc_summary → 小模型 | 直接降本 30–50% |
| 输入长度 | > 32K token 走长上下文专用端点 | 避免 KV cache 打爆 |
| 租户等级 | 免费租户走小模型 + 更低并发 | 成本分层 |
| 时段 | 高峰期限流降级，夜间全量 | 保护推理 SLO |
| 模型健康 | 错误率 > 5% 或 p99 超阈值 → 自动切备用端点 | 可用性 |
| 预算 | 单任务 token 预算剩余 < 20% → 提示"即将超预算" | 防失控 |

**降级链（必须显式、可观测、可回滚）：**

```
主模型（大） → 备用模型（同规模，不同端点）
            → 小模型（能力降级，明确告知用户）
            → 模板/规则兜底（不调 LLM）
            → 排队重试（不降级，等容量）
```

三个原则：

1. **降级必须对用户可见**。产物里标注"由降级模型生成"，否则用户会把质量下降归因于"平台变差了"。
2. **降级必须有熔断计数**。连续降级超过 N 次或持续 T 分钟，应触发 P1 告警，而不是静默地一直降级。
3. **降级不能跨越"能力边界"**。代码修改任务从大模型降级到小模型，可能产出**看似正确但实际有 bug** 的代码——这比直接失败更危险。此类任务应"排队等待"而非"降级执行"。

**成本护栏：** 每个任务在提交时估算 token 预算（按任务类型的历史 p90），运行时累计消耗超过预算 120% 则**中止并 checkpoint**，返回"预算耗尽"而非"失败"。这条规则能拦住绝大多数 Agent 死循环导致的成本爆炸。

### 6.2.5 对 TidalAgent 的启示

1. **gateway 账本 + Langfuse + OTel 三层并存，各管一件事**；不要试图用一套系统同时满足计费、排查、评估，三者对数据的要求互相冲突。
2. **`billed_tokens ≠ successful_tokens`**，抢占与流式中断必须单独记账，并在 UI 上解释，否则第一次账单争议就会摧毁信任。
3. **CPU 计费定象征价（真实成本的 10–20%），用配额而非价格做约束**；把 CPU 定成"成本价"会抑制使用，与平台目标相反。
4. **先 showback 一个季度再 chargeback**，并把"空闲成本归平台""抢占重跑打折"两条写进计费规则文档，事前公示。
5. **把"人工接管率"和"产物采纳率"作为北极星指标**，成功率只是过程指标；公开 benchmark 分数不能替代自有任务集的实测。
6. **降级链要区分"可降级任务"与"不可降级任务"**：摘要/分类可降级，代码修改/数据变更不可降级，只能排队。

---

## 6.3 业界潮汐与混部案例

这一节是全章的事实基础。所有案例都遵循同一个结构：**在线负载有潮汐 → 离线负载可延迟 → 用某种机制把两者叠在同一批机器上 → 用隔离与抢占保证在线 SLO → 拿到利用率提升**。差别只在"叠的方式"（同机混部 vs 整机切换）、"隔离的强度"（cgroup vs 内核态 vs 整机）、"代价的形态"。

### 6.3.1 Google Borg 与 Autopilot：统计复用的原点

**Borg（2015, EuroSys）** 确立了"在线 + 离线同机混部 + 统计复用超卖"的基本范式：所有任务共享一个 cell，按优先级抢占，在线服务（prod tier）可以驱逐批处理（best-effort/batch tier）。

**Borg: the Next Generation（2020, EuroSys）** 用 2019 年的 8 个 cell 的 trace 做了量化对比，几个可直接引用的结论：

- 相比 2011 年，**机器 CPU 中位利用率提升了 20–40%，内存中位利用率提升了 3–30%**；且利用率分布更集中（CCDF 更陡），说明调度器在"削峰填谷、避免过载机"上做得更好。
- **best-effort batch 层现在占 cell 容量的约 20%**（CPU 与内存均是），这是利用率提升的主要来源。
- 超卖是刻意的：论文提到某些 cell 把 **约 140% 的内存容量**分配给了 best-effort 层，依赖统计复用与 OOM 兜底。
- 但论文自己也承认："尽管付出了巨大努力，计算与内存的**平均利用率仍然相对较低**"，并把"能推到多高"列为开放问题。

**Autopilot（2020, EuroSys）** 解决的是另一个维度的问题：用户手动设置的 request 普遍过大。Autopilot 用历史用量自动推荐 request/limit，公开结果是：

- 受 Autopilot 管理的作业，资源 **slack 约 23%**；人工管理的作业约 **46%**——**浪费减半**。
- 上线时 Autopilot 管理的作业已占 Google 全集群资源用量的 **48% 以上**。

**代价：** 统计复用意味着**必须有能力处理"超卖被戳破"的时刻**——OOM kill、CPU 争抢、延迟抖动。Borg 的做法是优先级 + 抢占 + 大量冗余；这套机制对"任务必须可中断"有强假设。

**对 TidalAgent 的映射：** TidalAgent 的 Agent 任务是"天然的 best-effort batch"——可抢占、可重试、可 checkpoint。这正是 Borg 模型中收益最高、风险最低的那一层。区别在于：Borg 的 batch 是 MapReduce 式的短任务，Agent 任务是**长时、有状态、外部依赖多**的，抢占代价更高，因此 checkpoint 协议的质量直接决定了能超卖到多深。

### 6.3.2 阿里巴巴：从 10% 到 40%，四年三步

阿里是国内混部最完整的公开案例，其演进路径（阿里云官方博客《Evolution of Alibaba Large-Scale Colocation Technology》）给出了罕见的端到端数字：

| 阶段 | 时间 | 规模 | 关键动作 |
|---|---|---|---|
| 概念验证 | 2014 | — | 提出在线/离线混部 |
| 原型 | 2015 | 数百台 | Sigma（在线）+ Fuxi（离线）双调度器 |
| 内部生产 | 2016 | ~200 台 | 引入 level-0 仲裁调度器 |
| 规模化 | 2017 | 数千台 | 双 11 实战 |
| 目标 | 2018 | 数万台 | — |

**核心数字：**

- 非混部的在线机房，CPU 日利用率约 **10%**；混部后集群日均约 **40%**（文章开头另处写 45%，原文自身存在不一致，引用时建议取"约 40%"并注明区间）。
- **"不到 5% 的在线服务受到混部干扰"**——这是阿里的官方口径，也是混部可接受性的经验基准。
- 双 11 2017：整体 37.5 万笔/秒，其中混部集群贡献 1 万笔/秒。
- 日常离线作业消耗 **90% 以上**的资源，大促压测时降到 50/50——**大促期间离线必须让路**。

**技术要点：**

- **两个调度器都认为自己拥有整台机器**（"把一个 CPU 切成两半"），通过 level-0 调度器仲裁容量。
- CPU 隔离：超线程配对、调度器参数调整、**L3 cache 分区**；内存：带宽隔离 + OOM kill 顺序；磁盘：IO 带宽上限；网络：每主机限速 + 端到端分级 QoS。
- **CPU suppression**：在线需求回升时回收核心，离线任务被挂起（不是杀死），这是"秒级让路"的关键。
- 内存超卖：Java heap 之外的空闲内存被测量后借给可降级的批处理，但保留 buffer 应对在线突发。

**代价与教训（原文明确列出）：**

1. **收益只在规模足够大时出现**（"只有当资源和成本达到一定规模，收益才显现"）。
2. **互补性是前提**：在线白天高峰、批处理夜间高峰，且批处理能容忍重试与降级——**且重试必须由系统承担，不能推给用户**。
3. **硬件不匹配是最大障碍**，尤其是磁盘（离线机队 HDD 为主，需要计算存储分离）。
4. **大促必须让步**：资源要让给在线，批处理降级。
5. **渐进式去风险**：内部试点一年 → 数千台 → 大规模；单元化保证故障局部化。

**对 TidalAgent 的映射：** 阿里的"CPU suppression（挂起而非杀死）"与 TidalAgent 的"checkpoint + 重排队"是同一问题的两种解法。挂起的恢复成本更低（内存态保留），但实现依赖内核/cgroup 深度定制；checkpoint 的恢复成本更高（要重新加载状态），但**无需修改内核、跨节点可迁移**。TidalAgent 应选后者，代价是必须把 checkpoint 做快（目标：< 30s 完成快照并让出资源）。

### 6.3.3 字节跳动 Katalyst：整机切换的"潮汐节点池"

Katalyst 是字节开源的 QoS 资源管理系统，其 **tidal colocation（潮汐混部）** 模式与 TidalAgent 的语义最接近——不是同机混部，而是**把节点池按时间整机切换归属**。

机制（来自官方文档）：

- 节点打标 `tidal-node-pool=<name>` 加入潮汐池；控制器给节点打 `tide.katalyst.kubewharf.io/node-type=online|offline` 并加 taint。
- `TideNodePool` CR 配置保留比例，示例为 `reserve: offline: 25%, online: 10%`——即无论何时，**离线侧至少保留 25% 的节点、在线侧至少保留 10%**，防止任一侧饿死。
- 切换由两个机制驱动：在线副本的 HPA/CronHPA 在夜间缩容释放容量；控制器按 Pod request 计算在线所需节点数，把剩余节点整机划给离线。
- 关键特性：**一个节点要么跑在线、要么跑离线，不混跑**。因此**没有"回收资源"的概念，也不需要业务改造**——这是它相对同机混部的最大优势。

官方 demo（6 worker）展示了行为：20 个在线副本 → 5 在线节点 + 1 离线节点（多余 Pod Pending）；在线缩到 5 副本后 → 2 在线 + 4 离线，此前 Pending 的离线 Pod 开始运行。

**代价：**

- **粒度粗**：整机切换意味着"差 1 个 Pod 就得多占一整台机器"，碎片率高于同机混部。
- **切换有延迟**：需要等在线 Pod 真正退出、节点 ready 状态翻转，分钟级而非秒级。
- **强依赖 HPA 质量**：如果在线副本没有按预期缩容，离线侧就拿不到节点——潮汐的"潮"是由在线侧的弹性驱动的。
- **不适合突发回潮**：若白天流量提前到来，离线任务只能被驱逐（而非挂起），恢复成本高。

**对 TidalAgent 的映射：** Katalyst 的"整机切换 + 双侧保留比例"是一个**极其适合作为 TidalAgent 兜底策略**的设计。当 watchdog 判定 headroom 不足、而同机混部的驱逐又不够快时，可以退化为"整机让路"：把若干节点的 Agent Pod 全部 drain，节点归还推理。TidalAgent 应同时实现两档：**默认同机混部（细粒度、高利用率）+ 紧急整机让路（粗粒度、强保护）**。

### 6.3.4 腾讯 Crane：原地调整与 FinOps 视角

Crane 是腾讯开源的 FinOps 平台（`gocrane/crane`），其资源优化模型的核心是同时压缩两类浪费：

- **Resource Slack**：request 与 limit 之间的差距（申请了但没用）。
- **Usage Slack**：limit 与实际用量之间的差距（分配了但没用）。

手段包括：基于历史用量的推荐（类似 VPA）、**原地资源调整（in-place resize，不重启 Pod 改 request/limit）**、动态调度器（按实际负载而非 request 调度）、以及"节点放大"（在安全边界内提高节点可分配资源）。

腾讯公开的**具体利用率提升数字少于阿里**，更多是产品化能力与开源组件的披露。这一点在引用时需诚实：Crane 的价值在于**工程可复用性**（组件开源、与 K8s 原生兼容），而非可引用的规模数字。

**对 TidalAgent 的映射：** "原地调整"对 Agent 场景意义有限（Agent Pod 生命周期短），但 **"按实际用量而非 request 调度"** 的思想可直接借用：TidalAgent 的 headroom 计算若基于"节点已分配 request"，会系统性低估可用容量（因为推理 Pod 的 request 通常远大于实际用量）；应基于**实际用量 + 安全边际**。

### 6.3.5 Meta MAST：两级调度与"时间解耦"

Meta 的 MAST（OSDI '24）是全球跨数据中心训练调度器，核心设计是三个解耦：

- **时间解耦**：调度决策与作业启动解耦，调度器可以提前很久做全局规划，而不必等资源就绪。
- **范围解耦**：全局调度器只做"哪个 DC、大概什么时候"，本地调度器做"哪台机器"。
- **两级调度**：避免单点全局状态爆炸。

MAST 的公开材料更强调**训练作业的排队时间与碎片率**，而非"混部利用率"。这与 TidalAgent 的场景有本质差异：训练作业是 gang scheduling（全有或全无），Agent 任务是独立 Pod，前者对碎片极度敏感，后者不敏感。**可借鉴的是"两级 + 时间解耦"的架构，而不是它的调度算法。**

**对 TidalAgent 的映射：** TidalAgent 的 `tidal-scheduler`（全局，决定准入与配额）与 `kube-scheduler`（本地，决定落哪台）已经是两级结构；可以进一步引入"时间解耦"——在窗口开启前 30 分钟就预计算"本夜可准入名额曲线"，而不是每 5 秒重新算一次，这样能给租户更准确的"预计开始时间"。

### 6.3.6 Microsoft Singularity：透明抢占与弹性伸缩

Singularity（arXiv 2202.07848）是微软的全球 AI 加速器调度服务，其核心主张是：**每个作业默认就是可抢占、可迁移、可弹性伸缩的，且无需用户改代码或使用特殊库**。

- 作业可以被暂停、迁移到不同节点/集群/数据中心/区域，并从**精确的中断点**恢复。
- 可以在同类型加速器集合上动态扩缩容。
- 支持数据并行、流水线并行、模型并行。
- 声称对稳态性能影响"可忽略"。

Singularity 的公开摘要**没有给出具体的利用率提升百分比**，引用时不应编造数字。它的价值在于**设计哲学**：把"可抢占"从事后补丁变成**平台的默认契约**，而不是要求每个业务自己实现 checkpoint。

**对 TidalAgent 的映射：** TidalAgent 目前把 checkpoint 作为"任务处理器的责任"，这是**契约层面的弱点**——只要有一个处理器没实现好，整个抢占机制就在那里失效。更稳的做法是**运行时层提供通用 checkpoint 原语**（文件系统快照 + 进程状态导出 + 外部状态登记），处理器只需声明"哪些状态需要保存"，而不是自己实现序列化。这与 Singularity 的思路一致：**可靠性由平台提供，不由业务提供**。

### 6.3.7 AWS EC2 Spot 与 Karpenter：把"被抢占"变成商品

Spot 是商业化最彻底的"潮汐算力"：AWS 把闲置容量以最高 **90% 折扣**出售，代价是 **2 分钟中断通知**。

实践数据（均为第三方口径，差异较大）：

| 来源 | 场景 | 节省 |
|---|---|---|
| CAST AI | Karpenter + 部分 Spot | 59% |
| CAST AI | Karpenter + 全 Spot | 最高 77% |
| Tinybird | EKS + Karpenter + Spot | 整体 20%，CI/CD 场景最高 90% |
| LabLabs | Spot 管理 + 资源优化 | 25–40% |
| AWS 官方 | Spot 相对 On-Demand | 最高 90% |

Karpenter 的关键能力是 **consolidation**：持续把 Pod 重排到更便宜/更合适的实例上，包括 spot-to-spot 迁移。其 disruption 控制器同一时刻只执行一种 disruption（Node Repair → Drift → Consolidation），避免"边修边迁"的混乱。

**代价（这是最值得 TidalAgent 学习的地方）：**

- **2 分钟通知**是硬约束，应用必须在这之内完成 checkpoint 或优雅退出。
- **中断率不可控**：Spot 的中断率随容量供需波动，同一实例类型在不同 AZ 差异巨大。
- **consolidation 会造成"自己打断自己"**：为了省钱主动迁移，反而增加了中断次数。Karpenter 用 `budgets` 限制并发 disruption 数量来控制这个副作用。

**对 TidalAgent 的映射：** Spot 的"2 分钟通知 + 应用自行 checkpoint"是 TidalAgent 抢占协议的**现实参照**。建议 TidalAgent 把 graceful-drain 的默认窗口从 15 分钟分级为：**普通让路 15 分钟（窗口关闭）、紧急抢占 2 分钟（SLO 击穿）**，并对"2 分钟内无法完成 checkpoint"的任务标记为"不可紧急抢占"，只在普通让路时处理。

### 6.3.8 GPU 云：CoreWeave / Lambda 的利用率叙事

GPU 云厂商公开的是**合约与性能**，而非车队利用率：

- CoreWeave 声称在 Hopper GPU 上 **MFU（Model FLOPS Utilization）超过 50%**，并称其集群性能比替代方案高 **20%**（厂商口径）。
- Lambda 等 Neocloud 的公开材料以定价、容量扩张、IB 网络为主，**不披露车队平均利用率**。
- 第三方（CAST AI 2025 报告）给出的行业基线反而更刺眼：抽样 K8s 集群的**平均 CPU 利用率仅 8%**，内存约 **20%**。

这组对比说明一件事：**"利用率"在 GPU 云是一个营销禁区**——因为真实数字通常不好看。TidalAgent 在对外论证时，应使用**自己的实测基线**（夜间 GPU 节点 CPU 利用率、推理队列深度、TTFT 分布），而不是引用厂商的 MFU。

**对 TidalAgent 的映射：** 上线前必须先做 **2–4 周的基线测量**：记录每节点每小时的 CPU 使用率分布、推理 Pod 的 request vs 实际用量、TTFT/TPOT 的日周期。没有基线，ROI 测算就是空中楼阁，且无法证明"提升"确实发生了。

### 6.3.9 横向对比：收益、机制与可迁移性

| 系统 | 混部机制 | 公开收益 | 主要代价 | 对 TidalAgent 的可迁移性 |
|---|---|---|---|---|
| Google Borg | 同机统计复用 + 优先级抢占 | 中位 CPU 利用率 +20–40%（2011→2019）；batch 占容量 ~20%；部分 cell 内存分配达 140% | 高频抢占、OOM、复杂度极高 | 高：Agent 即 batch 层 |
| Google Autopilot | 自动推荐 request/limit | slack 46% → 23%；覆盖 48% 车队用量 | 依赖历史数据、冷启动差 | 高：可直接借鉴"按历史 p90 设 request" |
| 阿里统一调度 | 同机混部 + CPU suppression + 内核隔离 | 日 CPU 利用率 10% → ~40%；<5% 在线服务受干扰 | 4 年演进、硬件不匹配、大促让路 | 中高：机制可借鉴，内核定制不可搬 |
| 字节 Katalyst | 整机潮汐切换 + 双侧保留 | 文档未给统一数字；机制清晰 | 粒度粗、切换分钟级、依赖 HPA | **极高**：可作为紧急让路兜底 |
| 腾讯 Crane | 原地调整 + 按实际用量调度 | 公开数字少 | 生态依赖 | 中：借用"按实际用量算 headroom" |
| Meta MAST | 两级调度 + 时间解耦 | 强调排队与碎片，非混部 | 面向 gang 训练 | 中：借鉴两级与预计算 |
| Microsoft Singularity | 透明抢占 + 弹性伸缩 | 摘要未给百分比 | checkpoint 开销 | 高：平台提供 checkpoint 原语 |
| AWS Spot + Karpenter | 商业化闲置容量 + 自动整合 | 折扣最高 90%；实践 20–77% | 2 分钟通知、中断率波动 | 高：抢占窗口分级 |
| GPU 云（CoreWeave 等） | 专用集群、合约容量 | MFU >50%（厂商口径），不披露车队利用率 | 不适用 | 低：仅作性能参照 |
| 行业基线 | — | K8s 平均 CPU 8%、内存 20% | — | 用于论证"起点很低" |

### 6.3.10 对 TidalAgent 的启示

1. **Agent 负载在混部光谱上处于"最优位置"**：可延迟、可重试、可 checkpoint、对延迟不敏感——比阿里的批处理更适合混部，比 Meta 的训练作业更容易调度。这是 TidalAgent 最大的结构性优势，应在立项材料中明确论证。
2. **采用"两档让路"设计**：默认同机混部（细粒度）+ 紧急整机切换（Katalyst 式，粗粒度强保护）。单一机制无法同时满足"高利用率"与"强 SLO 保护"。
3. **双侧保留比例是必须的**（参考 Katalyst 的 `offline: 25% / online: 10%`），否则任何一侧都可能在极端情况下被饿死；TidalAgent 应设置"任何时刻至少保留 N 个节点给推理"的硬约束。
4. **抢占窗口分级**：普通让路 15 分钟、紧急抢占 2 分钟（对齐 Spot 的现实约束），并据此给任务打"可紧急抢占"标签。
5. **checkpoint 由平台提供原语，而非业务自行实现**（Singularity 的教训）；否则抢占机制的可靠性取决于最差的那个处理器。
6. **上线前必须做 2–4 周基线测量**；对外只引用自己的数字，不引用厂商 MFU。

---

## 6.4 成本收益模型

### 6.4.1 H800 集群的成本结构

按 1,250 台 8 卡节点（10,000 卡）测算：

| 项目 | 单价/参数 | 年成本 | 占比 |
|---|---|---|---|
| 采购（capex） | 210 万元/台 × 1,250 = 26.25 亿元 | 折旧 5.25 亿元/年（5 年直线） | 86.5% |
| 电力 | 5 kW/台 × 1.3 PUE × 8,760 h × 0.6 元/kWh × 1,250 | 0.43 亿元/年 | 7.1% |
| 运维/保修/网络 | 按采购价 1.5% 计（3 年整机保修已含在采购价内） | 0.39 亿元/年 | 6.4% |
| **合计** | | **约 6.07 亿元/年** | 100% |

（说明：若把运维按 4% 计会得到 1.05 亿元/年，与折旧同量级，明显偏高；实际整机保修通常 3 年含在采购价内，故按 1.5% 重估。此处的口径选择会直接影响下文"单 vCPU 小时成本"，读者若要替换为自己的财务口径，只需按同一结构重算。）

折算到时间与资源：

```
每年小时数            = 8,760
集群小时成本          = 6.07 亿 / 8,760 ≈ 6.93 万元/小时
单节点小时成本        = 6.93 万 / 1,250 ≈ 55.4 元/节点·h
单 GPU 小时成本       = 55.4 / 8 ≈ 6.9 元/GPU·h
单 vCPU 小时成本      = 55.4 / 192 ≈ 0.29 元/vCPU·h（按可分配 192 vCPU 计）
```

这三个数字（6.9 元/GPU·h、55 元/节点·h、0.29 元/vCPU·h）是后续一切测算的锚点，建议写入平台文档作为"官方单价"。

### 6.4.2 "夜间闲置 CPU 机会成本 ≈ 0"的严格论证

这是整个项目的经济学基石，必须论证清楚，否则财务会按 0.29 元/vCPU·h 全额计入成本，把一笔好生意算成亏损。

**第一步：名义成本（错误但常见的算法）**

```
夜间窗口：工作日 20:00–08:00（12h）× 5 + 周末 48h = 108 h/周
可复用 CPU：100 vCPU/节点 × 1,250 节点 = 125,000 vCPU
名义容量成本 = 125,000 × 108 × 0.29 ≈ 391 万元/周 ≈ 1,570 万元/月
```

这个数字会吓退任何决策者。但它**错在把沉没成本当边际成本**。

**第二步：增量成本（正确算法）**

节点**本来就为推理开机**——夜间的推理服务仍在运行（低峰但非零），服务器电源、风扇、网络、运维人员全部已支付。Agent 负载带来的**真实增量**只有三部分：

| 增量项 | 估算 | 说明 |
|---|---|---|
| CPU 从 idle 到 busy 的功耗 | 100 vCPU 满载约增加 60–100 W/节点（按每核 0.6–1 W 估，含 VRM 损耗） | 现代 Xeon/EPYC 的 idle 与满载功耗差远小于 TDP 差 |
| 内存带宽/控制器功耗 | ~10–20 W/节点 | |
| 散热增量（PUE 放大） | 上述之和 × 0.3 | |
| **单节点增量** | **约 100–150 W** | |
| **集群增量** | 1,250 × 0.125 kW ≈ **156 kW** | |
| **每夜增量电量（12h）** | 156 kW × 12 h ≈ 1,872 kWh | |
| **每夜增量电费** | 1,872 × 0.6 ≈ **1,123 元** | |

即使把窗口拉长到周末全天，全周增量电费也只有约 **5,000–8,000 元**。加上对象存储（产物/检查点，按 50 TB 估约 1 万元/月）、控制面节点（20 台 CPU 服务器，约 2.7 万元/月）、可观测性存储（约 1 万元/月），**平台侧的月度增量现金支出在 10–15 万元量级**。

**第三步：结论**

```
名义成本/月 ≈ 1,570 万元
增量成本/月 ≈ 12 万元
比值 ≈ 0.76%
```

即：**夜间闲置 CPU 的真实机会成本约为名义价值的 1%，工程上可近似为 0。** 这个结论有三个前提，必须同时成立：

1. **推理服务夜间仍在运行**（否则节点会关机，Agent 需要独自承担开机成本与冷启动）。
2. **Agent 负载不会显著延长节点的生命周期消耗**（CPU 在 60°C 与 70°C 下的寿命差异，在 5 年折旧期内可忽略；但长期满载会加速风扇/电源老化，应在运维预算中留出 3–5% 余量）。
3. **不触发额外的容量采购**（若 Agent 负载导致白天也需要更多 CPU，则增量成本应按新采购计入）。

**反例（什么时候这个论证不成立）：**

- 如果集群采用**按需开关机**策略（夜间整机下电），则 Agent 需要承担开机成本与 GPU 冷启动时间，机会成本不再为零。
- 如果 Agent 负载导致**推理 SLO 击穿**，损失的是业务收入，远高于节省的成本——这正是 watchdog 存在的理由。
- 如果 Agent 任务**大量使用 GPU**（如本地小模型、嵌入），则直接与推理争抢稀缺资源，机会成本 = 推理的边际收益。

### 6.4.3 Agent 产出价值量化

价值量化最难的不是算，而是**选对当量**。三种口径，可信度依次降低：

**口径一：人力时间当量（最易被接受）**

| 任务类型 | 单任务节省人时（估） | 依据 |
|---|---|---|
| code_dev（小功能/修 bug） | 0.5–2.0 h | 含理解需求、写码、自测；不含 review |
| code_eval（跑评测/分析失败） | 0.3–1.0 h | 主要是机械性工作 |
| review（代码审查初筛） | 0.2–0.5 h | 只算"发现问题"的时间，人工仍需终审 |
| doc（文档/纪要/翻译） | 0.5–3.0 h | 按文档长度 |
| data（清洗/标注/报表） | 0.5–4.0 h | 按数据量 |

**口径二：产出物当量（更客观）**

- 代码：**合并的 PR 数 × 平均 PR 规模（LOC）**；
- 文档：**产出页数 / 处理文档数**；
- 数据：**处理记录数 / 清洗后可用率提升**。

口径二的优势是不依赖"人时"的主观估计，可直接从 Git/文档系统拉数；劣势是"数量≠价值"（一个 10 行的关键修复 > 一个 1000 行的样板代码）。

**口径三：现金口径（最严格，通常不成立）**

只有当 Agent 产出**直接替代外包支出、或直接减少招聘计划**时，才算现金收益。多数情况下 Agent 提升的是**团队产能**（同样的人做更多事），而非减少现金支出。**在 ROI 表中必须把这两个口径分开列，否则会被财务挑战。**

### 6.4.4 ROI 测算表（可直接引用）

**假设（基准场景）：**

- 夜均提交 10,000 个任务（工作日；周末按 0.6 系数）
- 任务成功率 88%，产物合格率 82%，采纳率 60%
- 单任务平均节省 0.8 人时（加权，按 6.4.3 口径一）
- 人力全成本 150 元/人时（含社保、办公、管理分摊）
- 平台月度成本 12 万元（增量现金）+ 3 名运维/开发分摊 15 万元 = **27 万元/月**

**测算：**

| 项目 | 保守 | 基准 | 乐观 |
|---|---|---|---|
| 夜均提交任务 | 5,000 | 10,000 | 15,000 |
| 成功率 | 80% | 88% | 92% |
| 产物合格率 | 70% | 82% | 88% |
| 采纳率 | 45% | 60% | 70% |
| 有效任务/夜 | 1,260 | 4,329 | 8,501 |
| 单任务节省人时 | 0.5 | 0.8 | 1.2 |
| 人力单价（元/h） | 120 | 150 | 180 |
| **夜价值（元）** | **75,600** | **519,480** | **1,836,216** |
| 月有效夜数（含周末折算） | 26 | 26 | 26 |
| **月产能价值（万元）** | **196.6** | **1,350.6** | **4,774.2** |
| 月成本（万元） | 27 | 27 | 27 |
| **产能口径 ROI** | **7.3×** | **50.0×** | **176.8×** |
| 价值实现系数（审查/返工/协调损耗） | 0.25 | 0.35 | 0.45 |
| **调整后月价值（万元）** | **49.1** | **472.7** | **2,148.4** |
| **调整后 ROI** | **1.8×** | **17.5×** | **79.6×** |
| **现金口径 ROI**（仅计替代外包/避免招聘） | **< 0.5×** | **1.0–1.5×** | **2–3×** |

**如何读这张表：**

- **产能口径 50× 是"理论天花板"**，它假设所有节省的时间都能转化为等值产出，这在现实中不成立。
- **价值实现系数 0.35** 是对"节省的时间未必产生价值"的折扣（会议、协调、审查、返工）。这是最主观的参数，也是最应该用实测数据校准的参数——建议上线 3 个月后用"采纳率 × 返工率"反推真实系数。
- **现金口径 < 1× 是诚实的结论**：如果目标只是"省钱"，这个项目不划算；它的价值是**产能扩张**与**夜间算力变现**。立项材料若只讲省钱，会在第一次财务评审就被否。
- **保守场景 1.8×** 仍然为正，说明项目在"任务量只有预期一半、质量全面不达标"的情况下依然不亏——这是可以写进风险章节的安全边际。

**单任务经济性（更细的视角）：**

```
单任务平台成本 = 27 万元 / (4,329 × 26) ≈ 2.4 元/有效任务
单任务产出价值 = 0.8 h × 150 元 × 0.35 ≈ 42 元
价值/成本 ≈ 17.5×
```

**2.4 元/有效任务**这个数字非常有说服力——它意味着"让 Agent 试一次"的成本低于一杯咖啡，而人工做同样的事要 120 元。这个对比适合放在给业务方的材料首页。

### 6.4.5 敏感性分析

按对 ROI 的影响从大到小排序：

| 变量 | 变化 | ROI 影响 | 可控性 |
|---|---|---|---|
| 采纳率 | 60% → 40% | 17.5× → 11.7× | 中（取决于模型与提示词质量） |
| 单任务节省人时 | 0.8 → 0.4 | 17.5× → 8.8× | 低（取决于任务设计） |
| 成功率 | 88% → 70% | 17.5× → 13.9× | 高（平台可靠性） |
| 任务量 | 10,000 → 5,000 | 17.5× → 8.8× | 低（取决于推广） |
| 人力单价 | 150 → 100 | 17.5× → 11.7× | 不可控 |
| 平台成本 | 27 → 54 万元 | 17.5× → 8.8× | 高 |
| 价值实现系数 | 0.35 → 0.20 | 17.5× → 10× | 中 |

**结论：ROI 对"采纳率"和"单任务节省人时"最敏感，而这两个变量由任务设计决定，不由基础设施决定。** 这反过来说明：TidalAgent 的产品重点应该是**把任务模板设计好**（选那些 Agent 真正擅长、人工真正耗时的任务），而不是一味追求调度器性能。基础设施决定了"能不能跑"，任务设计决定了"值不值"。

### 6.4.6 对 TidalAgent 的启示

1. **用增量成本（约 12 万元/月）而非名义成本（约 1,570 万元/月）做分母**，并在文档中明确写出三个前提条件；这是项目经济性的核心论证。
2. **同时给出产能口径与现金口径**，并诚实说明现金口径通常 < 1.5×；只讲产能口径会被认为"虚"，只讲现金口径会被否。
3. **把"2.4 元/有效任务 vs 人工 120 元"作为对外沟通的主数字**，比 ROI 倍数更有说服力。
4. **ROI 表必须包含保守场景**（1.8×），证明项目在不利假设下仍不亏。
5. **上线 3 个月后用实测数据重算价值实现系数**，并据此调整任务模板策略——这是唯一能让 ROI 从"估算"变成"事实"的路径。

---

## 6.5 风险与反模式

### 6.5.1 混部干扰：四种物理资源、四类事故

混部干扰不是"变慢一点"，而是**在特定条件下突然放大**。按资源类型分类：

| 干扰源 | 机制 | 典型症状 | 是否被 cgroup 限制 |
|---|---|---|---|
| **CPU 争抢** | 超线程共享执行单元；CFS 调度延迟；runqueue 排队 | TTFT p99 从 300ms 跳到 2s；`cpu.pressure` 飙升 | 部分：cgroup 限制带宽但不保证延迟 |
| **L3 / LLC 争抢** | Agent 的大内存遍历冲刷推理的 KV cache 与权重 | 推理吞吐下降 20–40%，但 CPU 利用率看起来正常 | **否**：需 resctrl/CAT 分区 |
| **内存带宽** | Agent 的批处理/序列化打满 DDR 通道 | 推理 decode 阶段抖动，TPOT p99 恶化 | 部分：需 MBA/内存带宽控制 |
| **磁盘 IO** | Agent 写产物、读代码库、checkpoint 刷盘 | 推理模型加载变慢、日志写入阻塞 | 是：io.max 有效 |
| **网络** | Agent 拉镜像/传产物打满网卡 | 推理的 KV 传输（PD 分离场景）受阻 | 部分：需 tc/EDT |

**关键洞察：cgroup 能管住"用了多少"，管不住"抢了谁的缓存"。** L3 与内存带宽的干扰是混部中最隐蔽、最难定位的一类——CPU 利用率、内存用量、IO 都正常，但推理就是慢了。这类问题只能靠 **resctrl（Intel CAT/MBA）或 AMD 等价能力**做缓存分区，或靠"物理隔离关键推理 Pod 到专属节点"规避。

**历史事故的结构性共性（综合公开案例与工程经验）：**

1. **干扰是渐进的，告警是阈值的**：延迟从 300ms 爬到 800ms 花了 20 分钟，没有触发任何告警；等到触发时已经积压了大量请求。
2. **根因在"另一个团队"**：推理团队看到的是自己变慢，Agent 团队看到的是自己正常，两边的大盘都"绿"，只有合起来看才发现相关性。
3. **修复手段缺失**：发现干扰后，没有能力在秒级把 Agent 负载撤走——只能等窗口结束或人工逐 Pod 删除。

### 6.5.2 SLO 击穿的三种典型路径

**路径一：headroom 计算失真（最常见）**

- 用"节点已分配 request"算 headroom → 推理 Pod 的 request 远大于实际用量 → headroom 被系统性低估 → 平台**过于保守**，利用率上不去。
- 反过来，用"节点 CPU 使用率"算 headroom → 推理的 CPU 使用率低但延迟已贴线（因为瓶颈在 GPU 排队）→ headroom 被高估 → **过度准入 → SLO 击穿**。
- **正确做法**：headroom 必须同时看"推理队列深度 / TTFT 趋势"与"节点 PSI"，取最小值（与第三章结论一致）。

**路径二：滞回过慢**

- `θ_stop=0.20` 持续 2 个采样周期（60s）才暂停。若流量在 30s 内陡增（如早高峰提前、突发热点），60s 内可以准入数百个 Pod，等暂停时已经晚了。
- **缓解**：增加"快速通道"——单次采样 headroom < 0.10 时立即暂停（不等滞回），并立即触发抢占。滞回只用于"恢复"方向（防抖），不用于"保护"方向。

**路径三：抢占不生效**

- PriorityClass 抢占依赖 kube-scheduler 的 preemption，而 preemption 只驱逐**低优先级 Pod**，且需要等待 victim 真正终止（默认 30s grace period）。
- 若 Agent Pod 的 `terminationGracePeriodSeconds` 设为 300s（为了 checkpoint），则抢占实际生效需要 5 分钟——远超 SLO 容忍度。
- **缓解**：紧急抢占时由平台**主动缩短 grace period**（patch Pod 或直接 delete with grace=0），并接受"未完成 checkpoint 的任务重跑"的代价。

### 6.5.3 过度超卖：Borg 的 140% 是警示不是目标

Borg 论文提到部分 cell 把 **140% 的内存容量**分配给 best-effort 层。这个数字常被误读为"超卖到 140% 是安全的"。事实上：

- 它成立的前提是**best-effort 层可以被 OOM kill 而不影响业务**，且 Google 有极强的故障容忍文化。
- 对 TidalAgent，Agent 任务被 OOM kill 的代价是**用户任务失败 + 重跑成本 + 信任损失**，远高于 Google 内部批处理。
- **建议**：CPU 可超卖到 1.2–1.5×（CPU 是可压缩资源，争抢只导致变慢）；**内存绝不超卖超过 1.0×**（内存不可压缩，超卖直接 OOM）。这条规则应写进 Kueue 的 ClusterQueue 配置与 admission webhook。

### 6.5.4 其他反模式

| 反模式 | 症状 | 根因 | 对策 |
|---|---|---|---|
| **指标基数爆炸** | Prometheus OOM、查询超时、存储月增 10× | `task_id`/`pod_name` 进 label；动态 URL 进 label | SDK 层禁用；CI lint；recording rule 审查 |
| **日志全量采集** | Loki 写入限流、查询扫全量 | 默认采集 stdout INFO | 分层采集（6.1.4）；采样；structured metadata |
| **计费口径漂移** | 租户账单与自查不符，投诉不断 | gateway 与 Pod 侧两本账；重跑重复计费 | 单一账本（gateway）；抢占打折规则公示；月度对账 |
| **Agent 空转烧 token** | 单任务 token 消耗是 p50 的 50× | 循环调用、工具返回过长、无预算约束 | 单任务 token 预算 + 120% 中止；循环检测 |
| **checkpoint 风暴** | 抢占时对象存储 QPS 打满，所有任务 checkpoint 失败 | 集中抢占、无并发限制 | checkpoint 并发限流 + 指数退避 + 分级（小任务不 checkpoint） |
| **窗口边界惊群** | 20:00 整点瞬间 10,000 任务同时准入，apiserver 被打爆 | 无准入速率限制 | 令牌桶限速（如 500 Pod/min）+ 分批准入 |
| **告警疲劳** | 每晚数百条告警，团队关闭通知 | 窗口关闭时的队列积压被当成故障 | 抑制规则与窗口状态耦合（6.1.7） |
| **只监控 GPU 不监控 CPU** | 混部干扰无法定位 | 沿用纯推理集群的监控习惯 | 补齐 PSI、L3、内存带宽指标 |

### 6.5.5 对 TidalAgent 的启示

1. **必须监控 `cpu.pressure` / `memory.pressure`（PSI），而不只是利用率**；PSI 是混部干扰最早、最可靠的信号，且它是"延迟视角"而非"用量视角"。
2. **headroom 取"推理延迟趋势"与"节点 PSI"的最小值**，两者缺一都会导致误判；单看任何一个都会在特定场景下失效。
3. **滞回只用于恢复方向，保护方向要"立即"**；`headroom < 0.10` 单次采样即触发暂停与抢占。
4. **紧急抢占时主动缩短 grace period**，并接受部分任务重跑；不要让"优雅退出"变成"优雅地违反 SLO"。
5. **CPU 可超卖 1.2–1.5×，内存绝不超卖**；这条规则应硬编码在准入层，不留给配置。
6. **把"告警 precision"作为运维指标持续跟踪**；低于 50% 时优先修抑制规则，而不是加监控。

---

## 6.6 本章结论

把六节的结论压缩成五句话：

1. **可观测性的规模问题已经被工程解决，剩下的都是设计问题。** 4.5 M 序列、300 K samples/s 对 VictoriaMetrics/Mimir 都不构成挑战；真正的风险是标签设计错误、日志全量采集、告警不做抑制——这些是"人"的问题，不是"技术"的问题。

2. **LLMOps 的核心不是工具选型，而是账本口径。** gateway 账本、Langfuse 行为追踪、OTel 性能追踪三层并存；`billed ≠ successful`；先 showback 再 chargeback；CPU 用象征价 + 配额约束。这四条做到，成本治理就成立了 80%。

3. **混部收益的量级是确定的（10% → 40%），代价的形态也是确定的（干扰 + 复杂度 + 渐进式演进）。** 阿里用了四年，Google 用了八年（2011→2019 才把中位利用率提 20–40%）。TidalAgent 不应期待"上线即 40%"，而应设定"6 个月达到 25%、12 个月达到 35%"的渐进目标。

4. **经济性论证的关键是"增量成本"而非"名义成本"。** 12 万元/月 vs 1,570 万元/月的差别，决定了这个项目是"划算"还是"荒谬"。同时必须诚实给出产能口径与现金口径两套数字。

5. **最大的风险是"没有退出机制"，而不是"利用率不够高"。** 所有混部事故的共同结构是"干扰已发生但撤不走"。watchdog + 分级抢占 + 平台级 checkpoint 原语，是这个项目真正的保险，优先级应高于任何利用率优化。

---

## 参考 URL 列表

**可观测性**

1. Onidel, "Thanos vs VictoriaMetrics vs Grafana Mimir Performance Comparison", 2025 — https://onidel.com/blog/prometheus-storage-comparison-2025
2. Grafana Labs, "Scaling Grafana Mimir to 500 million active series" — https://grafana.com/blog/scaling-grafana-mimir-to-500-million-active-series-on-customer-infrastructure-with-grafana-enterprise-metrics/
3. Grafana Labs, "Planning Grafana Mimir capacity" — https://grafana.com/docs/mimir/latest/manage/run-production-environment/planning-capacity/
4. Grafana Community, "Thanos vs Mimir – Choosing the Right Prometheus Extension", 2025 — https://community.grafana.com/t/thanos-vs-mimir-choosing-the-right-prometheus-extension/157751
5. VictoriaMetrics, "Grafana Mimir and VictoriaMetrics: performance tests" — https://victoriametrics.com/blog/mimir-benchmark/
6. The Cloud Panda, "Grafana Mimir and VictoriaMetrics — Long-Term Storage Beyond Thanos" — https://www.thecloudpanda.com/blog/prometheus-mimir-victoriametrics/
7. CECG, "Evaluating Large Scale Solutions for Multi Tenant Metrics System" — https://www.cecg.io/blog/evaluating-large-scale-solutions-for-multi-tenant-metrics-system
8. Sanj, "Prometheus vs Mimir: Scalability & Cost Guide 2026" — https://sanj.dev/post/prometheus-scaling-thanos-mimir-victoriametrics/
9. OpenTelemetry, "Inside the LLM Call: GenAI Observability with OpenTelemetry", 2026 — https://opentelemetry.io/blog/2026/genai-observability/
10. OpenTelemetry, "Semantic conventions for generative AI inference token metrics" — https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/gen-ai-token-metrics.md
11. J. Hodge, "OpenTelemetry GenAI semantic conventions: November 2026 status" — https://john-hodge.com/blog/opentelemetry-genai-semantic-conventions/
12. Praesidia, "OpenTelemetry GenAI Semantic Conventions: What's Stable" — https://praesidia.ai/blog/opentelemetry-genai-semantic-conventions-status

**LLMOps**

13. Langfuse, "Open source LLM observability: what to look for and how to self-host it" — https://langfuse.com/resources/engineering/open-source-llm-observability
14. Langfuse GitHub — https://github.com/langfuse/langfuse
15. PostHog, "The best open source LLM observability tools, compared" — https://posthog.com/compare/best-open-source-llm-observability-tools
16. OpenObserve, "Top Open Source LLM Observability Tools in 2026" — https://openobserve.ai/blog/llm-observability-tools/
17. Morph, "LLM Observability Tools (2026): 8 Compared" — https://www.morphllm.com/llm-observability-tools
18. SWE-bench 官方榜单 — https://www.swebench.com/
19. SWE-Bench Pro 论文（2025） — https://arxiv.org/html/2509.16941v1
20. Scale Labs, "SWE-Bench Pro Leaderboard" — https://labs.scale.com/leaderboard/swe_bench_pro
21. OpenCost 官网 — https://opencost.io/
22. CAST AI, "OpenCost vs Kubecost" — https://cast.ai/blog/opencost-vs-kubecost/
23. Convox, "Kubernetes Cost Allocation: Showback & Chargeback Guide" — https://www.convox.com/blog/kubernetes-cost-allocation-showback-chargeback-guide

**混部与潮汐案例**

24. Alibaba Cloud, "Evolution of Alibaba Large-Scale Colocation Technology" — https://www.alibabacloud.com/blog/evolution-of-alibaba-large-scale-colocation-technology_594172
25. Y. Zhang et al., "Workload Consolidation in Alibaba Clusters: The Good, the Bad, and the Ugly", SoCC '22 — https://www.lingyunyang.com/assets/files/workload-consolidation-socc22.pdf
26. Katalyst, "Tidal colocation" 官方文档 — https://gokatalyst.io/docs/user-guide/tidal-colocation/
27. Katalyst 架构博客（KubeWharf） — https://kubewharf.io/blog/2023/12/06/katalyst-a-qos-based-resource-management-system-for-workload-colocation-on-kubernetes/
28. CNCF, "How Katalyst guarantees memory QoS for colocated applications", 2024 — https://www.cncf.io/blog/2024/04/25/how-katalyst-guarantees-memory-qos-for-colocated-applications/
29. Crane (gocrane) GitHub — https://github.com/gocrane/crane
30. Crane 应用资源优化模型（中文文档） — https://gocrane.io/zh-cn/docs/core-concept/resource-optimize-model/
31. M. Tirmazi et al., "Borg: the Next Generation", EuroSys '20 — https://www.cs.cmu.edu/~harchol/Papers/EuroSys20.pdf
32. K. Rzadca et al., "Autopilot: workload autoscaling at Google", EuroSys '20 — https://dl.acm.org/doi/pdf/10.1145/3342195.3387524
33. A. Verma et al., "Large-scale cluster management at Google with Borg", EuroSys '15 — https://research.google.com/pubs/archive/43438.pdf
34. A. Choudhury et al., "MAST: Global Scheduling of ML Training across Geo-Distributed Datacenters at Hyperscale", OSDI '24 — https://www.usenix.org/conference/osdi24/presentation/choudhury
35. Microsoft Research, "Singularity: Planet-Scale, Preemptive and Elastic Scheduling of AI Workloads", 2022 — https://arxiv.org/abs/2202.07848
36. Microsoft Research, "An Empirical Study on Low GPU Utilization of Deep Learning Jobs", ICSE 2024 — https://www.microsoft.com/en-us/research/wp-content/uploads/2024/01/gpu-util-icse2024.pdf
37. Karpenter, "Disruption" 官方文档 — https://karpenter.sh/docs/concepts/disruption/
38. AWS, "Using Amazon EC2 Spot Instances with Karpenter" — https://aws.amazon.com/blogs/containers/using-amazon-ec2-spot-instances-with-karpenter/
39. CAST AI, "Karpenter Spot Instances: Cut Cost Without Interruptions" — https://cast.ai/blog/karpenter-spot-instances/
40. Tinybird, "Cut AWS costs by 20% while scaling with EKS, Karpenter, and Spot", 2025 — https://www.tinybird.co/blog/how-we-cut-aws-costs-while-scaling-faster-with-eks-karpenter-and-spot-instances
41. CoreWeave, "CoreWeave Drives 20% Higher GPU Cluster Performance", 2025 — https://www.coreweave.com/blog/coreweave-leads-the-charge-in-ai-infrastructure-efficiency-with-up-to-20-higher-gpu-cluster-performance-than-alternative-solutions
42. Luminix, "Deep Dive on the Neocloud GPU Rental Industry" — https://www.useluminix.com/reports/industry-analysis/deep-dive-on-the-neocloud-gpu-rental-industry-coreweave-lambda-crusoe
43. CAST AI, "2026 State of Kubernetes Optimization Report" — https://cast.ai/reports/kubernetes-optimization-report/
44. arXiv 2410.01228, "Fine-Grained GPU Harvesting for LLM Online and Offline Co-Serving", 2025 — https://arxiv.org/html/2410.01228v2
45. USENIX ATC '25, "Torpor: GPU-Enabled Serverless Computing" — https://www.usenix.org/system/files/atc25-yu.pdf