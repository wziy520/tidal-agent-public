# TidalAgent — 万卡 H800 集群潮汐智能体调度平台

利用 H800 GPU 集群夜间/周末闲置的 **CPU/内存资源**（不占 GPU 卡），为数万员工提供隔离的
Agent 任务（代码开发/评测/Review/文档/数据）批量调度执行能力，白天自动为推理业务让路。

## 交付状态（2026-11-24，迭代 9 闭合）

| 维度 | 结果 |
|---|---|
| 深度研究报告 | 9 章（00–08）**100,484 汉字**（AI 厂商/K8s 调度/ML 监控/隔离/MCP 队列/混部案例/执行摘要/市场扫描/数据主权） |
| 用例调研 | 26 角色画像、**276 条 user story**（平台 28 + 业务 248，业务 P0 71） |
| Spec Plan | 架构基准 + 域契约 + Spec 01–15（含 13/13a/13b 工作流框架、15 review workbench）+ runbook |
| 代码实现 | 域核心 + 11 服务（apiserver/scheduler/runner/watchdog/modelgateway/mcpgateway/policy/egressgateway/identity_sync/distributor/notifier）+ agent-runtime + React 控制台 + 部署物料 |
| 测试 | 平台默认全量 **3512 通过 / 0 失败**（47 环境跳过）；真实 PG/Redis 全量 **3554 通过 / 0 失败**（5 跳过）；integration 目录 **69 通过 / 0 失败**；agent-runtime **949 通过 / 0 失败**（1 跳过） |
| 150 工作流 | **生产可执行**：agent-runtime Job 内 `WorkflowRegistry` 加载 150 定义（135 故事 + 14 周期 + code-review）+ 共享步骤库 + 大型科技制造企业 领域 handler，`WorkflowEngine` 执行 DAG；沙箱镜像 `docker build` 实跑通过，构建期递归断言 **workflow definitions packaged: 150**；runner 装配 catalogue 做路由与 gVisor 信任分类 |
| API 对齐 | 前端调用后端契约 **100%**（43 端点契约快照一致，13 个缺失端点补齐，OpenAPI == MSW） |
| 控制台 | 34 文件 / **181 用例**；tsc + vite build 通过 |
| 万级压测 | 真实 **1000 Job + 600 Kueue Job**（0 丢失/0 重复）；抢占恢复 **100%**；配额/借调/抢占/HoldAndDrain 全 PASS |
| 部署校验 | deploy **235 通过 / 0 失败**（9 跳过，含 1 项 opt-in 真实镜像构建）；helm lint 0 failed、helm template **93 docs / 10 Deployment**、kustomize prod、compose config |
| 迭代 9 缺口闭合 | ①沙箱镜像 `glob→rglob` 并**实跑构建**（150 定义入镜像）；②Helm 默认启用订阅 ticker（30s，可配 0）；③14 条周期故事改为专属 DAG（data_query 取数 + 故事级产物）；④compose 单独挂载 workflows，不再遮蔽 bundle；⑤沙箱步骤/命令审计回传 runner 哈希链；⑥审批签署乐观锁 CAS + PG 行锁合并；⑦README/runbook 回写 |
| 成熟度 | 迭代 8 独立复评 **94.70 / 100**（未达 95，原因为沙箱镜像构建阻塞）；迭代 9 已闭合上述 7 项剩余缺口，**待独立复评确认**。迭代表由架构方维护，见 [MATURITY.md](plans/MATURITY.md) 与 [ADR-016](plans/adr/ADR-016-final-closure.md) |

## 文档导航（交付物在 `plans/`）

| 路径 | 内容 |
|---|---|
| `plans/research/` | 深度研究报告（[目录](plans/research/README.md)） |
| `plans/usecases/` | 角色画像 + Use Case + User Stories（[总索引](plans/usecases/INDEX.md)） |
| `plans/specs/` | [架构基准](plans/specs/00-architecture-brief.md)、[域契约](plans/specs/01a-domain-contract.md)、Spec 01–15（含[企业增强](plans/specs/10-enterprise-enhancements.md)/[自助 MCP](plans/specs/11-user-selfservice-mcp-api.md)/[工作流框架](plans/specs/13-workflow-framework.md)/[大型科技制造企业](plans/specs/13a-mfg-workflows.md)/[大型科技制造企业](plans/specs/13b-rnd-workflows.md)/[review workbench](plans/specs/15-review-workbench.md)）、[runbook](plans/specs/07-runbook.md) |
| `plans/adr/` | [ADR-001..011](plans/adr/ADR-001-011.md) + [ADR-012..015（迭代 3/4）](plans/adr/ADR-012-015-iter3-4.md) + [ADR-016（迭代 6 最终闭合）](plans/adr/ADR-016-final-closure.md) |
| `plans/QUESTIONS.md` | **决策记录 D-xxx + 待确认问题 Q-xxx + 技术债（用户交互入口）** |

