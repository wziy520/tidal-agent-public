# 02 运行时隔离与任务执行 Spec（runner / agent-runtime）

> 版本：v1.0 ｜ 日期：2026-11-22 ｜ 状态：开发基准
> 对齐文档：`plans/specs/00-architecture-brief.md` v1.0、`plans/specs/01a-domain-contract.md` v1.0（绑定契约）
> 覆盖故事：US-008（Job 渲染下发）、US-010（抢占检查点恢复·执行侧）、US-011（Agent 运行时与 5 类处理器）、US-014（租户隔离自动化）
> 负责文件边界：`platform/services/runner/**`、`agent-runtime/**`、`platform/tests/unit/runner/**`、`platform/tests/unit/runtime/**`
> 非目标：不修改 `platform/tidal/**`（域核心）、不修改其他 services、不实现 scheduler/watchdog/mcp-gateway 内部逻辑；只通过 `01a` 定义的 Protocol 与 HTTP 契约交互。

---

## 1. 范围、职责与关键决策

### 1.1 组件职责

本 Spec 负责“任务从被准入到真正执行完”的整条执行链路：

```
tidal-scheduler ──ADMITTED──▶ tidal-runner ──Job/Pod──▶ K8s(Kueue) ──▶ agent-runtime Pod
                                   ▲                                        │
                                   │  informer 状态回写                      │ 心跳 / 产物 / 检查点
                                   │  TaskRepo / EventSink                   ▼
                                   └──────────────────────────────  S3 兼容对象存储
tidal-watchdog / 窗口引擎 ──drain──▶ tidal-runner ──SIGTERM──▶ agent-runtime（步骤边界保存）
```

- **tidal-runner**：`JobLauncher`（01a §6 Protocol）的实现者；负责租户资源声明式供给、Job/Pod manifest 渲染、下发、informer 状态回写、心跳接收、drain 下发、产物回收、重试编排。runner 不执行用户代码，不持有租户业务凭据。
- **agent-runtime**：运行在沙箱 Pod 内的统一执行器；负责读取任务规格、构造 `TaskContext`、按 `task_type` 路由 Handler、步骤级检查点、心跳、产物上传，并通过**退出码协议**把执行结果交还给 runner。
- **租户 provisioning**：runner 内的声明式模板渲染 + 幂等 apply，保证每个租户 namespace 及其配额、网络、身份对象与模板一致（US-014）。

### 1.2 关键设计决策

| 编号 | 决策 | 理由 |
|---|---|---|
| D-R01 | **manifest 渲染是纯函数**：`render_job(RenderInput) -> dict`，不 import K8s 客户端、不读时钟、不读环境变量；所有外部值由 `RenderInput` 注入 | 可 100% 单测；golden 快照稳定；避免并行开发冲突 |
| D-R02 | runner **只 watch Job，不 watch 全量 Pod**；Job 终态时按 `job-name` 定向 GET Pod 取退出码 | 调研 02 §2.5.5：全量 Pod informer 内存随集群线性增长 |
| D-R03 | **退出码是 Pod 内唯一完成语义**，Job 条件是 K8s 层事实；两者都写入状态机，不互相替代 | 01a §11 已冻结退出码约定 |
| D-R04 | **drain = 删除 Pod 并给宽限期**（K8s 向 PID1 发 SIGTERM），不是删除 Job、更不是 drain 节点；心跳响应同时携带 `drain=true` 作为冗余通道 | 调研 02 §2.4.4/§2.4.6：Agent 可牺牲，短宽限期快速 checkpoint |
| D-R05 | **exit 75 不消耗重试预算**；抢占次数单独计数并有上限，避免一次潮汐收尾吃光 3 次重试 | 调研 02 §2.4.6 `DisruptionTarget → Ignore` |
| D-R06 | 检查点写对象存储，**先写不可变 `step-N.json`，再原子覆盖 `latest.json` 指针**；恢复时校验 sha256 与 input_hash | 对象存储无 rename；指针最后写保证不会读到半成品 |
| D-R07 | **凭据不进沙箱**：Pod 只持 `audience=tidal-platform` 的投影 SA token（≤1h）；S3 读写用 runner 签发的**前缀绑定预签名 URL**（≤15min）；MCP/模型凭据由网关服务端注入 | 调研 04 §3.4；prompt injection 首要目标就是读文件/环境变量 |
| D-R08 | 沙箱选择由**模板 trust_level 决定，用户不可覆盖**；untrusted → `gvisor`，节点无 gvisor 时**准入拒绝**，绝不静默降级 runc | 调研 04 §1.9、§2.6 |
| D-R09 | Handler 参数在**提交边界（apiserver）与运行边界（runtime）双重 Pydantic 校验**；runtime 侧 `extra="forbid"` | 01a §2；外部输入永不信任 |
| D-R10 | 租户对象用 **Server-Side Apply + `field_manager=tidal-runner`** 幂等收敛，标签 `tidal.io/managed-by=tidal` 做归属与 prune | 避免 create/update 竞态；天然支持重复 reconcile |
| D-R11 | 平台状态机迁移只在 runner 的 `Reconciler` 中发生；渲染、启动、回写均为无状态函数/短事务，失败可重放 | 01a §1 非法迁移必须显式失败，不能“猜”状态 |
| D-R12 | 产物上传与检查点由 runtime 直传 S3（预签名），runner 只做**清单校验与 result_uri 归档** | 避免 runner 成为大文件代理；万级任务下 runner 只处理元数据 |

### 1.3 模块与文件布局

```
platform/services/runner/
  __init__.py
  app.py                  # FastAPI: /healthz /readyz /metrics /internal/v1/*
  config.py               # RunnerSettings (pydantic-settings, TIDAL_RUNNER_*)
  models.py               # RunMetadata / RunOutcome / HeartbeatIn/Out / PresignIn
  renders/
    __init__.py
    context.py            # RenderConfig / RenderInput / ResourceSpec (frozen)
    labels.py             # job_name / labels / annotations / queue name
    job.py                # render_job() / render_task_configmap()（纯函数）
    tenant.py             # render_tenant_bundle()（纯函数，返回对象列表）
  launcher.py             # KubernetesJobLauncher(JobLauncher)
  informer.py             # JobInformer（watch + 定向 Pod 查询 + 事件去抖）
  reconciler.py           # TaskReconciler：launch / retry / terminal / cancel
  heartbeat.py            # 心跳端点、Redis TTL、stale 检测
  drain.py                # DrainController
  artifacts.py            # ArtifactCollector（清单校验）
  retry.py                # RetryPolicy（指数退避）
  provisioner.py          # TenantProvisioner（SSA + prune + drift）
  sandbox.py              # gVisor 容量预检与降级判定
  repositories.py         # RunMetadataRepo（PG，乐观锁）
  auth.py                 # 内部 token / task token 校验

agent-runtime/
  Dockerfile
  pyproject.toml
  tidal_runtime/
    __init__.py
    main.py               # 入口、信号、路由、退出码
    config.py             # RuntimeSettings
    task.py               # TaskSpec / TaskView / load_task_spec
    context.py            # TaskContext / DrainSignal / Usage
    exit_codes.py         # 0/1/2/75/76 常量与映射
    errors.py             # FatalError / RetryableError / DrainRequested / WatchdogTimeout
    registry.py           # task_type -> Handler
    clients/
      llm.py              # OpenAI 兼容客户端 -> model-gateway
      mcp.py              # JSON-RPC 代理 -> mcp-gateway（无凭据）
      artifacts.py        # 预签名上传
      checkpoints.py      # 原子检查点
      heartbeat.py        # 30s 心跳 + drain 标志
    handlers/
      base.py             # Handler Protocol / HandlerResult / HandlerStatus
      schemas.py          # 对齐/复用的 params 模型索引
      code_dev/{params.py,handler.py}
      code_eval/{params.py,handler.py}
      review/{params.py,handler.py}
      doc/{params.py,handler.py}
      data/{params.py,handler.py}

platform/tests/unit/runner/   # 本 Spec 的 runner 单测
platform/tests/unit/runtime/  # 本 Spec 的 runtime 单测（conftest 将 agent-runtime 加入 sys.path）
```

---

## 2. tidal-runner 服务

### 2.1 JobLauncher 实现（kubernetes_asyncio）

runner 实现 01a §6 的 Protocol，不向上层暴露任何 K8s 类型：

```python
# platform/services/runner/launcher.py
from tidal.models import Task, Tenant
from tidal.ports import JobLauncher

class KubernetesJobLauncher(JobLauncher):
    def __init__(self, k8s: "K8sGateway", repo: "RunMetadataRepo",
                 render_cfg: "RenderConfig", sandbox: "SandboxPreflight") -> None: ...

    async def launch(self, task: Task, tenant: Tenant) -> str:
        """幂等：同一 task 重复调用返回同一 job_name，不重复创建。"""
        await self._sandbox.require_capacity(task.task_type, task.params)  # 无容量则抛 SandboxUnavailable
        inp = self._render_input(task, tenant)
        job_name = inp.job_name
        await self._k8s.apply(self._render.task_configmap(inp))           # SSA
        created = await self._k8s.apply(self._render.job(inp))            # SSA，suspend=true
        return created.metadata.name

    async def cancel(self, job_name: str) -> None:
        await self._k8s.delete_job(job_name, propagation="Background")

    async def signal_drain(self, job_name: str) -> None:
        await self._k8s.annotate_job(job_name, {"tidal.io/drain-requested-at": utcnow_iso()})
        for pod in await self._k8s.list_pods_by_job(job_name):
            await self._k8s.delete_pod(pod.metadata.name,
                                       grace_period_s=self._cfg.drain_grace_s)
```

`K8sGateway` 是薄适配层（`BatchV1Api`/`CoreV1Api`），统一处理：
- 客户端生命周期：一个全局 `ApiClient`（in-cluster 或 kubeconfig），api 实例按需缓存；
- 超时：读 10s / 写 15s / watch 无超时但带 `resourceVersion`；
- 错误映射：`ApiException(404)`→`NotFound`、`409`→`Conflict`、`403`→`ForbiddenError`、其余→`UpstreamError`；
- 重试：仅对 429/500/503 做 3 次指数退避（100/300/900ms），写操作使用幂等 SSA 或名字幂等，避免重复创建。

### 2.2 Manifest 渲染器（纯函数，可单测）

渲染器输入全部显式注入，输出 plain `dict`，不做任何 I/O：

```python
# platform/services/runner/renders/context.py
from dataclasses import dataclass
from datetime import datetime
from tidal.models import Task, Tenant

@dataclass(frozen=True)
class RenderConfig:
    image: str                         # 必须是 digest 固定，如 registry.internal/tidal/agent-runtime@sha256:...
    model_gateway_url: str
    mcp_gateway_url: str
    artifact_endpoint: str             # 预签名服务地址（runner 自身）
    sandbox_node_label: str = "tidal.io/sandbox"
    agent_node_label: str = "tidal.io/agent-allowed"
    runtime_class: str = "gvisor"
    priority_class: str = "tidal-agent"
    job_ttl_s: int = 3600
    drain_grace_s: int = 120
    token_audience: str = "tidal-platform"
    kueue_enabled: bool = True

@dataclass(frozen=True)
class RenderInput:
    task: Task
    tenant: Tenant
    config: RenderConfig
    job_name: str
    now: datetime
    trust_level: str                   # "untrusted" | "trusted"（由模板决定）
    checkpoint_prefix: str             # s3://tidal-artifacts/<tenant>/<task>/checkpoints/
```

**渲染函数签名（禁止副作用）**：

