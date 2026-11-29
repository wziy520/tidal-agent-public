# 深度研究报告目录

**合计 100,484 汉字**（目标 4 万，实际超额保留全部深度内容）。

> **参数基准注记**：调研阶段部分章节以当时的假设（工作日 20:00 开窗、每节点 48 Pod、θ_start 0.35/θ_stop 0.20、
> `inference > training`）进行测算。现行决策以 `QUESTIONS.md` 的 Q-008/Q-012 与 D-014/D-018/D-019 为准：
> **18:00 开窗、每节点 96 Pod、θ_start 0.25/θ_stop 0.15（TP8 0.35）、training > inference > tidal-agent**；
> **MIG 已按 Q-003 确认不启用**，相关论述仅作 P2 备选研究保留。
> 章节内数字保留调研原貌，用于说明推导过程；实现与 Spec 以架构基准和域契约为准。

| 章节 | 标题 | 汉字数 |
|---|---|---|
| [00-executive-summary.md](00-executive-summary.md) | 00 执行摘要 — TidalAgent 深度研究报告 | 1,971 |
| [01-ai-vendor-agent-platforms.md](01-ai-vendor-agent-platforms.md) | 第一章 主流 AI 厂商的异步/批量 Agent 平台处理方式 | 12,024 |
| [02-k8s-gpu-scheduling.md](02-k8s-gpu-scheduling.md) | 第 2 章　K8s 万卡集群调度与潮汐混部技术 | 11,989 |
| [03-ml-platform-gpu-monitoring.md](03-ml-platform-gpu-monitoring.md) | 第三章 机器学习平台架构与万卡推理监控体系 | 10,270 |
| [04-agent-isolation-multitenancy.md](04-agent-isolation-multitenancy.md) | 第四章　Agent 任务安全隔离与大规模多租户 | 9,490 |
| [05-mcp-queueing-scheduling.md](05-mcp-queueing-scheduling.md) | 第五章 MCP 企业集成生态与 Agent 任务队列调度理论 | 14,378 |
| [06-observability-colocation-cases.md](06-observability-colocation-cases.md) | 第六章 大规模可观测性、LLMOps 成本治理与业界潮汐算力案例 | 14,106 |
| [07-market-scan.md](07-market-scan.md) | 07 市场相似工具深度扫描与能力借鉴矩阵 | 14,137 |
| [08-data-sovereignty-enterprise.md](08-data-sovereignty-enterprise.md) | 08 数据主权架构、超大型企业层级多租户与 MCP 全量集成 | 12,119 |

配套：`plans/usecases/`（276 条 user story：平台 28 + 业务 248）、`plans/specs/`（架构基准+域契约+Spec 01–11+runbook）、`plans/adr/`、`plans/QUESTIONS.md`。