## 代码结构

```
platform/          Python 控制面（uv 项目，.venv 已就绪）
  tidal/           纯域核心：models/statemachine/calendar/fairshare/headroom/ports/errors/config + adapters
  services/        apiserver(8000) scheduler(8001) runner(8002) watchdog(8003)
                   modelgateway(8004) mcpgateway(8005) policy/egressgateway/
                   identity_sync/distributor/notifier + wiring(生产装配)
  alembic/         PG 迁移（单一 head；调度策略/审批/变更集等）
  tests/           unit / integration / e2e（3512 通过，含真实 HTTP/PG/工作流生产 e2e）
agent-runtime/     Agent 执行镜像 + 150 工作流生产宿主 + 5 类 legacy 处理器
                   （workflows/{mfg,rnd} + domain_handlers + step_handlers）
console/           React18 + TS + AntD5 控制台（181 测试，build 通过）
deploy/            helm / kustomize(dev/staging/prod) / compose / grafana×3 / prometheus
scripts/           bootstrap.sh / run_dev.sh / loadgen(万级压测)
```

## 快速开始（开发态，内存模式无需外部依赖）

```bash
# 后端测试
cd platform && .venv/bin/python -m pytest tests -q

# 一键起内存栈（6 服务组装，实测任务跑通）
./scripts/run_dev.sh

# 控制台（MSW mock，无后端可全流程演示）
cd console && npm test && npm run dev

# 万级压测（fake-first）
cd platform && .venv/bin/python -m scripts.loadgen  # 详见 scripts/loadgen/README

# 完整栈（需 Docker 镜像可用）
./scripts/bootstrap.sh && docker compose -f deploy/compose/docker-compose.yml up
```

> 环境注意：uv sync 经代理损坏，依赖用 pip+阿里云镜像安装（ADR-011）；
> 运行用 `.venv/bin/python` 或 `uv run --no-sync`。真实 PG/K8s 验证须在集群执行（runbook 清单）。

## 核心机制

- **潮汐窗口**：工作日 18:00–次日 08:00 + 周末/节假日（D-014）；Kueue `HoldAndDrain` 毫秒级开关
- **SLO 门禁**：headroom = min(TTFT/TPOT/队列深度/KV缓存/CPU/PSI 裕量)，fail-closed + 滞回
- **分层公平**：租户间加权 DRF+老化，租户内 EDF；PG SKIP LOCKED 事务队列
- **强隔离**：namespace-per-employee + gVisor（不降级 runc）+ 默认拒绝网络 + 凭据不进沙箱
- **抢占恢复**：步骤级检查点 + exit75 协议，抢占不耗重试预算，恢复率 100%（压测）
- **150 工作流执行**：统一 `WorkflowEngine`（Kahn DAG/并行/步骤检查点/重试/drain/审批挂起）在沙箱 Job 内运行；
  `workflow_id` 严格路由，无匹配时保留 legacy handler；检查点 `checkpoints/workflow/` 可跨重启续跑；
  14 条周期故事各自拥有专属 DAG（死链/锚点、环比、勾稽、盘点差异等），非通用克隆
- **周期订阅自动调度**：Helm 默认启用 apiserver 进程内 ticker（`TIDAL_SUBSCRIPTION_TICK_S=30`），
  按订阅 cron/时区 CAS 领取到期行并提交工作流；可配 0 关闭改用内部 HTTP 触发
- **沙箱审计**：Job 内步骤与 `code_run` 命令（可执行文件、退出码、耗时、输出字节数）经任务令牌
  回传 runner 哈希链审计；审批签署使用乐观锁 CAS，并发审批不丢签名
- **模型接入**：OpenAI 兼容网关，`deepseek-v4.1-flash-1017` 端点配置占位（待用户提供 URL）

架构基准与开发规范：`plans/specs/00-architecture-brief.md`。