```python
def job_name(task: Task) -> str: ...                 # 01a §10: tidal-<task_id[:8]>
def render_task_configmap(inp: RenderInput) -> dict: ...
def render_job(inp: RenderInput) -> dict: ...
def render_pod_template(inp: RenderInput) -> dict: ...
def render_tenant_bundle(tenant: Tenant, cfg: "TenantRenderConfig") -> list[dict]: ...
```

**渲染规则（与 01a §10 逐条对应）**：

| 字段 | 规则 |
|---|---|
| 名字 | Job `tidal-<task_id[:8]>`；ConfigMap `tidal-task-<task_id[:8]>`；标签 `app=tidal-agent` |
| labels | `tidal.io/tenant`、`tidal.io/task-id`、`tidal.io/task-type`、`tidal.io/managed-by=tidal`、`tidal.io/trust=<trust>`、`kueue.x-k8s.io/queue-name=lq-<tenant>`、`koordinator.sh/qosClass=BE` |
| annotations | `tidal.io/task-key`、`tidal.io/attempt`、`tidal.io/checkpoint-prefix`、`tidal.io/image-digest` |
| suspend | `true`（Kueue 准入后置 false）；`kueue_enabled=false` 时按配置直接 `false` |
| 资源 | `requests == limits`：cpu=`est_cpu`、memory=`est_mem_gb Gi`、ephemeral-storage 由 `min(10Gi, quota)`；保证 Guaranteed QoS 便于配额核算 |
| 安全上下文 | `runAsNonRoot=true`、`runAsUser/fsGroup=10000`、`allowPrivilegeEscalation=false`、`readOnlyRootFilesystem=true`、`capabilities.drop=["ALL"]`、`seccompProfile.type=RuntimeDefault` |
| SA | `automountServiceAccountToken=false`；仅额外挂载 `audience=tidal-platform`、`expirationSeconds=3600` 的 projected token |
| volumes | `workspace` emptyDir `sizeLimit=20Gi`；`tmp` emptyDir `medium=Memory sizeLimit=1Gi`；`task-spec` ConfigMap 只读挂载 `/etc/tidal` |
| nodeSelector | `tidal.io/agent-allowed=true`；untrusted 追加 `tidal.io/sandbox=true`（与 RuntimeClass.scheduling 双保险） |
| tolerations | 容忍 GPU 节点 taint（`nvidia.com/gpu`、`tidal.io/inference-only` 等，`NoSchedule`） |
| runtimeClass | untrusted → `gvisor`；trusted 且只读 → 省略（runc + PSS restricted）；任何“会执行命令/写文件”的模板强制 gvisor |
| Job 策略 | `backoffLimit=0`、`activeDeadlineSeconds=est_duration_s*2`、`ttlSecondsAfterFinished=3600`、`restartPolicy=Never`、`terminationGracePeriodSeconds=120` |
| podFailurePolicy | `DisruptionTarget=True → Ignore`（抢占不消耗重试）；`exitCode 1 → FailJob` |
| 环境变量 | 只放非敏感指针：`TIDAL_TASK_ID`、`TIDAL_TENANT_ID`、`TIDAL_TASK_TYPE`、`TIDAL_TASK_SPEC_PATH=/etc/tidal/task.json`、`TIDAL_MODEL_GATEWAY_URL`、`TIDAL_MCP_GATEWAY_URL`、`TIDAL_ARTIFACT_ENDPOINT`、`TIDAL_CHECKPOINT_PREFIX`、`TIDAL_HEARTBEAT_INTERVAL_S=30`；**禁止任何 `*_TOKEN`/`*_SECRET`/`*_PASSWORD` 键** |

代表性命中片段（由 `render_job` 生成）：

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: tidal-7f3c9a1b
  namespace: tidal-u-10086
  labels:
    tidal.io/tenant: "10086"
    tidal.io/task-id: "7f3c9a1b..."
    tidal.io/task-type: code_dev
    tidal.io/managed-by: tidal
    tidal.io/trust: untrusted
    kueue.x-k8s.io/queue-name: lq-u-10086
  annotations:
    tidal.io/attempt: "1"
    tidal.io/checkpoint-prefix: s3://tidal-artifacts/10086/7f3c9a1b/checkpoints/
spec:
  suspend: true
  backoffLimit: 0
  activeDeadlineSeconds: 3600
  ttlSecondsAfterFinished: 3600
  template:
    metadata:
      labels:
        tidal.io/task-id: "7f3c9a1b..."
        koordinator.sh/qosClass: BE
    spec:
      priorityClassName: tidal-agent
      runtimeClassName: gvisor
      restartPolicy: Never
      terminationGracePeriodSeconds: 120
      automountServiceAccountToken: false
      nodeSelector:
        tidal.io/agent-allowed: "true"
        tidal.io/sandbox: "true"
      securityContext:
        runAsNonRoot: true
        runAsUser: 10000
        fsGroup: 10000
        seccompProfile: { type: RuntimeDefault }
      containers:
      - name: agent-runtime
        image: registry.internal/tidal/agent-runtime@sha256:...
        securityContext:
          allowPrivilegeEscalation: false
          readOnlyRootFilesystem: true
          capabilities: { drop: ["ALL"] }
        resources:
          requests: { cpu: "2", memory: 4Gi, ephemeral-storage: 10Gi }
          limits:   { cpu: "2", memory: 4Gi, ephemeral-storage: 10Gi }
        env:
        - { name: TIDAL_TASK_SPEC_PATH, value: /etc/tidal/task.json }
        - { name: TIDAL_MODEL_GATEWAY_URL, value: "http://model-gateway.tidal-system:8443" }
        - { name: TIDAL_MCP_GATEWAY_URL, value: "http://mcp-gateway.tidal-system:8443" }
        - { name: TIDAL_ARTIFACT_ENDPOINT, value: "http://tidal-runner.tidal-system:8002" }
        - { name: TIDAL_CHECKPOINT_PREFIX, value: "s3://tidal-artifacts/10086/7f3c9a1b/checkpoints/" }
        volumeMounts:
        - { name: workspace, mountPath: /workspace }
        - { name: tmp, mountPath: /tmp }
        - { name: task-spec, mountPath: /etc/tidal, readOnly: true }
        - { name: platform-token, mountPath: /var/run/secrets/tidal, readOnly: true }
      volumes:
      - name: workspace
        emptyDir: { sizeLimit: 20Gi }
      - name: tmp
        emptyDir: { medium: Memory, sizeLimit: 1Gi }
      - name: task-spec
        configMap: { name: tidal-task-7f3c9a1b }
      - name: platform-token
        projected:
          sources:
          - serviceAccountToken:
              audience: tidal-platform
              expirationSeconds: 3600
              path: token
```

`render_job` 的**纯函数验收**：相同 `RenderInput` 多次调用结果深相等；不访问网络/文件系统/环境；`now` 只影响需要的注解（例如 `tidal.io/rendered-at`，可配置关闭以保证 golden 稳定）；未知 `trust_level` 直接抛 `ValueError`。

### 2.3 Informer 状态回写与状态机迁移

```python
# platform/services/runner/informer.py
JOB_SELECTOR = "tidal.io/managed-by=tidal"

class JobInformer:
    async def run(self) -> None:
        rv = None
        while not self._stopped:
            try:
                async for event in self._watch.stream(
                        self._batch.list_job_for_all_namespaces,
                        label_selector=JOB_SELECTOR,
                        resource_version=rv,
                        timeout_seconds=300):
                    rv = event["raw_object"]["metadata"].get("resourceVersion", rv)
                    await self._reconciler.on_event(event["type"], event["object"])
            except ApiException as exc:
                self._log.warning("job_watch_reconnect", code=exc.status)
                await asyncio.sleep(self._backoff.next())
