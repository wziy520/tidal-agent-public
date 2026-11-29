# 共享工作流引擎框架（共性核心）

> 目标：大型科技制造企业 69 + 大型科技制造企业 66 = 135 个企业故事，每个 = 一个可执行 WorkflowDef（个性），
> 由**统一共享引擎**（共性）加载执行。共性共同实现一次，个性以可执行工作流定义 + 领域 handler 独立实现。
> 配套：13a-mfg-workflows.md / 13b-rnd-workflows.md（135 个 WorkflowDef + 领域 handler 清单）。

## 1. 设计原则

- **共性**（共享实现一次）：工作流生命周期、步骤执行器、检查点、重试、上下文解析、产物管理、
  分发、通知、结算、审计、共享步骤库。所有故事复用，零重复。
- **个性**（每故事独立）：WorkflowDef（params_schema + context_refs + steps DAG + distribution + clearance）
  + 领域专属 StepHandler（如 misra_check/slam_replay/patent_disclosure）。
- **可执行性**：WorkflowDef 是声明式可执行配置（YAML/JSON），引擎加载即跑；领域 handler 是插件。
  135 个故事 = 135 个可执行定义 + N 个去重领域 handler，全部可由引擎调度执行。

## 2. 域模型（tidal/workflow.py，frozen）

```python
class StepType(str, Enum):
    FETCH_CONTEXT="fetch_context"; GIT_CLONE="git_clone"; GIT_PUSH="git_push"
    MCP_CALL="mcp_call"; LLM_INFER="llm_infer"; CODE_RUN="code_run"
    DOC_TRANSFORM="doc_transform"; DATA_QUERY="data_query"; FILE_SYNC="file_sync"
    NOTIFY="notify"; APPROVAL_GATE="approval_gate"; ARTIFACT_COLLECT="artifact_collect"
    DOMAIN="domain"   # 领域专属 handler，uses 指定名称

class StepDef(BaseModel):  # frozen
    id: str; type: StepType; uses: str | None     # DOMAIN 时=handler名
    inputs: dict[str, Any]; outputs: list[str]
    retry: int = 2; checkpoint: bool = True
    depends_on: list[str] = []                     # DAG 边

class WorkflowDef(BaseModel):  # frozen
    id: str                  # US-3xx/4xx
    title: str; task_type: TaskType
    params_schema: dict[str, Any]      # JSON Schema，提交校验
    context_refs: list[ContextRef]     # MCP 连接器+资源（用户上下文）
    steps: list[StepDef]               # DAG
    distribution: list[DistributionTarget]
    notification: dict[str, Any]
    clearance: Literal["L1","L2","L3","L4"] = "L2"
    version: int = 1

class WorkflowRun(BaseModel):  # frozen，运行态
    task_id: str; workflow_id: str
    step_states: dict[str, Literal["pending","running","done","failed","skipped"]]
    current_step: str | None; checkpoint_uri: str | None
    artifacts: dict[str, str]; started_at; updated_at
```

## 3. 共享引擎（services/runner/workflow_engine.py）

```python
class StepHandler(Protocol):
    name: str
    async def execute(self, step: StepDef, ctx: WorkflowContext) -> StepResult
class WorkflowEngine:
    def __init__(self, handlers: Mapping[str, StepHandler], store: CheckpointStore): ...
    async def run(self, wf: WorkflowDef, task: Task, ctx: WorkflowContext) -> WorkflowRun
    # 拓扑排序 steps→逐步执行（depends_on 满足）→每步 checkpoint（步骤级）→
    # 失败重试≤retry→drain 信号在步骤边界保存退出75→恢复从 checkpoint 续跑→
    # 产物收集→触发 distribution（复用 distributor）→notify→审计
class WorkflowContext:  # 复用 agent-runtime TaskContext
    llm/mcp/artifacts/checkpoint/logger/should_drain + params + resolved_context
```
- **拓扑执行**：Kahn 算法排序 DAG；无依赖步骤可并行（asyncio.gather，受控并发）。
- **检查点**：每步完成写 step_states+artifacts→CheckpointStore（复用 exit75 协议）。
- **上下文解析**：FETCH_CONTEXT 步骤经 mcp-gateway 以用户令牌 JIT 获取 context_refs（凭据不进沙箱）。
- **审批门**：APPROVAL_GATE 高密级步骤挂起等待人工批准（notifier 通知审批人）。

## 4. 共享步骤库（agent-runtime/step_handlers/，共性实现一次）

| handler | 职责 | 复用 |
|---|---|---|
| fetch_context | MCP JIT 解析用户上下文 | mcp-gateway+vault |
| git_clone / git_push | 克隆/推送（JIT scoped 令牌/MR 回退） | distributor git adapter |
| mcp_call | 调用白名单 MCP 工具 | mcp-gateway |
| llm_infer | OpenAI 兼容推理（计量） | model-gateway |
| code_run | gVisor 沙箱代码执行 | runtime sandbox |
| doc_transform | 文档结构化/转换/生成 | doc handler |
| data_query | 数据平台查询（SQL 守卫） | data handler |
| file_sync | 产物→用户租户存储 | distributor |
| notify | 按 uid 通知 | notifier |
| approval_gate | 人工审批挂起 | notifier+审批 repo |
| artifact_collect | 产物收集存储 | CheckpointStore |

## 5. 领域 handler（个性，插件，去重实现）

由 13a/13b 清单去重：如 misra_check/traceability_matrix/process_doc_review/patent_disclosure/
test_report_gen/model_eval/slam_replay/badcase_cluster/firmware_ci/fpga_lint/flight_log_analysis/
optical_sim_review 等。每个实现 StepHandler 协议，注册到引擎。覆盖对应 US。

## 6. WorkflowRegistry（加载 135 定义）

- `agent-runtime/workflows/{mfg,rnd}/*.yaml`：135 个 WorkflowDef 声明式定义。
- Registry 启动加载+校验（DAG 无环/params schema/handler 存在）；按 task.params.workflow_id 或
  task_type+模板路由到 WorkflowDef；提交时 params_schema 校验。
- 控制台模板选择→workflow_id；平台 MCP/CLI 提交可指定 workflow_id。

## 7. 集成与边界

- runner：task ADMITTED→查 WorkflowDef→WorkflowEngine.run（沙箱内）；终态→distributor。
- apiserver：模板 API 暴露 WorkflowDef 目录（/api/v1/workflows）；提交校验 params_schema。
- 文件边界：引擎 tidal/workflow.py + services/runner/workflow_engine.py + agent-runtime/step_handlers/
  + agent-runtime/workflows/；领域 handler agent-runtime/domain_handlers/。
- **API 对齐**：所有新增端点遵循契约§9 信封；前端 TS 类型镜像；MSW 同步（见 api-alignment-audit）。

## 8. TDD 验收

- 引擎：DAG 拓扑/并行/检查点恢复/重试/drain/审批挂起 单测。
- 共享步骤库：每 handler 单测（fake MCP/LLM/git）。
- 135 定义：Registry 加载校验全过（无环/schema/handler 存在）；每故事至少 1 个端到端执行测试（fake）。
- 领域 handler：每个单测 + 覆盖 US 映射断言。
- 共性零重复：步骤库共享，定义仅声明 DAG。
覆盖率≥85%。