```

- 索引：`Indexer` 建 `by-task-id`（来自 `tidal.io/task-id`）与 `by-job-name`；事件去抖 250ms，同一 task 串行（`asyncio.Lock` per task）。
- `resyncPeriod=0`，依赖 watch；断连重连从最后 `resourceVersion` 续传，避免全量 LIST。
- **退出码获取**：仅在 Job 进入终态（`Complete` 或 `Failed`）时，`list_namespaced_pod(ns, label_selector=f"job-name={job_name}")`，读取 `status.containerStatuses[].state.terminated.exitCode` 与 `reason`（`OOMKilled`/`Error`/`Completed`）。正常情况下只有 1 个 Pod。
- 若 Pod 已被 GC 或 404：以 Job 条件推断（`Complete`→0；`Failed`→未知失败），并记录 `runner_exit_code_missing_total` 告警。

**事件 → TaskState 迁移表**（只允许 01a §1 的合法迁移，非法迁移抛 `InvalidTransition` 并告警，不写库）：

| K8s 观测 | runner 判定 | 迁移链 | 附加动作 |
|---|---|---|---|
| Job 存在且 Pod running | 已启动 | `ADMITTED → RUNNING` | 写 `started_at`，启动心跳 stale 计时 |
| Job Complete，exit 0 | 成功 | `RUNNING → SUCCEEDED` | 回收产物、校验 manifest、写 `result_uri` |
| Job Failed，exit 1 | 不可重试 | `RUNNING → FAILED` | 保留日志与已上传产物，写 error 摘要 |
| Job Failed，exit 2 且 attempts<max | 可重试 | `RUNNING → QUEUED`（先 `attempts += 1`） | 按退避写入 `queued_at`，删除旧 Job |
| Job Failed，exit 2 且 attempts≥max | 重试耗尽 | `RUNNING → FAILED` | `error="retry_exhausted"` |
| Job Failed，exit 75 | 已检查点抢占 | `RUNNING → CHECKPOINTED → PREEMPTED → QUEUED` | 保留 `checkpoint_uri/step`；不增加 attempts |
| Job Failed，exit 76 | 超时自杀 | `RUNNING → FAILED` | `error="runtime_timeout"`，不重试 |
| Pod 无退出码（SIGKILL 137/143）且 `DisruptionTarget=True` | 被驱逐 | 若有 checkpoint：`RUNNING→CHECKPOINTED→PREEMPTED→QUEUED`；否则 `RUNNING→FAILED`（可重试） | 不增加 attempts（有 checkpoint 时） |
| Pod exit 137 且 reason=OOMKilled | 资源不足 | `RUNNING → FAILED` | `error="oom_killed"`，建议提高 est_mem |
| Job 触发 `activeDeadlineSeconds` | 超时 | `RUNNING → FAILED` | `error="deadline_exceeded"` |
| 用户取消 | 主动终止 | `RUNNING → CANCELLED` | 删除 Job（Background），不再写其他状态 |
| 任务仍在运行但心跳 stale > 90s | 疑似失联 | 不立即迁移；标记 `runner_heartbeat_stale`，待 Job 终态处理 | 避免把慢步骤误判为失败 |

实现要点：
- 每条迁移生成 `TaskEvent`（`actor="system:runner"`），通过 `EventSink.publish` 发布；先 `TaskRepo.save` 成功再发事件，失败重试（outbox 语义由仓储层保证）。
- `TaskRepo.save` 使用 `updated_at` 乐观锁；冲突时重新 `get` 后重放判定，最多 3 次。
- `ADMITTED → QUEUED`（准入后撤回）用于沙箱无容量、Kueue 拒绝、创建 Job 失败等前置错误；不允许从 `QUEUED` 直接写 `RUNNING`。

### 2.4 心跳接收端点

```python
# platform/services/runner/models.py
class HeartbeatIn(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    task_id: str
    step: int = Field(ge=0)
    checkpoint_step: int = Field(ge=0)
    state: Literal["running", "finalizing"]
    tokens_used: int = Field(ge=0, default=0)
    cpu_seconds: float = Field(ge=0, default=0.0)
    ts: datetime

class HeartbeatOut(BaseModel):
    drain: bool
    grace_remaining_s: int
    token_budget_remaining: int | None = None
```

- 路由：`POST /internal/v1/heartbeat`，`Authorization: Bearer <task token>`；校验 claims：`sub == task_id`、`tidal:tenant == tenant_id`、`aud == tidal-platform`、未过期；失败返回 401/403，**不泄露任务是否存在**。
- 存储：Redis key `hb:<task_id>`，value 为心跳 JSON，TTL 90s（3 个周期）；同时写 `RunMetadataRepo` 的 `last_heartbeat_at/last_step/tokens_used/cpu_seconds`（低频，最多每 30s 一次，避免写放大）。
- 响应携带 `drain`：runner 的 `DrainController` 维护 `draining:<task_id>` 标志（窗口关闭、watchdog 抢占、用户取消前置阶段），运行时把该值并入 `should_drain()`。这是 SIGTERM 之外的**冗余通道**，用于 SIGTERM 尚未送达或信号被忽略时。
- 指标：`runner_heartbeat_total{result}`、`runner_heartbeat_age_seconds{task_type}`（直方图）、`runner_heartbeat_stale_total`。
- token 计量：心跳中的 `tokens_used` 只用于进度与展示；**计费以 model-gateway 的逐请求计量为准**（调研 04 §6.5）。

### 2.5 Drain 信号下发（SIGTERM + 宽限期）

触发源：潮汐窗口关闭前 `drain_lead_min=15`、watchdog 紧急抢占、用户取消前置阶段（先 drain 再取消）。

```python
class DrainController:
    async def request_drain(self, task: Task, reason: str, deadline_s: int) -> None:
        meta = await self._repo.get(task.id)
        if meta is None or meta.job_name is None:
            return
        await self._redis.setex(f"draining:{task.id}", deadline_s + 60, reason)
        await self._launcher.signal_drain(meta.job_name)          # 删 Pod，grace=120s
        await self._repo.mark_drain(task.id, reason, deadline_s)

    async def sweep(self) -> None:
        """超时未退出：记录后由 K8s SIGKILL 收尾；Job 终态时按抢占处理。"""
```

时序：`request_drain` → 给 Job 打注解（审计）→ 删除 Pod（`gracePeriodSeconds=drain_grace_s`）→ kubelet 向容器 PID1 发 SIGTERM → runtime 在**步骤边界**保存检查点并 `exit 75` → Job 终态 → informer 走 `CHECKPOINTED→PREEMPTED→QUEUED`。若未在宽限期内退出，kubelet SIGKILL，退出码缺失，按 §2.3 的“无退出码”分支处理，使用最近一次检查点。

注意：**不删除 Job 再重建来实现 drain**，否则会丢失 Pod 级终止原因；也不使用 `kubectl drain` 节点（调研 02 §2.4.1）。

### 2.6 产物回收

- runtime 直传 S3：`s3://tidal-artifacts/<tenant_id>/<task_id>/artifacts/...`，最后写 `artifacts/manifest.json`：
  ```json
  {
    "task_id": "7f3c9a1b...",
    "tenant_id": "10086",
    "handler": "code_dev",
    "files": [
      {"name": "fix.patch", "uri": "s3://.../artifacts/fix.patch", "size": 8123, "sha256": "..."},
      {"name": "coverage.json", "uri": "s3://.../artifacts/coverage.json", "size": 2331, "sha256": "..."}
    ],
    "created_at": "2026-11-22T21:03:11.482Z"
  }
  ```
- runner `ArtifactCollector` 在 Job Complete 后：
  1. 通过 S3 适配器（或预签名 GET）读取 manifest；
  2. 校验每个文件存在、size 与 sha256 匹配（可配置只校验 manifest 自身）；
  3. 生成 `result_uri = s3://.../artifacts/manifest.json`，随 `SUCCEEDED` 写回 Task；
  4. manifest 缺失/校验失败 → `FAILED`（`error="artifact_manifest_invalid"`），并保留已上传文件供人工排查。
- 日志：Pod 日志由 Loki 采集；runner 额外把最后 200 行写到 `s3://.../logs/runtime-tail.log`（仅失败时），避免大日志进 PG。
- 清理：Job TTL 3600s；对象存储按租户保留策略（L1 30 天 / L2 90 天，由数据分级决定），本 Spec 只写标签不做删除实现（归属后续计费/治理 Spec）。

### 2.7 重试编排（指数退避 ≤3）

```python
# platform/services/runner/retry.py
@dataclass(frozen=True)
class RetryPolicy:
    base_s: int = 30
    cap_s: int = 600
    max_attempts: int = 3
    jitter_ratio: float = 0.2

    def delay_for(self, next_attempt: int, rng: random.Random) -> int:
        raw = min(self.base_s * (2 ** (next_attempt - 1)), self.cap_s)
        jitter = raw * self.jitter_ratio
        return int(raw + rng.uniform(-jitter, jitter))
```

语义：
- `attempts` **只在 exit 2（可重试失败）时自增**；`attempts >= max_attempts` 后转 `FAILED`，不再退避。
- 退避序列（默认）：第 1 次失败后约 30s、第 2 次约 60s、第 3 次约 120s（含 ±20% jitter，测试注入固定 `rng`）。
- 重试前删除旧 Job（若仍在 TTL 内）并以相同 `job_name` 重建；ConfigMap 以 SSA 更新 `attempt` 注解。
- exit 75 抢占走 `PREEMPTED → QUEUED`，**不进入 RetryPolicy**；`RunMetadata.preemptions` 单独计数，默认上限 `max_preemptions=10`，超过后任务 `FAILED`（`error="preemption_budget_exhausted"`）并告警，防止反复抢占导致永不完成。
- 不可重试：exit 1、exit 76、OOMKilled、deadline、参数校验失败、检查点 input_hash 不匹配（见 §6）。
- 取消优先于重试：若在退避等待期间收到取消，直接 `QUEUED → CANCELLED`（合法迁移），不再启动。

---

## 3. 租户 provisioning（US-014）

### 3.1 渲染与收敛原则

- 输入仅 `Tenant` 与 `TenantRenderConfig`；`render_tenant_bundle` 返回**有序对象列表**（Namespace → 配额/限制 → 网络 → 身份 → 队列），纯函数、可 golden 测试。
- apply 顺序不可颠倒：Namespace 必须最先存在；ResourceQuota/LimitRange 在创建 Pod 前生效；NetworkPolicy 在首个 Pod 前生效；LocalQueue 依赖 Kueue CRD，安装缺失时降级为 warning 而非阻塞租户创建。
- 所有对象带 `tidal.io/managed-by=tidal`、`tidal.io/tenant=<id>`、`tidal.io/template-hash=<sha256(canonical)>`；`template-hash` 用于 drift 检测。
- **幂等 apply**：`Server-Side Apply`（`application/apply-patch+yaml`，`field_manager=tidal-runner`，`force=true`）；404 时 POST 创建；同一对象重复 apply 不产生变更。失败按对象粒度重试（3 次），并记录 `runner_apply_errors_total{kind}`。
- **prune**：列出 namespace 内 `tidal.io/managed-by=tidal` 的对象，删除不在期望集合中的对象（例如模板删除了某条 NetworkPolicy）；不删除用户手工创建且未打标签的对象。
- **drift reconcile**：每 15 分钟对本节点负责的租户重跑 apply；`template-hash` 不同即重新 apply，保证“有人手工改了 quota”能被拉回。

### 3.2 完整 YAML（以 `tidal-u-10086` 为例）

> 渲染器按 `Tenant.quota` 计算数值；下列为 `max_concurrent=20`、`weight=1.0` 的示例。`pods` 上限 = `max_concurrent * 2 = 40`。

```yaml
apiVersion: v1
kind: Namespace
metadata:
  name: tidal-u-10086
  labels:
    tidal.io/tenant: "10086"
    tidal.io/managed-by: tidal
    tidal.io/trust: untrusted
    pod-security.kubernetes.io/enforce: restricted
    pod-security.kubernetes.io/enforce-version: v1.34
    pod-security.kubernetes.io/audit: restricted
    pod-security.kubernetes.io/warn: restricted
---
apiVersion: v1
kind: ResourceQuota
metadata:
  name: tidal-quota
  namespace: tidal-u-10086
  labels:
    tidal.io/tenant: "10086"
    tidal.io/managed-by: tidal
spec:
  hard:
    requests.cpu: "40"
    requests.memory: 80Gi
    limits.cpu: "40"
    limits.memory: 80Gi
    pods: "40"
    count/jobs.batch: "80"
    requests.ephemeral-storage: 200Gi
    persistentvolumeclaims: "4"
---
apiVersion: v1
kind: LimitRange
metadata:
  name: tidal-defaults
  namespace: tidal-u-10086
  labels:
    tidal.io/tenant: "10086"
    tidal.io/managed-by: tidal
spec:
  limits:
  - type: Container
    default:        { cpu: "2", memory: 4Gi, ephemeral-storage: 10Gi }
    defaultRequest: { cpu: "2", memory: 4Gi, ephemeral-storage: 10Gi }
    max:            { cpu: "8", memory: 32Gi, ephemeral-storage: 20Gi }
    maxLimitRequestRatio: { cpu: "2", memory: "2" }
  - type: Pod
    max: { cpu: "16", memory: 64Gi }
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: default-deny
  namespace: tidal-u-10086
  labels:
    tidal.io/tenant: "10086"
    tidal.io/managed-by: tidal
spec:
  podSelector: {}
  policyTypes: ["Ingress", "Egress"]
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: allow-platform-egress
  namespace: tidal-u-10086
  labels:
    tidal.io/tenant: "10086"
    tidal.io/managed-by: tidal
spec:
  podSelector:
    matchLabels:
      tidal.io/managed-by: tidal
  policyTypes: ["Egress"]
  egress:
  # 1) 集群 DNS
  - to:
    - namespaceSelector:
        matchLabels: { kubernetes.io/metadata.name: kube-system }
      podSelector:
        matchLabels: { k8s-app: kube-dns }
    ports:
    - { protocol: UDP, port: 53 }
    - { protocol: TCP, port: 53 }
  # 2) 模型网关（mTLS 端口）
  - to:
    - namespaceSelector:
        matchLabels: { tidal.io/plane: control }
      podSelector:
        matchLabels: { app: model-gateway }
    ports:
    - { protocol: TCP, port: 8443 }
  # 3) MCP 网关
  - to:
    - namespaceSelector:
        matchLabels: { tidal.io/plane: control }
      podSelector:
        matchLabels: { app: mcp-gateway }
    ports:
    - { protocol: TCP, port: 8443 }
  # 4) runner 内部 API：心跳 + 预签名
  - to:
    - namespaceSelector:
        matchLabels: { tidal.io/plane: control }
      podSelector:
        matchLabels: { app: tidal-runner }
    ports:
    - { protocol: TCP, port: 8002 }
  # 5) 对象存储（按 CIDR，按实际部署替换）
  - to:
    - ipBlock:
        cidr: 10.20.30.0/24
    ports:
    - { protocol: TCP, port: 9000 }
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: tidal-agent
  namespace: tidal-u-10086
  labels:
    tidal.io/tenant: "10086"
    tidal.io/managed-by: tidal
automountServiceAccountToken: false
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: tidal-agent-noop
  namespace: tidal-u-10086
  labels:
    tidal.io/tenant: "10086"
    tidal.io/managed-by: tidal
rules: []                      # 默认零权限；Agent 不需要任何 K8s API
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: tidal-agent-noop
  namespace: tidal-u-10086
  labels:
    tidal.io/tenant: "10086"
    tidal.io/managed-by: tidal
subjects:
- kind: ServiceAccount
  name: tidal-agent
  namespace: tidal-u-10086
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: tidal-agent-noop
---
apiVersion: kueue.x-k8s.io/v1beta2
kind: LocalQueue
metadata:
  name: lq-u-10086
  namespace: tidal-u-10086
  labels:
    tidal.io/tenant: "10086"
    tidal.io/managed-by: tidal
spec:
  clusterQueue: tidal-cq
```

集群级对象（由部署 Spec 管理，本 Spec 只做预检与引用）：

```yaml
apiVersion: node.k8s.io/v1
kind: RuntimeClass
metadata:
  name: gvisor
handler: runsc
overhead:
  podFixed: { cpu: 250m, memory: 64Mi }
scheduling:
  nodeSelector:
    tidal.io/sandbox: "true"
    kubernetes.io/os: linux
---
apiVersion: scheduling.k8s.io/v1
kind: PriorityClass
metadata:
  name: tidal-agent
value: 100
globalDefault: false
preemptionPolicy: Never       # 抢占权收归平台/Kueue，避免双重抢占
description: "TidalAgent 潮汐任务，可被 Kueue/watchdog 优雅驱逐"
```

### 3.3 幂等 apply 逻辑

```python
# platform/services/runner/provisioner.py
class TenantProvisioner:
    async def ensure(self, tenant: Tenant) -> ProvisionResult:
        desired = render_tenant_bundle(tenant, self._cfg)
        applied, degraded = [], []
        for obj in desired:
            try:
                await self._k8s.server_side_apply(obj, field_manager="tidal-runner")
                applied.append(_ref(obj))
            except ApiException as exc:
                if _is_optional_crd(obj) and exc.status in (404, 422):
                    degraded.append(_ref(obj))       # 例如 Kueue 未安装
                    continue
                raise UpstreamError("tenant_apply_failed", _ref(obj))
        removed = await self._prune(tenant.namespace, keep={_ref(o) for o in desired})
        return ProvisionResult(applied=applied, degraded=degraded, pruned=removed)
```

- `server_side_apply` 统一使用 `field_manager`，绝不 `replace` 整个对象（避免抹掉其他控制器的字段）。
- 若 `Namespace` 处于 `Terminating`：返回 `Conflict`，由调用方等待并重试；不做强制删除。
- 租户删除：先 `CANCELLED` 全部任务 → 删 Job → 删 namespace（`propagation=Background`）；对象存储按保留策略另行处理。
- 可观测：`runner_tenant_apply_total{result}`、`runner_tenant_drift_total`、`runner_tenant_prune_total`。

### 3.4 gVisor RuntimeClass 降级策略（节点无 gvisor 的准入拒绝）

```python
# platform/services/runner/sandbox.py
class SandboxPreflight:
    async def require_capacity(self, task_type: TaskType, params: Mapping) -> None:
        trust = classify_trust(task_type, params)          # 模板决定，用户不可覆盖
        if trust == "trusted_readonly":
            if await self._has_node("tidal.io/agent-allowed=true"):
                return
            raise SandboxUnavailable("no_agent_capacity")
        # untrusted：必须有 gvisor RuntimeClass 且有承载节点
        if not await self._runtimeclass_exists("gvisor"):
            raise SandboxUnavailable("gvisor_runtimeclass_missing")
        nodes = await self._count_nodes("tidal.io/sandbox=true,tidal.io/agent-allowed=true")
        if nodes == 0:
            raise SandboxUnavailable("no_gvisor_capacity")
```

- 触发位置：`KubernetesJobLauncher.launch` 的第一步。抛 `SandboxUnavailable`（继承 `UpstreamError`，code=`SANDBOX_UNAVAILABLE`）后，Reconciler 执行 `ADMITTED → QUEUED`，`reason="sandbox_unavailable"`，按退避 60s 重试准入；**绝不**把任务标 `FAILED`，也绝不把 `runtimeClassName` 替换为 runc。
- 双保险：Kyverno 策略在 admission 层对 `tidal.io/trust=untrusted` 的 Pod 强制 `runtimeClassName ∈ {gvisor, kata-clh}` 且禁止 `hostPath/hostNetwork/hostPID/privileged/shareProcessNamespace`；即使 runner 有 bug 也无法创建不合规 Pod。策略拒绝事件写入审计（调研 04 §5.6）。
- 容量规划：gVisor 额外 CPU 余量按 15% 估算（调研 04 §1.9），`est_cpu` 的调度上限按 `1.15 × 申请量` 计算；`RuntimeClass.overhead` 必须写实（64Mi × 96 Pod/节点 ≈ 6Gi）。
- 兼容性矩阵：`code_dev/code_eval/data` 一律 gvisor；`review/doc` 若模板声明“只读、无命令执行”可走 runc + PSS restricted，但一旦 params 包含 `execute=true`、`snapshot_uri` 可写、或输出 patch，则强制升级为 gvisor（`classify_trust` 中实现并有单测）。

---

## 4. agent-runtime

### 4.1 镜像 Dockerfile（多阶段、非 root、只读根 fs）

```dockerfile
# syntax=docker/dockerfile:1.7
# ---- builder ----
FROM python:3.12-slim AS builder
ENV UV_LINK_MODE=copy PIP_NO_CACHE_DIR=1
WORKDIR /src
RUN pip install --no-cache-dir "uv>=0.5,<0.6"
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY tidal_runtime ./tidal_runtime
RUN uv build --wheel --out-dir /dist

# ---- runtime ----
FROM python:3.12-slim AS runtime
ARG APP_UID=10000
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates tini \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --gid "${APP_UID}" tidal \
 && useradd --uid "${APP_UID}" --gid tidal --no-create-home \
            --shell /usr/sbin/nologin tidal
COPY --from=builder /src/.venv /opt/venv
COPY --from=builder /dist/*.whl /tmp/agent_runtime.whl
RUN /opt/venv/bin/pip install --no-cache-dir --no-deps /tmp/agent_runtime.whl \
 && rm -f /tmp/agent_runtime.whl
ENV PATH="/opt/venv/bin:${PATH}" \
    HOME=/tmp \
    TMPDIR=/tmp \
    MPLCONFIGDIR=/tmp/mpl \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
USER 10000:10000
WORKDIR /workspace
ENTRYPOINT ["/usr/bin/tini", "--", "python", "-I", "-B", "-u", "-m", "tidal_runtime.main"]
```

- 只读根文件系统由 Pod `readOnlyRootFilesystem: true` 保证；运行期只写 `/workspace`（emptyDir）与 `/tmp`（memory emptyDir）。
- `tini` 作为 PID1 转发 SIGTERM；`python -I -B -u` 隔离环境、禁止写 `.pyc`、无缓冲输出。
- 镜像必须 **digest 固定 + cosign 签名**；CI 产出 SBOM，Kyverno 准入验签（P0 Audit，P1 Enforce）。

### 4.2 入口 main.py 与退出码路由

```python
# agent-runtime/tidal_runtime/exit_codes.py
EXIT_OK = 0          # 成功
EXIT_FATAL = 1       # 不可重试失败
EXIT_RETRYABLE = 2   # 可重试失败
EXIT_PREEMPTED = 75  # 已保存检查点的抢占/排水
EXIT_TIMEOUT = 76    # 超时自杀
VALID_EXIT_CODES = frozenset({0, 1, 2, 75, 76})
```

```python
# agent-runtime/tidal_runtime/main.py
async def run() -> int:
    settings = RuntimeSettings()
    drain = DrainSignal()
    _install_signal_handlers(drain)                 # SIGTERM/SIGINT -> drain.request()
    spec = load_task_spec(settings.task_spec_path)  # 读取并校验 /etc/tidal/task.json
    handler = get_handler(spec.task_type)
    try:
        params = handler.validate_params(spec.params)   # 边界校验；失败即 fatal
        async with TaskContext.open(spec, settings, drain) as ctx:
            async with HeartbeatLoop(ctx, settings) as hb:
                result = await handler.run(ctx, params)
                return STATUS_TO_EXIT[result.status]
    except DrainRequested:
        return EXIT_PREEMPTED
    except WatchdogTimeout:
        return EXIT_TIMEOUT
    except RetryableError as exc:
        log.error("retryable_failure", error=str(exc))
        return EXIT_RETRYABLE
    except FatalError as exc:
        log.error("fatal_failure", error=str(exc))
        return EXIT_FATAL
    except Exception as exc:                        # 未预期异常：保守判 fatal，保留现场
        log.exception("unhandled_exception")
        return EXIT_FATAL

def main() -> None:
    sys.exit(asyncio.run(run()))
```

退出码语义：

| 退出码 | 触发 | runner 动作 |
|---|---|---|
| 0 | Handler 返回 `SUCCEEDED` | 回收产物 → `SUCCEEDED` |
| 1 | 参数非法、不可恢复错误、未预期异常 | `FAILED`，保留日志 |
| 2 | 依赖短暂不可用、网关 5xx/超时重试耗尽、临时 IO | `QUEUED`，指数退避，≤3 |
| 75 | `should_drain()` 在步骤边界为真，已保存检查点 | `CHECKPOINTED→PREEMPTED→QUEUED`，不耗重试预算 |
| 76 | 本地看门狗发现 `activeDeadlineSeconds` 临近（提前 30s） | `FAILED`（`runtime_timeout`），不重试 |

信号与看门狗：
- `SIGTERM` → `drain.request()`；**不立刻中断**正在进行的 LLM/HTTP 调用；由 Handler 在步骤边界调用 `ctx.checkpoint_boundary(step)` 检查并抛 `DrainRequested`。
- 本地看门狗：后台任务每 5s 检查 `now > started_at + active_deadline - 30s`，置 `timeout` 标志；步骤边界抛 `WatchdogTimeout`，先尝试保存检查点再 exit 76（若保存失败仍 76）。
- 双通道 drain：`drain.requested` 为信号标志，`should_drain()` 同时检查心跳响应中的 `drain` 与可选 sentinel 文件 `/var/run/tidal/drain`（预留给未来 ConfigMap 通道）。

### 4.3 TaskContext 实现

```python
# agent-runtime/tidal_runtime/context.py
@dataclass
class TaskContext:
    task: TaskView                 # frozen 只读视图（id/tenant/type/params/checkpoint_step/deadline）
    llm: LLMClient                 # -> model-gateway，自动带 task token
    mcp: MCPClient                 # -> mcp-gateway，JSON-RPC 代理，无凭据
    artifacts: ArtifactStore       # put(name, bytes) -> uri（预签名直传）
    checkpoints: CheckpointStore   # save(step, blob) / load_latest()
    heartbeat: "HeartbeatState"
    log: "BoundLogger"
    drain: DrainSignal
    usage: Usage                   # tokens_used / cpu_seconds
    started_at: datetime

    def should_drain(self) -> bool:
        return self.drain.requested or self.heartbeat.drain_requested or self._sentinel_exists()

    def checkpoint_boundary(self, step: int) -> None:
        if self.should_drain():
            raise DrainRequested(step)
        if self.heartbeat.timed_out:
            raise WatchdogTimeout(step)

    async def checkpoint(self, step: int, blob: Mapping[str, Any]) -> str:
        return await self.checkpoints.save(step=step, blob={
            **blob,
            "handler": self.task.task_type.value,
            "handler_version": HANDLER_VERSION,
            "input_hash": self.task.input_hash,
            "usage": self.usage.as_dict(),
        })

    async def resume(self) -> "Checkpoint | None":
        return await self.checkpoints.load_latest()
```

- `LLMClient`：OpenAI 兼容 `POST /v1/chat/completions`；鉴权用投影 SA token（`audience=tidal-platform`），不携带任何模型供应商 key；设置连接/读超时（10s/300s）、单次请求重试 2 次（5xx/429），并把 `usage` 累加到 `ctx.usage`。**模型别名由任务模板给出，禁止任意 base_url**（SSRF 防护）。
- `MCPClient`：`POST /mcp/{server_name}` JSON-RPC 2.0；工具白名单来自模板（不是任务 params）；参数做 schema 校验；调用前把 `tool_uid` 哈希发给网关校验，防 rug pull。
- `ArtifactStore`：先 `POST /internal/v1/artifacts/presign` 取前缀绑定的 PUT URL，再 `httpx.put`；`key` 不允许 `..`、绝对路径、超出 `tidal-artifacts/<tenant>/<task>/` 前缀；单文件上限 200MiB，总量上限 20GiB。
- `CheckpointStore`：见 §6；`load_latest()` 校验 `sha256` 与 `input_hash`，不匹配抛 `FatalError("checkpoint_incompatible")`。
- 用法计量：`cpu_seconds` 用 `resource.getrusage(RUSAGE_SELF)` 的 utime+stime 增量；`tokens_used` 来自网关响应 `usage`。两者仅用于进度/展示，不参与计费。

### 4.4 心跳循环

```python
class HeartbeatLoop:
    async def _run(self) -> None:
        while not self._stop.is_set():
            body = HeartbeatIn(
                task_id=self.ctx.task.id, step=self.ctx.current_step,
                checkpoint_step=self.ctx.checkpoint_step, state=self.ctx.state,
                tokens_used=self.ctx.usage.tokens, cpu_seconds=self.ctx.usage.cpu_seconds,
                ts=utcnow())
            try:
                resp = await self._client.post("/internal/v1/heartbeat", json=body)
                self.ctx.heartbeat.drain_requested = resp.drain
                self.ctx.heartbeat.token_budget_remaining = resp.token_budget_remaining
                self.ctx.heartbeat.timed_out = resp.grace_remaining_s <= 0
            except (httpx.TimeoutException, httpx.TransportError):
                self.ctx.heartbeat.failures += 1     # 不致命；runner 侧 stale 检测兜底
            await asyncio.sleep(self._interval_s)
```

- 间隔 30s（可配）；心跳失败不直接终止任务，但连续 5 次失败时记录 `runtime_heartbeat_failures_total` 并在日志中升级为 error。
- 心跳响应是 drain 的第二通道：即使 SIGTERM 被阻塞，Handler 在步骤边界也会看到 `should_drain()` 为真。

---

## 5. 五类 Handler 设计

### 5.1 公共协议、注册表与结果

```python
# agent-runtime/tidal_runtime/handlers/base.py
class HandlerStatus(str, Enum):
    SUCCEEDED = "succeeded"
    FATAL = "fatal"
    RETRYABLE = "retryable"
    PREEMPTED = "preempted"
    TIMEOUT = "timeout"

class HandlerParams(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

class ArtifactRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: str
    uri: str
    size: int = Field(ge=0)
    sha256: str

class HandlerResult(BaseModel):
    model_config = ConfigDict(frozen=True)
    status: HandlerStatus
    summary: dict[str, Any] = Field(default_factory=dict)
    artifacts: tuple[ArtifactRef, ...] = ()
    tokens_used: int = 0
    cpu_seconds: float = 0.0
    error: str | None = None

class Handler(Protocol):
    task_type: TaskType
    params_model: type[HandlerParams]
    async def run(self, ctx: TaskContext, params: HandlerParams) -> HandlerResult: ...
```

```python
# agent-runtime/tidal_runtime/registry.py
HANDLERS: dict[TaskType, Handler] = {}

def register(handler: Handler) -> None:
    if handler.task_type in HANDLERS:
        raise RuntimeError(f"duplicate handler: {handler.task_type}")
    HANDLERS[handler.task_type] = handler

def get_handler(task_type: TaskType) -> Handler:
    try:
        return HANDLERS[task_type]
    except KeyError:
        raise FatalError(f"unknown_task_type:{task_type}")
```

MVP 使用显式注册（`handlers/__init__.py` 导入时注册），不引入 entry-points；插件化留到 P1。每个 Handler 内部统一分三步：`prepare`（校验/取材）→ `steps`（可检查点的业务步骤循环）→ `finalize`（汇总/产物）。**每一步开始前调用 `ctx.checkpoint_boundary(step)`**，步骤完成后立即 `ctx.checkpoint(step, ...)`。

### 5.2 code_dev

```python
# agent-runtime/tidal_runtime/handlers/code_dev/params.py
class RepoRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    url: str | None = None
    ref: str | None = None

class CodeDevParams(HandlerParams):
    mode: Literal["unit_test_backfill", "codemod", "migration"] = "unit_test_backfill"
    snapshot_uri: str | None = None          # P0：仓库快照（tar.gz）在对象存储
    repo: RepoRef | None = None              # P1：MCP Git 只读
    targets: list[str] = Field(min_length=1, max_length=500)   # 相对路径/类名
    rules: list[str] = Field(default_factory=list)             # 规则 ID 白名单
    patch_format: Literal["unified", "git"] = "unified"
    validate_command: str | None = None      # 仅允许白名单命令（compileall/tsc --noEmit）
    max_patch_bytes: int = Field(default=5_000_000, le=50_000_000)

    @model_validator(mode="after")
    def _exactly_one_source(self) -> "CodeDevParams":
        if (self.snapshot_uri is None) == (self.repo is None):
            raise ValueError("snapshot_uri 与 repo 必须二选一")
        for t in self.targets:
            if t.startswith("/") or ".." in PurePosixPath(t).parts:
                raise ValueError(f"非法目标路径: {t}")
        return self
```

**执行流程**：
1. `step 0 materialize`：校验并解压快照到 `/workspace/repo`（拒绝绝对路径、`..`、符号链接逃逸、解压后 >20GiB）；计算 `input_hash = sha256(sorted(targets)+rules+snapshot_digest)`。
2. `step 1 discover`：枚举目标文件，按 `targets` 过滤；生成计划（文件 → 规则集合）。
3. `step 2..N`：逐个目标处理——读取 → 规则化变换（codemod 用确定性 AST/正则，单元测试补全调用 `ctx.llm` 骨架）→ 语法校验（`ast.parse` / `compileall`）→ 写 patch 片段 → checkpoint（记录 `completed_ids`）。
4. `step final`：汇总 `fix.patch`；若 `validate_command` 在白名单内则执行（gVisor 内、无网络、超时 10min）；生成 `summary.md`；上传产物清单。

**MVP 确定性逻辑**：codemod 模式对 `rules` 中的正则/AST 替换完全确定；`unit_test_backfill` 在无真实 LLM 时使用 `FakeLLM`（测试）或返回“骨架测试模板”，保证可运行、可审阅。**LLM 调用骨架**：`ctx.llm.chat(messages, model=params.model_alias)`，提示词包含目标文件片段与规则，要求输出 unified diff；输出必须能被 `git apply --check` 验证，否则降级为确定性模板并标记 `llm_fallback=true`。

**检查点划分**：`0 materialize`、`1 discover`、每个 target 一个 step（`2..N+1`）、`final`。恢复时按 `completed_ids` 跳过已完成目标，patch 从检查点中的 `patch_parts` 继续拼接。

**产物**：`fix.patch`（每个目标一个 `patches/<slug>.patch` 可选）、`coverage.json`（若输入提供覆盖率基线）、`summary.md`、`manifest.json`、`validate.log`。

**故事映射**：
- US-101 批量补全单元测试（1xx）：`unit_test_backfill`，按类检查点，12 个子任务互不影响。
- US-106 批量 codemod 与类型错误修复（1xx）：`codemod`，按包分组，`validate_command="tsc --noEmit"`。
- US-245 自然语言取数与 SQL 草稿（2xx，data+code_dev）：本 Handler 只负责“生成可审阅 SQL 草案 + 只读执行骨架”，写操作交 data Handler 守卫。
- US-211 示例代码可运行性批量验证（2xx，doc+code_dev）：`migration`/`validate` 场景，逐示例执行并产出通过/失败清单。

### 5.3 code_eval

```python
class CodeEvalParams(HandlerParams):
    suite: Literal["static_gate", "model_eval", "flaky_triage", "contract_test"]
    snapshot_uri: str | None = None
    dataset_uri: str | None = None
    prompt_versions: list[str] = Field(default_factory=list, max_length=20)
    model_alias: str = "deepseek-v4.1-flash-1017"
    shard_size: int = Field(default=500, ge=1, le=5000)
    max_samples: int = Field(default=200_000, ge=1, le=1_000_000)
    endpoint_allowlist: tuple[str, ...] = ()      # 仅允许网关内别名，禁止 URL
    metrics: list[Literal["accuracy", "f1", "recall_at_k", "mrr", "p95_latency"]] = ["accuracy"]
    severity_threshold: Literal["blocker", "critical", "major", "minor"] = "major"
```

**执行流程**：
1. `step 0 prepare`：拉取快照/数据集元数据，校验大小与行数上限；展开矩阵（prompt × dataset × endpoint）；`input_hash`。
2. `step 1 plan`：为每个矩阵组切 shard（默认 500 样本/片），生成 `group_id/shard_id` 清单。
3. `step 2..N`：逐 shard——逐样本调用 `ctx.llm`（或确定性分析器：static_gate 用 `compileall`/`ruff`/依赖扫描；flaky 用重跑指纹），写 `samples.jsonl` 追加，shard 结束 checkpoint（记录 `completed_samples` 与游标）。
4. `step final`：聚合指标（均值/方差/95% CI）、生成对比表；标记未完成样本并从分母单列（US-111 验收 3）。

**MVP 确定性逻辑**：`static_gate` 完全确定性（编译/静态分析）；`model_eval` 在测试中用 `FakeLLM` 按 `(prompt_hash, sample_id)` 返回固定分数，生产走网关；`flaky_triage` 用重跑结果指纹三分类（一致通过/一致失败/不一致=fllaky）；`contract_test` 用 OpenAPI schema diff（新增可选字段=兼容，删除必填=破坏）。

**检查点**：每个 shard 一个 step；`samples.jsonl` 是追加写，恢复时按 `completed_samples` 跳过；**已完成的样本不重复调用模型、不重复计费**（US-111 验收 4）。检查点 blob 记录 `group_id`、`shard_id`、`completed_sample_ids`、`usage`。

**产物**：`metrics.json`、`report.json`、`samples.jsonl`、`comparison.md`、`experiment_card.json`（记录模型端点、prompt 哈希、数据集版本）。

**故事映射**：
- US-102 夜间全量编译与静态检查（1xx）：`static_gate`，40–90min，产物 `report.md` + `report.json`。
- US-111 夜间批量模型能力评测（1xx）：`model_eval`，矩阵 + 分片检查点。
- US-211 示例代码可运行性批量验证（2xx）：`contract_test`/执行型评测的可复用骨架。
- US-255 异常交易规则回测与线索排序（2xx）：`model_eval` 的离线回测形态（MVP 以确定性规则回测替代）。

### 5.4 review

```python
class InputRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["diff", "sast", "logs", "sql", "docs", "alert", "openapi"]
    uri: str | None = None
    mcp_tool: str | None = None            # 必须在模板 allowed_tools 内
    redact: bool = True

class ReviewParams(HandlerParams):
    target: Literal["incident", "sast", "sql", "docs", "contract", "permission"]
    inputs: list[InputRef] = Field(min_length=1, max_length=50)
    time_window: tuple[datetime, datetime] | None = None
    max_candidates: int = Field(default=10, ge=1, le=50)
    severity_rules: str = "default"
    include_evidence: bool = True
```

**执行流程**：
1. `step 0 collect`：只读获取输入（对象存储或 MCP 只读工具）；对 PII 先脱敏再进入上下文；记录来源与哈希。
2. `step 1 normalize`：解析 diff/SARIF/日志/SQL；去重；生成证据片段（每条 ≤200 字，带文件/行号/时间）。
3. `step 2..N`：分批排序候选（确定性规则 + `ctx.llm` 生成解释），每批 checkpoint（记录已处理 evidence_ids）。
4. `step final`：渲染报告；无证据的结论必须标注“无法判定”，不得编造（US-104 验收 2）。

**MVP 确定性逻辑**：SQL 审查用 `sqlglot` 规则（分区裁剪、`SELECT *`、Join 基数提示、命名规范）；SAST triage 按规则 ID 与严重级别排序；dead-link 巡检用 HTTP HEAD（仅内网白名单）；LLM 只负责润色与候选解释，缺证据时输出保守结论。

**检查点**：按 evidence 批次（默认 100 条）；恢复时不重复拉取已处理的不可变输入，只重放排序/渲染。

**产物**：`root-cause.md` / `triage.md` / `sql-review.md`、`findings.json`、`evidence.jsonl`、`manifest.json`。

**故事映射**：
- US-104 线上告警关联代码定位（1xx）：`incident`，输出候选代码位置 + 证据链。
- US-131 全仓 SAST 结果 triage（1xx）：`sast`，按严重级别与可利用性排序。
- US-209 接口变更自动同步文档草稿（2xx，doc+review）：`contract`，识别破坏性变更。
- US-234 客诉根因聚类与升级建议（2xx，data+review）：`incident` 的聚类形态。

### 5.5 doc

```python
class SourceRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: str
    uri: str
    media_type: Literal["md", "txt", "pdf", "docx", "xlsx", "json", "yaml"]
    classification: Literal["public", "internal", "confidential", "secret"] = "internal"

class DocParams(HandlerParams):
    template: Literal["prd", "api_docs", "table_docs", "runbook", "reply_draft"]
    sources: list[SourceRef] = Field(min_length=1, max_length=50)
    output_formats: list[Literal["md", "docx", "yaml"]] = ["md"]
    sections: list[str] = Field(default_factory=list, max_length=50)
    language: Literal["zh", "en"] = "zh"
    max_chars_per_section: int = Field(default=8000, ge=500, le=50_000)
    glossary_uri: str | None = None
```

**执行流程**：
1. `step 0 extract`：按 media_type 提取文本（PDF 用只读解析、xlsx 只读 sheet、docx 解析段落），拒绝可执行/宏文件；记录文件哈希与字数。
2. `step 1 outline`：确定性生成章节树（模板 + 源文档标题），冲突项单列“待确认问题”；checkpoint。
3. `step 2..N`：逐章节——检索相关源片段（关键词/向量骨架）→ `ctx.llm` 生成 → 引用校验（每个结论附来源）→ checkpoint（章节文本 + 引用）。
4. `step final`：按模板拼装、渲染 docx（python-docx）/md、生成目录与元数据（模板版本、输入哈希）。

**MVP 确定性逻辑**：无 LLM 时用“抽取式摘要”（按标题与段落打分拼接）+ 模板占位，保证产物结构完整；docx 渲染确定；引用必须来自输入，不允许模型“补事实”。**LLM 骨架**：`ctx.llm.chat` 输出严格 JSON（`{section, text, citations[]}`），Pydantic 校验，失败重试 2 次后降级抽取式。

**检查点**：按章节（或每 2–3 章合并）一个 step；长文档恢复时跳过已完成章节，已生成 token 不重复消耗。

**产物**：`output.md`、`output.docx`（可选）、`outline.json`、`citations.json`、`sources.json`、`manifest.json`。

**故事映射**：
- US-201 PRD 结构化与验收标准初稿（2xx）：`prd`，六章结构 + 待确认问题。
- US-209 接口变更文档草稿（2xx）：`api_docs`，输出 patch 建议与 changelog。
- US-122 批量表文档与血缘补全（1xx，doc）：`table_docs`，YAML + 置信度标注。
- US-233 工单批量归类与回复草稿（2xx）：`reply_draft`，引用知识库条目、PII 已脱敏。

### 5.6 data

```python
class DedupSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    exact: bool = True
    near: bool = False
    simhash_bits: int = 64
    threshold: float = Field(default=0.9, ge=0.0, le=1.0)

class DataParams(HandlerParams):
    operations: list[Literal["dedup", "pii_mask", "quality_rules", "sql_review", "aggregate"]]
    input_uri: str
    output_format: Literal["jsonl", "csv"] = "jsonl"
    shard_rows: int = Field(default=50_000, ge=1_000, le=500_000)
    row_limit: int = Field(default=5_000_000, ge=1, le=20_000_000)
    dedup: DedupSpec | None = None
    sql: str | None = None
    dataset: str | None = None
    row_limit_result: int = Field(default=10_000, ge=1, le=100_000)
```

**执行流程**：
1. `step 0 validate`：流式扫描输入元数据（行数/大小），超限拒绝；`sql` 若存在则做**只读校验**；输出 `input_hash`。
2. `step 1..N`：按行分片处理——去重（规范化 + sha256；近重复用 simhash 骨架）、PII 掩码（正则 + 可插拔规则，写前脱敏）、质量规则（非空/唯一/值域/环比）、SQL 审查（sqlglot 规则）；每片结束 checkpoint（`offset`、`rows_done`、`seen_hashes` 摘要）。
3. `step final`：合并输出、统计、生成报告；`manifest.json` 最后写。

**SQL 只读守卫（所有 data 场景强制）**：

```python
FORBIDDEN = {"INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "TRUNCATE",
             "CREATE", "GRANT", "REVOKE", "MERGE", "CALL"}

def assert_read_only(sql: str) -> None:
    import sqlglot
    from sqlglot import exp
    for stmt in sqlglot.parse(sql, read="spark"):
        if stmt is None:
            continue
        if not isinstance(stmt, (exp.Select, exp.Union, exp.With)):
            raise FatalError("read_only_violation")
        for node in stmt.walk():
            if isinstance(node, (exp.Insert, exp.Update, exp.Delete, exp.Drop,
                                 exp.Alter, exp.Create)):
                raise FatalError("read_only_violation")
```

执行阶段通过 MCP 网关的只读工具访问副本，强制 `LIMIT row_limit_result`、语句超时 60s、结果截断并提示；MVP 不直连数据库，使用表统计快照或 mock 结果。

**检查点**：按输入分片（默认 5 万行）；恢复按字节 offset + 行号跳过已处理分片；**去重集合的摘要（bloom/sha256 集合哈希）写入检查点**，避免恢复后重复计数（US-112 验收 3）。输出采用分片文件 + 最终合并，manifest 最后写，保证不出现半成品。

**产物**：`output.jsonl`/`output.csv`、`dedup-report.json`、`pii-report.json`、`quality-report.json`、`sql-review.md`、`rewrites/*.sql`（仅建议，不执行）、`manifest.json`。

**故事映射**：
- US-112 评测集清洗、去重与脱敏（1xx）：`dedup + pii_mask`，分片检查点。
- US-121 SQL 与模型审查报告（1xx）：`sql_review`，规则化审查。
- US-233 工单批量归类（2xx，data+doc）：`pii_mask + aggregate` 的批处理形态。
- US-246 周期经营报表与异常标注（2xx）：`aggregate`，确定性指标计算 + 异常阈值。

### 5.7 Handler 与业务故事总表

| Handler | US-1xx 代表 | US-2xx 代表 | 关键守卫 |
|---|---|---|---|
| code_dev | US-101、US-106 | US-245、US-211 | 路径逃逸、白名单命令、gVisor |
| code_eval | US-102、US-111 | US-211、US-255 | 样本上限、端点别名、分片幂等 |
| review | US-104、US-131 | US-209、US-234 | 只读输入、PII 脱敏、无执行 |
| doc | US-122、US-201 | US-209、US-233 | 引用可追溯、拒绝宏文件 |
| data | US-112、US-121 | US-233、US-246 | 只读 SQL、行数上限、写前脱敏 |

> 说明：一个业务故事可映射多个 Handler（例如 US-233 同时是 data 与 doc），平台按模板选择一个主 Handler，避免重复执行。

---

## 6. 检查点协议端到端时序（US-010 执行侧）

### 6.1 时序图

```mermaid
sequenceDiagram
    autonumber
    participant S as scheduler/watchdog
    participant R as tidal-runner
    participant K as kubelet/K8s
    participant A as agent-runtime
    participant O as 对象存储(S3)

    S->>R: POST /internal/v1/tasks/{id}/drain (reason, deadline)
    R->>R: 标记 draining:{id}，写 RunMetadata
    R->>R: Job 注解 drain-requested-at
    R->>K: DELETE Pod (gracePeriodSeconds=120)
    K-->>A: SIGTERM (PID1=tini→python)
    A->>A: drain.request()；心跳响应 drain=true（冗余）
    Note over A: 当前步骤继续执行，<br/>到步骤边界才停下
    A->>A: ctx.checkpoint_boundary(step) → DrainRequested
    A->>O: PUT checkpoints/step-0007.json (canonical JSON)
    O-->>A: 200 OK
    A->>O: PUT checkpoints/latest.json (指针+sha256)
    O-->>A: 200 OK
    A-->>K: exit 75
    K-->>R: Job Failed；Pod terminated.exitCode=75
    R->>R: RUNNING→CHECKPOINTED→PREEMPTED→QUEUED
    R->>R: 保留 checkpoint_uri/checkpoint_step；preemptions+=1；attempts 不变
    R->>K: 删除旧 Job（或等待 TTL）
    S->>R: 重新准入 ADMITTED
    R->>K: 重建 Job（相同 job_name，checkpoint 环境变量）
    K-->>A: 新 Pod 启动
    A->>O: GET checkpoints/latest.json
    A->>O: GET step-0007.json；校验 sha256/input_hash
    A->>A: Handler.resume() 从 step 8 继续，跳过 completed_ids
    A-->>K: 正常完成 exit 0
    K-->>R: Job Complete
    R->>O: 读取 artifacts/manifest.json 并校验
    R->>R: RUNNING→SUCCEEDED，写 result_uri
```

### 6.2 检查点格式与原子性

```json
// checkpoints/latest.json
{
  "task_id": "7f3c9a1b...",
  "step": 7,
  "uri": "s3://tidal-artifacts/10086/7f3c9a1b/checkpoints/step-0007.json",
  "sha256": "…",
  "handler": "code_dev",
  "handler_version": "1.0.0",
  "input_hash": "…",
  "created_at": "2026-11-22T21:03:11.482Z"
}
```

- **canonical JSON**：键排序、UTF-8、无浮点（数值转字符串或整数），保证 sha 可复现。
- **两步写**：先写不可变 `step-%04d.json`，成功后写 `latest.json` 指针。任何时刻崩溃，最坏情况是 `latest.json` 指向旧 step 或不存在；不会指向半截文件。
- **恢复容错**：`latest.json` 缺失 → 从 `checkpoint_step` 或列目录找最大 step；sha 不匹配 → 逐级回退（step-1、step-2，最多 3 次），仍失败则 `FatalError("checkpoint_corrupt")`。
- **兼容性**：`input_hash`（目标/规则/快照 digest）或 `handler_version` 不匹配 → `FatalError("checkpoint_incompatible")`，**不静默从头跑**（避免重复副作用与计费）；平台提供“清空检查点后重跑”的管理操作。
- **幂等**：Handler 必须以 `completed_ids`/`cursor` 过滤输入；任何带副作用的步骤（LLM 调用、MCP 写、对象上传）在重放时不得重复。检查点中的 `usage` 只作参考，计费仍以网关为准。

### 6.3 抢占与取消的边界

| 场景 | 是否保存检查点 | 退出码 | 是否耗重试 | 最终状态 |
|---|---|---|---|---|
| 窗口关闭 drain | 是（步骤边界） | 75 | 否 | 重新排队 |
| watchdog 紧急抢占 | 是（尽力） | 75 或 SIGKILL | 否（有检查点） | 重新排队 |
| 用户取消 | 否 | 143/SIGTERM | 否 | CANCELLED |
| 节点故障/OOM | 仅最近周期检查点 | 137/无 | OOM=直接 FAILED；驱逐=按抢占 | 按 §2.3 |
| 运行超时 | 尽力保存 | 76 | 否 | FAILED |

**关键不变量**：
1. `CHECKPOINTED` 只能由“存在检查点”的终态触发；没有检查点不能伪造该状态。
2. `PREEMPTED → QUEUED` 必须保留 `checkpoint_uri` 与 `checkpoint_step`，并在 `TaskEvent.reason` 中记录 `drain_reason`。
3. 抢占次数上限（默认 10）由 runner 的 `RunMetadata` 维护，不污染域模型 `attempts`。
4. 检查点与产物使用同一租户前缀；跨租户 URI 一律拒绝（前缀校验在 runner 的预签名端点与 runtime 客户端双侧执行）。

---

## 7. 失败语义与可观测性

### 7.1 失败分类

| 类别 | 例子 | 判定 | 处理 |
|---|---|---|---|
| 参数/输入 | 缺字段、路径穿越、SQL 写操作、超行数 | runtime Pydantic / 守卫 | exit 1，FAILED，不重试 |
| 依赖短暂故障 | 网关 503、S3 超时、MCP 5xx | `RetryableError` | exit 2，退避 ≤3 |
| 资源 | OOMKilled、ephemeral 超限 | Pod reason | FAILED，提示调大 est_mem/存储 |
| 平台 | 无 gvisor 容量、Kueue 拒绝、Job 创建失败 | `SandboxUnavailable`/`UpstreamError` | ADMITTED→QUEUED，60s 重试 |
| 抢占 | drain/驱逐 | exit 75/DisruptionTarget | 重新排队，不耗重试 |
| 超时 | activeDeadline / runtime watchdog | exit 76 | FAILED |
| 检查点 | 损坏、input_hash 不匹配 | 启动校验 | FAILED，保留检查点供排查 |

### 7.2 指标与日志

runner：`runner_jobs_launched_total{task_type}`、`runner_job_terminal_total{exit_code}`、`runner_retry_total`、`runner_preemption_total`、`runner_sandbox_unavailable_total`、`runner_heartbeat_age_seconds`、`runner_artifact_invalid_total`、`runner_apply_errors_total{kind}`、`runner_tenant_drift_total`。
runtime：`runtime_handler_duration_seconds{handler,status}`、`runtime_checkpoint_total{handler,outcome}`、`runtime_heartbeat_failures_total`、`runtime_drain_total{handler}`、`runtime_llm_requests_total{model,status}`。

日志（structlog，JSON）：必带 `trace_id`、`task_id`、`tenant_id`、`task_type`、`attempt`、`job_name`、`handler`、`step`；**禁止**记录任务 params 全文、凭据、PII 原文；日志脱敏规则版本写入事件。

---

## 8. 安全清单

### 8.1 不可信代码执行的沙箱边界

- [ ] untrusted Handler（code_dev/code_eval/data）一律 `runtimeClassName=gvisor`；review/doc 仅“只读无执行”可用 runc + PSS restricted。
- [ ] Pod Security：`runAsNonRoot`、`runAsUser=10000`、`allowPrivilegeEscalation=false`、`readOnlyRootFilesystem=true`、`capabilities.drop=["ALL"]`、`seccompProfile=RuntimeDefault`。
- [ ] 禁止 `hostPath`、`hostNetwork`、`hostPID`、`hostIPC`、`privileged`、`shareProcessNamespace`、`procMount=Unmasked`；Kyverno 显式拒绝（PSS 不管 `shareProcessNamespace`）。
- [ ] 禁止挂载 `docker.sock`/`containerd.sock`；禁止 Pod 内构建镜像（需要时走远程 BuildKit 独立节点池）。
- [ ] `automountServiceAccountToken=false`；只挂载 `audience=tidal-platform`、TTL≤1h 的投影 token；租户 SA 绑定零权限 Role。
- [ ] RuntimeClass `overhead` 写实（gvisor 250m/64Mi），避免节点内存超卖。
- [ ] 节点标签双保险：`tidal.io/agent-allowed=true` 且 untrusted 必须 `tidal.io/sandbox=true`；无节点时准入拒绝（§3.4）。
- [ ] 空目录限额：`workspace` 20Gi、`tmp` 1Gi（memory）；`pids.max`/`ulimit` 由节点 runtime 配置兜底。

### 8.2 凭据不进沙箱（可验证）

- [ ] 渲染出的 Pod spec 中**不存在** `*_TOKEN/*_SECRET/*_PASSWORD/*_API_KEY` 环境变量；单测对 golden 做正则断言。
- [ ] 只有投影 SA token（audience、TTL、path 固定）；token 用途仅限 runner 内部 API（心跳、预签名）；不能访问 K8s API（`automountServiceAccountToken=false` + 无 RBAC）。
- [ ] S3 访问使用 runner 签发的**前缀绑定预签名 URL**：`key` 必须以 `tidal-artifacts/<tenant>/<task>/` 开头，拒绝 `..`、绝对路径、跨租户；PUT 过期 15min，单文件 200MiB，总量 20GiB。
- [ ] 模型/MCP 凭据由 model-gateway / mcp-gateway 服务端注入；runtime 只调网关别名，不允许任意 `base_url`（SSRF）。
- [ ] 任务 params 校验拒绝 `password/token/secret/api_key/credential` 等键；凭据以 `credential_ref` 引用，由网关解析。
- [ ] 日志与产物扫描：密钥正则（AKIA、`ghp_`、`sk-`、私钥头）命中即告警；产物 manifest 记录扫描结果。
- [ ] 验证测试：提交含 `--token` 参数、含 `.env` 快照、含 `~/.aws/credentials` 的样本，断言被拒绝或脱敏，且审计有记录。

### 8.3 Egress 白名单

- [ ] 默认拒绝 Ingress + Egress；只放行 DNS、model-gateway:8443、mcp-gateway:8443、runner:8002、对象存储 CIDR:9000。
- [ ] 禁止 `169.254.0.0/16`（云元数据/链路本地）、非白名单 `10.0.0.0/8`、kubelet 10250、kube-system 其他服务；FQDN 场景用 Cilium `toFQDNs` + egress gateway 二次校验。
- [ ] review/doc 的“公网资料”必须由人工下载后上传，平台不直接访问公网（US-202 场景）。
- [ ] 挖矿信号：CPU 持续 >90% 且同期 LLM 调用为 0；封锁 3333/5555/7777/14444 端口与矿池域名（由 NetworkPolicy/egress gateway 与 watchdog 共同实现）。
- [ ] 拒绝事件（NetworkPolicy drop、Kyverno deny、配额拒绝）写入审计，不只留在控制器日志。

---

## 9. TDD 任务分解（测试先行，共 28 张任务卡）

> 执行规则：每张卡先写 RED 测试（必须失败），再写最小实现（GREEN），最后重构；单卡完成需 `pytest platform/tests/unit/{runner,runtime}` 全绿，新增代码覆盖率 ≥80%。测试不得访问真实 K8s/S3/LLM：使用 `FakeK8sGateway`、`InMemoryS3`、`FakeLLM`（按 prompt 哈希返回固定值）、`FakeClock`。

### 9.1 US-008 Job 渲染下发（11 张）

#### T08-01 渲染器骨架与 golden 快照
- 范围：`renders/context.py`、`renders/job.py`、`tests/unit/runner/test_render_job.py`
- RED：`test_render_job_matches_golden`、`test_render_is_pure_no_io`（monkeypatch 所有客户端为 raise）、`test_render_deterministic`
- 验收：给定 `RenderInput`，输出深等于 `tests/unit/runner/golden/job.yaml` 对应 dict；重复 10 次一致；`now` 固定时无时间漂移。

#### T08-02 命名、标签、注解与幂等
- RED：`test_job_name_is_tidal_prefix8`、`test_required_labels_present`、`test_annotations_carry_task_key_and_attempt`、`test_same_task_same_name`
- 验收：满足 01a §10 全部标签；`job_name == f"tidal-{task.id[:8]}"`；attempt 变化不改名、只改注解。

#### T08-03 资源与安全上下文
- RED：`test_requests_equal_limits`、`test_security_context_restricted`、`test_volumes_and_mounts`、`test_no_sensitive_env`
- 验收：Guaranteed QoS；rootfs 只读、drop ALL、非 root、seccomp；workspace/tmp/task-spec/token 四卷齐全；环境变量不含密钥模式。

#### T08-04 RuntimeClass 与信任级别
- RED：`test_untrusted_uses_gvisor`、`test_trusted_readonly_omits_runtimeclass`、`test_invalid_trust_raises`、`test_execution_forces_gvisor`
- 验收：trust 由模板决定，params 无法覆盖；`execute=true` 时即使 trusted 也强制 gvisor。

#### T08-05 Kueue 与优先级
- RED：`test_queue_label_and_suspend_true`、`test_kueue_disabled_uses_suspend_false`、`test_priority_class_name`
- 验收：`kueue.x-k8s.io/queue-name=lq-<tenant>`、`suspend=true`；`tidal-agent` PriorityClass、BE QoS 标签。

#### T08-06 Launcher 幂等与取消
- RED：`test_launch_applies_configmap_then_job`、`test_launch_twice_same_job`、`test_cancel_deletes_job`、`test_launch_sandbox_unavailable_raises`
- 验收：调用顺序正确；重复 launch 不产生第二次 create；取消使用 Background；无 gvisor 时抛 `SandboxUnavailable` 且不创建 Job。

#### T08-07 Informer 映射与退出码提取
- RED：`test_event_active_to_running`、`test_complete_exit0_to_succeeded`、`test_failed_exit1_to_failed`、`test_failed_exit2_requeues_with_backoff`、`test_exit75_chain`、`test_pod_get_only_on_terminal`、`test_invalid_transition_not_written`
- 验收：§2.3 迁移表逐行覆盖；终态才 GET Pod；非法迁移抛 `InvalidTransition` 且不落库。

#### T08-08 心跳端点
- RED：`test_heartbeat_requires_task_token`、`test_heartbeat_cross_tenant_forbidden`、`test_heartbeat_ttl_and_metadata`、`test_heartbeat_returns_drain`
- 验收：401/403 正确；Redis TTL=90s；响应 `drain` 与 `DrainController` 一致；不泄露任务存在性。

#### T08-09 Drain 下发
- RED：`test_signal_drain_annotates_and_deletes_pod_with_grace`、`test_drain_sets_redis_flag`、`test_drain_never_deletes_job_or_node`、`test_drain_timeout_path`
- 验收：`gracePeriodSeconds=120`；只删 Pod；Job 注解有审计时间；超时后 Job 终态按抢占。

#### T08-10 产物回收
- RED：`test_manifest_verified_and_result_uri_set`、`test_missing_manifest_fails`、`test_sha_mismatch_fails`、`test_manifest_not_read_on_failure`
- 验收：校验 size/sha；成功写 `result_uri`；失败保留文件并置 `artifact_manifest_invalid`。

#### T08-11 重试编排
- RED：`test_backoff_sequence_30_60_120`、`test_max_attempts_fails`、`test_preemption_not_counted_as_attempt`、`test_cancel_during_backoff_wins`、`test_retry_recreates_job`
- 验收：指数退避 + jitter（注入固定 rng）；≤3；exit75 不进重试；取消优先。

### 9.2 US-010 抢占检查点恢复（执行侧，6 张）

#### T10-01 exit75 状态链
- RED：`test_exit75_running_checkpointed_preempted_queued`、`test_exit75_preserves_checkpoint_fields`、`test_exit75_event_reason`
- 验收：三跳迁移顺序正确；`checkpoint_uri/step` 原样保留；每次迁移有 `TaskEvent`。

#### T10-02 抢占预算与重试隔离
- RED：`test_preemptions_increment_separately`、`test_attempts_unchanged_on_preemption`、`test_preemption_budget_exhausted`
- 验收：`attempts` 不变；超过 10 次抢占转 FAILED 并告警。

#### T10-03 重新排队与重建
- RED：`test_requeue_keeps_attempt_and_checkpoint`、`test_rebuild_job_same_name`、`test_rebuild_injects_checkpoint_prefix`
- 验收：QUEUED 后再 ADMITTED→RUNNING；Job 名稳定；环境变量含检查点前缀。

#### T10-04 Runtime 恢复读取
- RED：`test_load_latest_checkpoint`、`test_resume_skips_completed_ids`、`test_resume_does_not_recount_tokens`、`test_input_hash_mismatch_fatal`
- 验收：Handler 只处理未完成项；token 不重复累计；input_hash 不匹配 exit 1。

#### T10-05 检查点原子性与容错
- RED：`test_write_step_then_latest`、`test_latest_missing_falls_back_to_max_step`、`test_corrupt_sha_falls_back`、`test_corrupt_beyond_limit_fatal`
- 验收：写顺序可观测；回退最多 3 级；canonical JSON 稳定。

#### T10-06 SIGKILL/无退出码路径
- RED：`test_137_with_disruption_and_checkpoint_requeues`、`test_137_without_checkpoint_retryable`、`test_oom_killed_fails_no_retry`、`test_143_treated_as_preempt`
- 验收：按 §2.3/§6.3 精确映射；无检查点不伪造 CHECKPOINTED。

### 9.3 US-011 Agent 运行时与处理器（7 张）

#### T11-01 路由与参数校验
- RED：`test_dispatch_all_five_types`、`test_unknown_type_fatal`、`test_params_forbid_extra`、`test_invalid_params_exit1`
- 验收：5 类均可路由；未知类型 exit 1；多余字段拒绝。

#### T11-02 退出码映射
- RED：参数化 `test_status_to_exit[0/1/2/75/76]`、`test_unhandled_exception_exit1`、`test_drain_exception_exit75`、`test_timeout_exception_exit76`
- 验收：映射表与 01a §11 完全一致；未知异常保守 exit 1。

#### T11-03 TaskContext 客户端与无凭据
- RED：`test_llm_uses_gateway_alias_only`、`test_mcp_no_credentials_in_context`、`test_artifacts_presign_prefix_enforced`、`test_checkpoint_roundtrip`
- 验收：无任意 base_url；上下文中无长期密钥；跨前缀预签名被拒。

#### T11-04 心跳与 drain 边界
- RED：`test_heartbeat_every_30s`、`test_heartbeat_drain_sets_flag`、`test_sigterm_sets_drain`、`test_checkpoint_boundary_raises_on_drain`、`test_heartbeat_failure_not_fatal`
- 验收：周期正确（FakeClock）；SIGTERM 与心跳双通道；只在步骤边界抛 `DrainRequested`。

#### T11-05 code_dev 与 code_eval Handler
- RED：`test_code_dev_path_traversal_rejected`、`test_code_dev_checkpoint_per_target`、`test_code_dev_patch_valid`、`test_code_eval_shard_resume`、`test_code_eval_unknown_sample_excluded`
- 验收：路径安全；逐目标检查点；patch 可 `git apply --check`；已处理样本不重复调用。

#### T11-06 review 与 doc Handler
- RED：`test_review_readonly_no_shell`、`test_review_pii_redacted`、`test_review_inconclusive_not_fabricated`、`test_doc_section_checkpoint`、`test_doc_citations_required`、`test_doc_rejects_macro_file`
- 验收：review 无执行路径；PII 写前脱敏；无证据标注“无法判定”；doc 每节可恢复、引用齐全。

#### T11-07 data Handler 与 SQL 守卫
- RED：`test_sql_rejects_dml_ddl`、`test_sql_allows_select_with_limit`、`test_dedup_shard_resume_consistent`、`test_pii_masked_before_write`、`test_row_limit_truncates`
- 验收：写操作 exit 1；只读 SQL 通过；分片恢复结果与一次性跑一致；输出无 PII 原文；超限截断并提示。

### 9.4 US-014 租户隔离自动化（4 张）

#### T14-01 租户 bundle 渲染
- RED：`test_render_tenant_bundle_order`、`test_quota_numbers_from_tenant`、`test_pss_labels_fixed_version`、`test_template_hash_stable`
- 验收：对象顺序 Namespace→Quota/LimitRange→NetworkPolicy→SA/RBAC→LocalQueue；配额按 `max_concurrent` 计算；PSS 固定 v1.34。

#### T14-02 幂等 apply、prune 与 drift
- RED：`test_apply_uses_ssa_field_manager`、`test_apply_twice_no_change`、`test_prune_only_managed_objects`、`test_drift_reapplied_on_hash_change`、`test_kueue_missing_degrades`
- 验收：`field_manager=tidal-runner`；重复 apply 无写；不删未托管对象；Kueue CRD 缺失只 warning。

#### T14-03 NetworkPolicy 语义
- RED：`test_default_deny_both_directions`、`test_egress_only_allowlist`、`test_no_metadata_or_kubelet_route`、`test_ingress_denied`
- 验收：默认拒绝 Ingress+Egress；仅 DNS/两网关/runner/S3；不含 `169.254.0.0/16` 与 10250。

#### T14-04 gVisor 降级与准入拒绝
- RED：`test_untrusted_without_runtimeclass_rejected`、`test_untrusted_without_nodes_rejected`、`test_trusted_readonly_allowed_without_gvisor`、`test_execution_forces_gvisor`、`test_task_requeued_not_failed`
- 验收：无 gvisor/无节点 → `SandboxUnavailable` → ADMITTED→QUEUED；绝不降级 runc；trusted 只读可用 runc+restricted。

---

## 10. 验收标准与覆盖率

- 单测：`platform/tests/unit/runner` 与 `platform/tests/unit/runtime` 覆盖率 ≥80%（重点模块 `renders/`、`retry.py`、`exit_codes.py`、`context.py`、`checkpoints.py` 目标 ≥90%）。
- golden：Job、租户 bundle、5 类 Handler 的最小产物各一份快照，diff 必须人工审阅后更新。
- 端到端（fake K8s + fake S3）：提交 → 下发 → exit75 → 重新排队 → 恢复 → 成功，断言状态链与检查点复用、无重复计费。
- 安全回归：§8 清单逐项有自动化断言；至少包含“跨租户预签名拒绝”“密钥不入 Pod”“SQL 写操作拒绝”“无 gvisor 不降级”四条红线。
- 性能：渲染单次 <5ms、心跳端点 p99 <50ms（本地基准）；informer 事件处理单任务 <10ms，10k 任务的事件队列不积压。

---

## 11. 配置项与风险

### 11.1 关键配置（`RunnerSettings` / `RuntimeSettings`，环境变量 `TIDAL_RUNNER_*` / `TIDAL_RUNTIME_*`）

| 配置 | 默认 | 说明 |
|---|---|---|
| `image` | 必填 digest | agent-runtime 镜像，禁止 `:latest` |
| `namespace_prefix` | `tidal-u-` | 租户 namespace |
| `drain_grace_s` | 120 | SIGTERM 宽限 |
| `job_ttl_s` | 3600 | Job 完成后清理 |
| `retry_base_s` / `retry_cap_s` | 30 / 600 | 指数退避 |
| `max_attempts` | 3 | 与 01a 一致 |
| `max_preemptions` | 10 | 抢占预算 |
| `heartbeat_interval_s` / `heartbeat_ttl_s` | 30 / 90 | 心跳 |
| `presign_ttl_s` | 900 | 预签名有效期 |
| `artifact_max_bytes` | 200MiB | 单文件 |
| `gvisor_node_label` | `tidal.io/sandbox` | 沙箱节点 |
| `sandbox_cpu_margin` | 0.15 | gVisor 余量 |

### 11.2 风险与未决

| ID | 风险 | 缓解 |
|---|---|---|
| R-01 | 退出码在 gVisor/异常终止下缺失 | 以检查点存在性与 `DisruptionTarget` 双判；缺失走保守分支并告警 |
| R-02 | 10k namespace 的 ResourceQuota 控制器压力 | 本 Spec 支持团队级 namespace（`tidal-t-<team>`）；与调研 02 的 D-006 决策对齐后再切换粒度 |
| R-03 | 预签名 URL 泄露 | 前缀绑定、15min、单文件/总量限额、审计每次签发；P1 切换 CSI/Vault |
| R-04 | 检查点频繁写放大 | 步骤级（非样本级）+ 仅变更时写；大对象分片；监控 `runtime_checkpoint_bytes_total` |
| R-05 | Handler 的 LLM 输出不稳定导致 patch 不可用 | 输出必须通过语法/`git apply --check`；失败降级确定性模板并标记 |
| R-06 | Kueue 未安装或版本差异 | `kueue_enabled` 开关；LocalQueue apply 降级 warning；本地 compose 直接 `suspend=false` |
| Q-201 | 团队级 namespace 与员工级如何取舍 | 待 QUESTIONS D-006 定稿；渲染器已参数化 prefix |
| Q-202 | 是否允许 review/doc 在无 gvisor 节点执行 | 当前允许“只读无执行”；需安全团队确认数据分级边界 |

---

## 12. 附录：测试夹具与合约

```python
# platform/tests/unit/runner/conftest.py（示意）
@pytest.fixture
def fake_k8s() -> FakeK8sGateway: ...          # 记录 create/apply/delete/pod 查询
@pytest.fixture
def fake_s3() -> InMemoryS3: ...               # 预签名直接返回内存 key
@pytest.fixture
def task() -> Task: ...                        # frozen，params 为合法 code_dev
@pytest.fixture
def tenant() -> Tenant: ...                    # namespace=tidal-u-10086

# platform/tests/unit/runtime/conftest.py（示意）
@pytest.fixture
def fake_llm() -> FakeLLM: ...                 # 按 prompt sha256 返回固定 JSON
@pytest.fixture
def fake_clients(...) -> tuple[...]: ...       # FakeMCP / InMemoryArtifacts / InMemoryCheckpoints
@pytest.fixture
def ctx(...) -> TaskContext: ...
```

跨服务合约由 01a 冻结：runner 只实现 `JobLauncher`（`launch/cancel/signal_drain`）；runtime 只依赖 `TaskContext` 的 `llm/mcp/artifacts/checkpoint/should_drain` 与 01a §11 的退出码。任何字段扩展必须先更新 `01a` 并在 `QUESTIONS.md` 记录，禁止在本 Spec 的代码里“先加字段后补契约”。

