# Spec 01 — 域核心、调度器与看门狗

> 覆盖故事：US-004、US-005、US-006、US-007、US-009、US-010（调度侧）、US-015
> 版本：v1.0 ｜ 日期：2026-11-22 ｜ 状态：待评审
> 上游依据：`00-architecture-brief.md`（架构基准）、`01a-domain-contract.md`（绑定契约）、
> `research/02`、`research/03`、`research/05`、`research/06`。

## 0. 范围、边界与契约纪律

本 Spec 负责 TidalAgent 的“时间维度大脑”：纯域核心 `platform/tidal/**`、调度服务
`platform/services/scheduler/**`、看门狗服务 `platform/services/watchdog/**`，以及三者对应的
单元测试目录 `platform/tests/unit/{domain,scheduler,watchdog}/**`。开发 Agent 只允许修改上述目录；
数据库迁移、apiserver 仓储实现、runner 的 Job 渲染与心跳属于其它 Spec，本 Spec 只定义它们必须满足的
接口与行为边界。

契约纪律是本文档的第一原则。`01a-domain-contract.md` §1–§8 列出的类名、方法名、参数顺序、
返回类型全部冻结。为了让服务层注入配置而不污染纯函数，本文档允许两类**向后兼容**的扩展：
（1）新增仅关键字可选参数，且默认值与契约语义一致；（2）新增契约未列出的类型与模块（例如
`ResourceUsage`、`WindowPhase`、`ClusterCapacitySource`），但不得改变已有字段的含义。
所有扩展必须在任务卡 C-14 的“契约签名快照测试”中显式登记，防止后续无意漂移。

核心不变量（与 research/05 §5.2.1 对齐，作为所有测试的断言基座）：

| 编号 | 不变量 | 本 Spec 的落实点 |
|---|---|---|
| I1 | 同一任务任一时刻最多一个有效租约 | `queue_entries` 的 CLAIMED 租约 + `tasks.lease_epoch` 栅栏 |
| I2 | 状态只按契约迁移表前进，恢复路径除外 | `statemachine.validate_transition` 全边测试 |
| I3 | 租户已用 + 已预留 ≤ 配额 | 准入前 `count_running` + `max_concurrent` 排除 |
| I4 | 只有 ADMITTED 的任务才创建 K8s Job | 调度器先落库 ADMITTED，事务外再 `JobLauncher.launch` |
| I5 | 事件与审计只追加 | `task_events`/`audit_log` 无 UPDATE/DELETE 权限 |
| I6 | 相同 `(tenant, idempotency_key)` 返回同一任务 | 唯一部分索引 + request_hash 比对（apiserver 落库） |

## 1. 模块分解

### 1.1 域核心 `platform/tidal/`

域核心不允许任何网络、数据库、时钟副作用；所有时间由调用方以参数注入，所有更新返回新对象。
建议文件与职责如下（每个文件控制在 200–400 行）。

| 文件 | 职责 | 关键类型/函数 |
|---|---|---|
| `__init__.py` | 导出公共符号，禁止副作用 | 仅 `__all__` |
| `errors.py` | 统一错误体系，携带 HTTP 映射 | `TidalError` 及契约全部子类 |
| `config.py` | Pydantic Settings，环境变量前缀 `TIDAL_` | `Settings`（frozen） |
| `models.py` | 全部 frozen 领域模型与纯方法 | `Task`、`Tenant`、`TenantQuota`、`QueueEntry`、`TaskEvent`、`HeadroomSnapshot`、`UsageRecord`、`AuditEntry`、`ResourceUsage` |
| `statemachine.py` | 状态枚举、迁移表、校验 | `TaskState`、`TRANSITIONS`、`TERMINAL`、`validate_transition` |
| `calendar.py` | 潮汐日历规则（跨午夜、节假日、调休） | `TidalCalendar`、`Override`、`DayKind` |
| `window.py` | 窗口相位状态机与 Kueue 期望态映射 | `WindowPhase`、`WindowDecision`、`WindowController`、`desired_cluster_queue` |
| `headroom.py` | 信号归一化、min 合成、滞回 | `normalize_margin`、`compute_headroom`、`Hysteresis` |
| `fairshare.py` | 租户间加权 DRF + 老化，租户内 EDF | `drf_allocate`、`edf_sort`、`aging_boost` |
| `queue.py` | 准入名额、回填预留时间轴、窗口适配 | `compute_admission_quota`、`AdmissionPlan`、`ReservationTimeline`、`plan_backfill` |
| `eta.py` | 排队位置到 ETA 区间（US-004） | `estimate_eta`、`ETAInterval`、`QueueSnapshot` |
| `preemption.py` | 抢占受害者选择（US-010 调度侧） | `select_preemption_victims`、`PreemptionPlan` |
| `ports.py` | 存储/运行时抽象（Protocol） | 契约全部 Protocol + `Clock`、`ClusterCapacitySource`、`GateStateStore` |

### 1.2 `models.py` 关键签名

```python
class TaskType(str, Enum):
    CODE_DEV = "code_dev"; CODE_EVAL = "code_eval"; REVIEW = "review"; DOC = "doc"; DATA = "data"

class ResourceUsage(BaseModel):
    # 契约中 usage 的“已用 cpu/mem 归一化”落地类型；扩展字段用于 DRF 增量计算与老化
    model_config = ConfigDict(frozen=True)
    cpu: float = 0.0                 # 已用 CPU 份额 0..1
    mem: float = 0.0                 # 已用内存份额 0..1
    cpu_capacity: float = 1.0        # 归一化分母（vCPU 总量）
    mem_capacity: float = 1.0        # 归一化分母（GiB 总量）
    evaluated_at: datetime | None = None  # 本次评估时刻，仅用于老化，不参与份额

class Task(BaseModel):
    model_config = ConfigDict(frozen=True)
    # 字段严格照抄契约 §2；此处省略重复字段
    def transition(self, to: TaskState, now: datetime, reason: str = "",
                   *, actor: str = "system") -> tuple["Task", "TaskEvent"]: ...
    def with_checkpoint(self, uri: str, step: int, now: datetime) -> "Task": ...
    def with_usage(self, tokens: int, cpu_seconds: float, now: datetime) -> "Task": ...
    @property
    def is_terminal(self) -> bool: ...

class QueueEntry(BaseModel):
    model_config = ConfigDict(frozen=True)
    task_id: str; tenant_id: str; priority: int
    deadline: datetime | None = None; enqueue_seq: int; queued_at: datetime
    est_cpu: float; est_mem_gb: float

class AuditEntry(BaseModel):   # 契约 ports 引用但未定义字段，本 Spec 补齐
    model_config = ConfigDict(frozen=True)
    entry_id: str; tenant_id: str | None; actor: str; action: str
    target: str; payload: dict[str, Any]; ts: datetime
    prev_hash: str; hash: str
```

`Task.transition` 的 `actor` 是仅关键字扩展参数，目的只是填充 `TaskEvent.actor`；位置参数与契约
完全一致，默认 `"system"`。其语义必须固定，否则重试与配额统计会漂移：`QUEUED→ADMITTED` 仅改状态、租约，
**不增加 attempts**；`ADMITTED→RUNNING` 视为一次真实执行开始，`attempts += 1`（由 runner 写回时触发）；
`ADMITTED→QUEUED`（准入撤回）不消耗重试次数；进入任一终态写 `finished_at`；首次 `→QUEUED` 写
`queued_at`；首次 `→RUNNING` 写 `started_at`。所有时间字段只前进不回退，`updated_at` 必须等于 `now`。

### 1.3 `statemachine.py` 关键签名

```python
class TaskState(str, Enum): ...   # 契约 §1 原样
TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {...}   # 契约 §1 原样，终态用 frozenset()
TERMINAL: frozenset[TaskState] = frozenset({SUCCEEDED, FAILED, CANCELLED, EXPIRED})

def validate_transition(current: TaskState, to: TaskState) -> None:
    """非法迁移抛 InvalidTransition（errors.py，HTTP 409），消息含 current/to。"""
```

`TRANSITIONS` 中每个枚举必须齐全；模块导入时执行一次自检（所有状态均在键中，且值 ⊆ 状态集），
避免后续新增状态忘记补边。`DRAFT` 是唯一入口态；终态除 `FAILED→QUEUED`、`EXPIRED→QUEUED`
之外没有出边。

### 1.4 `calendar.py` 关键签名（严格照抄契约 §3，附加只读辅助）

```python
class Override(str, Enum):
    AUTO = "auto"; FORCE_OPEN = "force_open"; FORCE_CLOSED = "force_closed"

class DayKind(str, Enum):
    WEEKDAY = "weekday"; WEEKEND = "weekend"; HOLIDAY = "holiday"; MAKEUP_WORKDAY = "makeup_workday"

class TidalCalendar:
    def __init__(self, tz: str, weekday_windows: list[tuple[time, time]],
                 weekend_all_day: bool, holidays: frozenset[date],
                 workday_overrides: frozenset[date], override: Override,
                 drain_lead: timedelta) -> None: ...
    def is_open(self, dt: datetime) -> bool: ...
    def next_transition(self, dt: datetime) -> datetime: ...
    def drain_start(self, dt: datetime) -> datetime | None: ...
    # 扩展只读方法（不改变契约语义）
    def day_kind(self, d: date) -> DayKind: ...
    def window_end(self, dt: datetime) -> datetime | None: ...
    def with_override(self, override: Override) -> "TidalCalendar": ...  # 返回新对象
```

`TidalCalendar` 必须自身不可变：所有输入在构造时复制为 tuple/frozenset，`with_override` 返回新实例。
`dt` 必须带时区；传入 naive datetime 抛 `ValidationError`，不在内部猜测时区。

### 1.5 `window.py`（新增模块，窗口相位）

```python
class WindowPhase(str, Enum):
    CLOSED = "closed"; OPEN = "open"; PAUSED_BY_SLO = "paused_by_slo"; DRAINING = "draining"

@dataclass(frozen=True)
class WindowDecision:
    phase: WindowPhase
    eligible: bool            # 日历/手动开关是否允许
    window_open: bool         # 供 HeadroomSnapshot 与门禁使用
    changed: bool
    reason: str
    next_transition_at: datetime | None
    drain_at: datetime | None

@dataclass(frozen=True)
class WindowState:
    phase: WindowPhase
    open: bool
    next_transition_at: datetime | None
    drain_at: datetime | None
    ts: datetime

@dataclass(frozen=True)
class ClusterQueueDesired:
    agent_nominal_cpu: int
    agent_stop_policy: Literal["None", "Hold", "HoldAndDrain"]
    inference_lending_limit: int

class WindowController:
    def __init__(self, calendar: TidalCalendar, cfg: Settings,
                 phase: WindowPhase = WindowPhase.CLOSED,
                 last_change: datetime | None = None) -> None: ...
    def evaluate(self, now: datetime, *, eligible: bool, admittable: bool,
                 running: int) -> WindowDecision: ...

def desired_cluster_queue(decision: WindowDecision, *, night_cpu: int,
                          lend_limit: int) -> ClusterQueueDesired: ...
```

`WindowController` 是域内唯一允许持有少量状态的对象，但状态只由 `evaluate` 显式推进，
且 `last_change` 由调用方注入的 `now` 更新，便于用假时钟做确定性测试。

### 1.6 `headroom.py` 关键签名

```python
def normalize_margin(value: float, redline: float,
                     direction: Literal["lower_better", "higher_better"]) -> float: ...
def compute_headroom(signals: Mapping[str, float],
                     redlines: Mapping[str, float],
                     *, directions: Mapping[str, str] | None = None) -> HeadroomSnapshot: ...

class Hysteresis:
    def __init__(self, theta_start: float = 0.25, theta_stop: float = 0.15,
                 stop_streak: int = 2, start_streak: int = 3) -> None: ...
    def update(self, headroom: float, window_open: bool) -> bool: ...   # 返回 admittable
    def force_pause(self, reason: str) -> None: ...   # 紧急红线绕过 dwell；扩展方法
    @property
    def state(self) -> str: ...   # "closed" | "admittable" | "paused"
```

`normalize_margin` 统一钳制到 `[0,1]`：`lower_better` 用 `clamp01(1 - value/redline)`；
`higher_better` 用 `clamp01(value/redline)`，此处 `redline` 表示“健康目标值”而非红线，
含义必须在配置注释与测试中写死。若 `redline <= 0`，一律返回 0（失明/配置错误均按最保守处理），
绝不抛出除零异常让整轮调度崩溃。`compute_headroom` 的 `headroom = min(margins.values())`，
空信号集视为失明，返回 `headroom=0.0`；`admittable=False`、`window_open=False`、`pool_thresholds`
由门禁层通过 `model_copy(update=...)` 补齐，避免纯函数依赖全局配置。

### 1.7 `fairshare.py` 与 `queue.py` 关键签名

```python
def edf_sort(entries: list[QueueEntry]) -> list[QueueEntry]: ...
def aging_boost(entry: QueueEntry, now: datetime, *, t_ref_s: float = 3600.0) -> float: ...
def drf_allocate(candidates: Mapping[str, list[QueueEntry]],
                 usage: Mapping[str, ResourceUsage],
                 weights: Mapping[str, float],
                 capacity_slots: int,
                 *, alpha: float = 0.2, t_ref_s: float = 3600.0) -> list[str]: ...

@dataclass(frozen=True)
class AdmissionPlan:
    capacity_slots: int; target_concurrency: int; gap: int
    batch_size: int; ramp_factor: float; reason: str

def compute_admission_quota(headroom: float, *, node_count: int, running: int,
                            admitted_not_started: int, now: datetime,
                            window_opened_at: datetime | None,
                            density_cap_per_node: int, ref_cpu_per_agent: float,
                            agent_cpu_budget: float, beta: float = 0.5,
                            batch_max: int = 500, ramp_up_s: int = 600) -> AdmissionPlan: ...
```

`drf_allocate`、`aging_boost` 的新增参数全部为仅关键字可选参数，位置参数与契约完全一致。

### 1.8 `eta.py` 与 `preemption.py`

```python
@dataclass(frozen=True)
class ETAInterval:
    p50: datetime | None; p90: datetime | None
    confidence: Literal["high", "medium", "low", "unknown"]; basis: str

def estimate_eta(position: int, *, capacity_slots: int, mean_service_s: float,
                 now: datetime, window_end: datetime | None,
                 drain_lead: timedelta,
                 next_window_start: datetime | None = None) -> ETAInterval: ...

@dataclass(frozen=True)
class PreemptionPlan:
    task_ids: tuple[str, ...]; reason: str; freed_slots: float; capped: bool

def select_preemption_victims(tasks: Sequence[Task], *, need_slots: float,
                              now: datetime, min_runtime_s: int = 300,
                              max_batch: int = 100, emergency: bool = False,
                              exclude: frozenset[str] = frozenset()) -> PreemptionPlan: ...
```

### 1.9 `ports.py`

契约 §6 的全部 Protocol 原样保留（方法签名不得改动）。新增：

```python
class Clock(Protocol):
    def now(self) -> datetime: ...            # UTC aware

@dataclass(frozen=True)
class CapacitySnapshot:
    node_count: int
    allocatable_cpu: float
    allocatable_mem_gb: float
    agent_cpu_budget: float
    tp8_node_count: int = 0
    source: str = "kubernetes"          # "config_fallback" 时 readyz 标记 degraded

class ClusterCapacitySource(Protocol):
    async def snapshot(self) -> CapacitySnapshot: ...   # node_count / allocatable / free / tp8 节点数

class GateStateStore(Protocol):
    async def read(self) -> HeadroomSnapshot | None: ...
    async def write(self, snapshot: HeadroomSnapshot, phase: WindowPhase) -> None: ...
    async def read_window_state(self) -> "WindowState | None": ...  # scheduler 发布，watchdog 读取
```

仓储的 PG 实现位于 `platform/services/scheduler/adapters/pg.py`（本 Spec 负责）：它实现
`TaskRepo`、`QueueRepo`、`TenantRepo`、`EventSink` 的调度侧子集；apiserver 的只读/提交侧实现由
Spec 01b 负责，两边必须复用 `services/scheduler/sql.py` 中的 SQL 常量，避免语句漂移。

### 1.10 服务文件清单

| 目录 | 文件 | 职责 |
|---|---|---|
| scheduler | `main.py` | 启动、信号处理、依赖装配、健康服务 |
| scheduler | `app.py` | `/healthz` `/readyz` `/metrics` |
| scheduler | `leader.py` | Redis 领导者选举与栅栏令牌 |
| scheduler | `loop.py` | 5s 主循环编排，阶段隔离与漂移补偿 |
| scheduler | `window_state.py` | 日历热加载、相位推进、状态发布 |
| scheduler | `admission.py` | 调用域函数生成准入计划 |
| scheduler | `dispatch.py` | DRF 选任务、CAS 迁移、调用 JobLauncher |
| scheduler | `preemption.py` | 受害者下发 drain、超时补偿、重排 |
| scheduler | `kueue.py` | ClusterQueue 期望态与幂等 patch |
| scheduler | `events.py` | 消费 runner/watchdog 事件（Redis Stream） |
| scheduler | `adapters/pg.py` | 仓储 PG 实现（含 SKIP LOCKED） |
| scheduler | `adapters/redis.py` | 领导者、门禁缓存、事件流、CQ 锁 |
| scheduler | `sql.py` | 全部 SQL 常量与参数绑定说明 |
| scheduler | `metrics.py` | 指标定义与注册 |
| watchdog | `main.py` / `app.py` | 启动、健康、指标 |
| watchdog | `prometheus.py` | Prometheus HTTP 客户端与新鲜度判定 |
| watchdog | `signals.py` | PromQL、信号归约、redline/direction 注册表 |
| watchdog | `metrics_source.py` | `MetricsSource` 的 Prometheus 实现 |
| watchdog | `gate.py` | headroom 合成、滞回、门禁快照发布 |
| watchdog | `emergency.py` | 红线检测与紧急抢占事件 |
| watchdog | `publish.py` | Redis Stream + PG `gate_state` 双写 |
| watchdog | `metrics.py` | 看门狗指标 |

### 1.11 服务关键签名

```python
# scheduler/loop.py
class SchedulerLoop:
    def __init__(self, settings, calendar_reloader, repos, launcher, kueue,
                 gate_store, capacity, leader, clock, metrics) -> None: ...
    async def run_once(self, now: datetime) -> "CycleReport": ...
    async def run_forever(self, stop_event: asyncio.Event) -> None: ...

# scheduler/dispatch.py
class Dispatcher:
    async def dispatch(self, task_ids: Sequence[str], now: datetime) -> "DispatchReport": ...

# scheduler/kueue.py
class KueueReconciler:
    def desired(self, decision: WindowDecision) -> ClusterQueueDesired: ...
    async def reconcile(self, desired: ClusterQueueDesired, *, fence: int) -> bool: ...

# scheduler/preemption.py
class PreemptionExecutor:
    async def execute(self, plan: PreemptionPlan, now: datetime) -> "PreemptionReport": ...
    async def compensate_timeouts(self, now: datetime) -> int: ...

# watchdog/prometheus.py
class PrometheusClient:
    async def instant(self, query: str, *, now: datetime) -> PromResult: ...
    async def instant_many(self, specs: Mapping[str, str], *, now: datetime) -> dict[str, PromResult]: ...

# watchdog/gate.py
class GateController:
    def evaluate(self, bundle: SignalBundle, window: WindowState, now: datetime) -> HeadroomSnapshot: ...

# watchdog/loop.py
class WatchdogLoop:
    async def run_once(self, now: datetime) -> HeadroomSnapshot: ...
```

服务内部函数一律接收 `now` 参数，禁止在函数体内取系统时钟；`main.py` 在装配期创建
`SystemClock` 并把 `now` 逐层传入，测试替换为 `FakeClock`。所有服务的构造函数只接收
Protocol/配置，不接收具体 SDK 客户端，便于单元测试。

## 2. 关键算法

### 2.1 潮汐日历：跨午夜、节假日与调休

默认规则是“工作日 18:00–次日 08:00 开放；周末/节假日全天开放；时区 Asia/Shanghai”。
跨午夜窗口的关键不是把 18:00–08:00 当成一个连续区间，而是把它拆成**两个属于不同日历日的片段**：

- 晚间片段：`[start, 24:00)`，归属当天 D；是否开放取决于 D 的日类型。
- 清晨片段：`[00:00, end)`，归属前一天 D-1；是否开放取决于 D-1 的日类型。

如果只看 `dt.date()`，周一 02:00 会被误判为“周一不是周末且当前时间不在 18:00–24:00，所以关闭”，
而实际上它属于周日 18:00 开启的窗口。因此判定必须同时看“当天日类型”和“前一天日类型”。
日类型优先级固定为：**手动覆盖 > 调休上班日 > 节假日 > 周末 > 普通工作日**。调休上班日必须压过
周末，否则“周六补班”会被错误地全天开放；节假日与调休互斥，若配置冲突以调休为准并记录告警。

```
function is_open(dt):
    d = local_date(dt, tz); t = local_time(dt, tz)
    if override == FORCE_OPEN: return True
    if override == FORCE_CLOSED: return False
    kind = day_kind(d)
    if kind == HOLIDAY:
        return True                       # 节假日全天开放
    if kind == WEEKEND and weekend_all_day:
        return True                       # 周末全天开放
    for (start, end) in weekday_windows:
        if start < end:                   # 同日窗口
            if kind_is_window_day(d) and start <= t < end: return True
        else:                             # 跨午夜窗口
            if t >= start and kind_is_window_day(d): return True
            if t < end and kind_is_window_day(d - 1day): return True
    return False

function kind_is_window_day(d):
    k = day_kind(d)
    if k in (WEEKDAY, MAKEUP_WORKDAY): return True
    if k == WEEKEND: return not weekend_all_day
    return False                          # 节假日已在全天分支返回
```

手动开关带过期时间（默认 4 小时，配置项 `manual_override_ttl_min=240`）：管理员操作写入
`override_mode` 与 `override_until`，调度器每周期先判断 `now >= override_until`，过期则按
`AUTO` 处理并写审计；`TidalCalendar` 只接收生效后的 `Override` 枚举，不持有过期逻辑，
保持域对象纯粹。FORCE_OPEN 也不能绕过 headroom 门禁，它只跳过日历资格；FORCE_CLOSED 则
无条件进入 DRAINING，用于故障演练。

`next_transition(dt)` 不采用逐分钟扫描，而是**生成候选边界再取最小**：对 `dt.date()-1` 到
`dt.date()+8` 的每一天，生成 00:00、每个窗口的 start、每个窗口的 end、以及 24:00（即次日 00:00），
按时间排序后，找到第一个 `boundary > dt` 且 `is_open(boundary)` 与 `is_open(boundary - 1s)` 不同的点。
最多约 9 天 × 6 个边界 = 54 个候选，纯函数、微秒级，可放心每周期调用。`window_end(dt)` 定义为
`next_transition` 中第一个“由开变关”的边界；若当前关闭则返回 `None`。

`drain_start(dt)`：若 `is_open(dt)` 为真，取当前窗口的关闭边界 `end`，返回 `end - drain_lead`；
若已处于 drain 区间，仍返回真实时间戳（可能早于 `dt`），由调用方决定是否立即排空。窗口关闭后，
`drain_start` 返回 `None`，调度器不得在关闭态继续发 drain 信号。

日历热加载：节假日表与调休表来自配置或数据库，带单调递增的 `holidays_version`。调度器每周期比较
版本号，变化时构造新的 `TidalCalendar` 并原子替换引用；旧对象因不可变可安全被正在执行的周期持有。
所有日期以 `date` 存储、以 `datetime.combine(d, time, tzinfo=ZoneInfo(tz))` 构造，禁止在 aware
datetime 上直接 `replace(hour=20)`（跨 DST 会错位，虽然 Asia/Shanghai 当前无 DST，但代码不得依赖
这一事实）。跨午夜窗口的 `end` 若早于 `start`，构造时统一加一天，存储在内部规范化表示中。

### 2.2 窗口相位状态机与滞回

窗口不是布尔量，而是四相状态机。相位只由“日历资格”和“SLO 门禁”两个输入驱动，且带最小驻留与
非对称停留时间，防止 headroom 噪声导致频繁开合。

| 当前相位 | 条件 | 目标相位 | 动作 |
|---|---|---|---|
| CLOSED | eligible 且 admittable 连续 `start_streak` 个周期 | OPEN | 开启准入，启动斜坡 |
| CLOSED | eligible 但未 admittable | PAUSED_BY_SLO | 不开准入，等待恢复 |
| OPEN | `not eligible` | DRAINING | 停止准入，发 drain |
| OPEN | admittable 变 false 连续 `stop_streak` 个周期 | PAUSED_BY_SLO | 停止准入，保留运行任务 |
| PAUSED_BY_SLO | admittable 连续 `start_streak` 个周期 | OPEN | 恢复准入 |
| PAUSED_BY_SLO | `not eligible` | DRAINING | 停止准入并排空 |
| DRAINING | running == 0 或已过窗口关闭点 | CLOSED | 清理，等待下一窗口 |
| 任意 | 管理员 FORCE_CLOSED | DRAINING | 立即排空 |
| 任意 | 管理员 FORCE_OPEN | OPEN（仍受 admittable 约束） | 跳过日历资格 |

`WindowController.evaluate` 的判定顺序是：先算 `eligible = calendar.is_open(now)`，再根据
`admittable`、`running`、上一相位与 `last_change` 决定目标相位。最小驻留用“距离上次切换的采样数”
而非墙钟实现，便于假时钟测试：`dwell_samples = (now - last_change) // interval`。默认
`T_min_state=10min`，即 120 个 5s 周期；该参数只限制 OPEN↔PAUSED 的切换，DRAINING 与 CLOSED
不受限制，保证窗口到点必须让路。紧急抢占是唯一例外：它绕过 dwell，由 watchdog 事件直接触发
`PAUSED_BY_SLO`，并锁定 `emergency_hold` 直到连续 10 分钟干净或人工解除。

滞回参数：`θ_start=0.25`、`θ_stop=0.15`、`stop_streak=2`（D-019）；开启方向使用 `start_streak=3`
（research/03 的非对称建议：快速刹车、缓慢起步）。TP=8 推理池使用 `θ_start=0.35`、
`θ_stop=0.15`（起点更高，停止沿用全局阈值），由独立 `Hysteresis` 实例维护。门禁判定取所有“本轮可能落到的池”的交集：
只要有一个池未达 start 阈值，整体就不放行，这与 headroom 的 min 合成保持同一保守哲学。

### 2.3 headroom 的 min 合成与失明保护

信号先归一化为裕量，再取最小值，**禁止加权平均**。加权平均会把“CPU 很空但 SLO 已贴线”平均成
“尚可”，从而超卖；min 的另一个好处是运维一眼能看出是哪个维度卡住。

```
signal registry（watchdog/signals.py，可由配置覆盖）：
  ttft_p99_s        lower_better  redline=1.5
  tpot_p99_s        lower_better  redline=0.08
  queue_depth       lower_better  redline=64
  kv_free_ratio     higher_better redline=0.50   # 1 - gpu_cache_usage_perc
  cpu_free_ratio    higher_better redline=0.50
  mem_free_ratio    higher_better redline=0.50
  psi_cpu           lower_better  redline=0.10

normalize_margin(value, redline, lower_better):
    return clamp01(1 - value/redline)
normalize_margin(value, redline, higher_better):
    return clamp01(value/redline)
```

失明保护：任何必需信号查询失败、结果为空、或样本时间戳早于 `now - 90s`，**不得当作 0 或缺省值**，
而是把该信号的原始值置为“裕量 0 对应的值”（`lower_better` 置 redline，`higher_better` 置 0），
并记录 `stale_signals`。这样 `compute_headroom` 自然得到 `headroom=0`，门禁 fail-closed。
契约的 `HeadroomSnapshot` 没有 `stale` 字段，因此失明状态不进入快照结构，而由 watchdog 的
`GateSnapshot` 扩展结构与指标 `watchdog_signal_stale_total` 承载；调度器读到的快照 headroom 已是 0，
无需额外判断。`compute_headroom` 必须对空 `signals` 返回 0，对未知信号按 `lower_better` 处理并
在测试中锁定该行为。

### 2.4 批量准入名额：headroom × 容量 × 密度上限

每个周期回答“这一轮最多放多少”。名额必须同时受四个约束：SLO 裕量、节点密度上限、CPU 预算、
单批上限；再用阻尼系数 β 和平滑斜坡避免“开闸放水→SLO 击穿→猛停”的振荡。

```
capacity_slots = min(
    node_count * density_cap_per_node,
    floor(agent_cpu_budget / ref_cpu_per_agent)
)
target_concurrency = floor(clamp01(headroom) * capacity_slots)
gap = max(0, target_concurrency - running - admitted_not_started)
ramp = 1.0
if window_opened_at is not None:
    ramp = clamp01((now - window_opened_at) / ramp_up_s)   # 前 10 分钟 0→1 线性
batch_size = clamp(floor(beta * gap * ramp), 0, batch_max)
```

参数默认：`density_cap_per_node=96`、`ref_cpu_per_agent=2.0`、`beta=0.5`、`batch_max=500`、
`ramp_up_s=600`。`node_count` 与 `agent_cpu_budget` 来自 `ClusterCapacitySource`：优先读取
K8s 节点标签 `tidal.io/agent-allowed=true` 的数量与 allocatable 减去推理 p95 后的预算；开发态
允许配置静态回退值（`agent_node_count=1250`、`agent_cpu_budget=125000`），回退必须在 `/readyz`
上标记为 degraded。`admitted_not_started` 统计 `tasks.state='ADMITTED'` 且租约未过期的数量，
避免“已准入但 Pod 尚未 Running”被重复计算为余量。

若 `target_concurrency <= running + admitted_not_started`，本轮 `batch_size=0`，但调度器仍需执行
drain、抢占、过期与事件消费，不得整轮短路。若窗口剩余时间不足（`window_end - now <= drain_lead`），
`batch_size` 强制为 0，相位进入 DRAINING。契约中的 `est_cpu` 用于更细的单任务适配：dispatch
阶段用 `sum(est_cpu) <= agent_cpu_budget - reserved` 做二次裁剪，避免“名额够但 CPU 不够”的超卖。

### 2.5 DRF + 老化 + EDF 完整伪代码

三层职责必须解耦：租户间决定“轮到谁”，租户内决定“先跑哪个”，时间维度决定“谁等太久”。
`drf_allocate` 只做租户间选择；它接收的候选已经按租户内 EDF 排好序。

```
function edf_sort(entries):
    return sorted(entries, key=lambda e: (
        0 if e.deadline is not None else 1,
        e.deadline if e.deadline is not None else DATETIME_MAX,
        -e.priority,
        e.enqueue_seq,
    ))

function aging_boost(entry, now, t_ref_s=3600):
    wait = max(0, (now - entry.queued_at).total_seconds())
    return min(1.0, wait / t_ref_s)          # 0..1，越大越“老”

function drf_allocate(candidates, usage, weights, capacity_slots, alpha=0.2, t_ref_s=3600):
    if capacity_slots <= 0: return []
    queues = {t: edf_sort(list(es)) for t, es in candidates.items() if es}
    local = {t: usage.get(t, ResourceUsage()).model_copy(deep=True) for t in queues}
    picked = []
    while len(picked) < capacity_slots:
        best = None
        for tenant, q in queues.items():
            if not q: continue
            u = local[tenant]
            share = max(u.cpu, u.mem)                  # 主导份额（已归一化）
            weight = max(weights.get(tenant, 1.0), EPS)
            head = q[0]
            now_ref = u.evaluated_at or head.queued_at
            age = aging_boost(head, now_ref, t_ref_s=t_ref_s)
            score = share / weight - alpha * age       # 越小越优先
            deadline_key = (0, head.deadline) if head.deadline else (1, DATETIME_MAX)
            key = (round(score, 3), deadline_key, -head.priority, head.enqueue_seq)
            if best is None or key < best.key:
                best = Best(tenant, key, head)
        if best is None: break
        q = queues[best.tenant]
        head = q.pop(0)
        picked.append(head.task_id)
        u = local[best.tenant]
        local[best.tenant] = u.model_copy(update={
            "cpu": min(1.0, u.cpu + head.est_cpu / max(u.cpu_capacity, EPS)),
            "mem": min(1.0, u.mem + head.est_mem_gb / max(u.mem_capacity, EPS)),
        })
        if not q: del queues[best.tenant]
    return picked
```

三个容易写错的地方必须由测试钉住。第一，`round(score, 3)` 是刻意制造“近似相等”，让 deadline
在公平度接近时接管；不 round 会导致浮点噪声永远压过 EDF。第二，老化项做减法而不是加法，且 α
默认 0.2；α 过大会退化成 FIFO，破坏权重公平。第三，同一租户在本轮可能被连续选中多次，因此
`local[tenant]` 必须在每次选完后按任务估算资源增量更新，否则会把一个租户的 500 个任务一次性放空。
大任务无法凑齐资源时不得在循环里反复重试；dispatch 阶段对 `fits` 失败的任务执行 `requeue` 并
在 QueueEntry 上保留原 `enqueue_seq`，本轮不再参与，避免活锁。

### 2.6 回填与预留时间轴（P1，随 US-007 交付基础版）

P0 先实现“队首预留 + 小任务回填”的简化版，避免窗口内队首大任务造成碎片浪费。预留必须落到时间轴，
而不只是“当前空闲”：

```
Reservation(start, end, cpu, mem, task_id)
ReservationTimeline.reservations: tuple[Reservation, ...]
  .conflicts(start, end, cpu, mem) -> bool     # 与任一预留区间重叠且资源冲突
  .with_reservation(r) -> ReservationTimeline  # 返回新对象，不可变

function plan_backfill(head, candidates, now, window_end, free, timeline, cfg):
    t_res = earliest_start(head, now)            # 由预留时间轴推导
    if t_res is None or t_res <= now: return []
    out = []
    for j in candidates(limit=cfg.bf_max_job_test):   # 默认 200
        if j.task_id == head.task_id: continue
        if not fits(j, free): continue
        if now + j.est_duration_s > t_res: continue   # 会拖到预留之后
        if j.deadline and now + j.est_duration_s > j.deadline: continue
        if timeline.conflicts(now, now + j.est_duration_s, j.est_cpu, j.est_mem_gb): continue
        out.append(j); free -= j; timeline = timeline.with_reservation(...)
    return out
```

回填仍受 `batch_size` 与 headroom 双重约束；不能因为“塞得下”就无限放。若当前窗口剩余时间连一个
候选都跑不完，直接把 `run_after` 设为下一窗口开始，不在关闭前启动。任务时长估算缺失时用
`est_duration_s`，冷启动默认 1800s；两周后用截尾均值替换（research/05 §5.2.8）。

### 2.7 出队 SQL 与 SKIP LOCKED

出队分两个短事务：第一个事务只做“选中 + 标记 CLAIMED + 写短租约”；第二个事务在决定真正准入后
把任务改 ADMITTED 并删除/关闭队列行。K8s 调用绝不放在任何事务内。这样即使 dispatch 崩溃，
CLAIMED 行在 30s 后自动回到 QUEUED，不会丢任务，也不会被两个调度器同时领走。

```sql
-- $1 = limit, $2 = exclude_tenants (text[]), $3 = claim_owner
WITH picked AS (
  SELECT q.id
  FROM queue_entries q
  WHERE q.state = 'QUEUED'
    AND q.run_after <= now()
    AND NOT (q.tenant_id = ANY($2::text[]))
  ORDER BY q.priority DESC, q.queued_at ASC, q.id ASC
  FOR UPDATE SKIP LOCKED
  LIMIT $1
)
UPDATE queue_entries q
SET state = 'CLAIMED',
    claim_owner = $3,
    claim_expires_at = now() + interval '30 seconds'
FROM picked
WHERE q.id = picked.id
RETURNING q.id, q.task_id, q.tenant_id, q.priority, q.deadline,
          q.queued_at, q.enqueue_seq, q.est_cpu, q.est_mem_gb;
```

上面的全局 ORDER BY 只解决“谁更紧急”，不解决“样本里有没有低权重租户”。10k 突发时，高优先级
租户可能占满全部候选，低优先级租户连进入 DRF 的机会都没有。因此 `dequeue_batch` 的 PG 实现
必须在**同一个短事务内做两段式采样**：第一段用 LATERAL 取每个活跃租户的队首（保证每个租户
至少一个候选），第二段用上面的全局 SQL 补足剩余名额，两段都 `SKIP LOCKED`，按 `task_id`
去重。两段合计不超过 `limit`，不会放大锁范围。

```sql
-- 第一段：每租户队首（$1=limit, $2=exclude_tenants, $3=claim_owner）
WITH active_tenants AS (
  SELECT DISTINCT q.tenant_id
  FROM queue_entries q
  WHERE q.state = 'QUEUED' AND q.run_after <= now()
    AND NOT (q.tenant_id = ANY($2::text[]))
),
heads AS (
  SELECT h.id
  FROM active_tenants t
  CROSS JOIN LATERAL (
    SELECT q.id
    FROM queue_entries q
    WHERE q.tenant_id = t.tenant_id
      AND q.state = 'QUEUED' AND q.run_after <= now()
    ORDER BY q.priority DESC, q.queued_at ASC, q.id ASC
    FOR UPDATE SKIP LOCKED
    LIMIT 1
  ) h
  LIMIT $1
)
UPDATE queue_entries q
SET state = 'CLAIMED', claim_owner = $3,
    claim_expires_at = now() + interval '30 seconds'
FROM heads WHERE q.id = heads.id
RETURNING q.id, q.task_id, q.tenant_id, q.priority, q.deadline,
          q.queued_at, q.enqueue_seq, q.est_cpu, q.est_mem_gb;
```

第二段使用本节第一条 SQL，并把 `limit` 改为 `limit - 第一段返回数`。若第一段已占满名额则跳过
第二段。租户数在万级任务下通常为数百到数千，`DISTINCT tenant_id` 命中部分索引后代价可控；
若租户数超过 5000，应改为按租户分层（团队队列）采样，避免 LATERAL 分支过多。该实现方式
改变了“先到先得”的全局顺序，但公平调度本来就不承诺 FIFO；`enqueue_seq` 仍是租户内 EDF/FIFO
的平局依据。

过期租约回收（每周期一次，小批量）：

```sql
UPDATE queue_entries
SET state = 'QUEUED', claim_owner = NULL, claim_expires_at = NULL
WHERE id IN (
  SELECT id FROM queue_entries
  WHERE state = 'CLAIMED' AND claim_expires_at < now()
  FOR UPDATE SKIP LOCKED
  LIMIT 200
);
```

租约续期与任务级栅栏：`tasks` 表另有 `lease_owner`、`lease_epoch`、`lease_expires_at`，
由 runner 心跳续租；scheduler 在把任务从 ADMITTED 撤回 QUEUED 时执行
`UPDATE tasks SET state='QUEUED', lease_epoch=lease_epoch+1 WHERE id=$1 AND state='ADMITTED' AND lease_epoch=$2`。
影响行数为 0 说明 runner 已抢先推进状态，调度器必须放弃本轮并记录冲突指标。所有 `now()` 来自
数据库，应用侧时钟只用于纯函数评估。

### 2.8 排队可见性与 ETA（US-004）

fairshare 之下“排队位置”不是良定义概念，后提交的短任务可能因回填先跑。因此控制台的主信息必须是
“预计执行窗口 + 队列水位 + 解释”，位置只作辅助。`estimate_eta` 用位置与容量的快速近似：

```
function estimate_eta(position, capacity_slots, mean_service_s, now,
                      window_end, drain_lead, next_window_start=None):
    if capacity_slots <= 0 or mean_service_s <= 0:
        return ETAInterval(None, None, "unknown", "no_capacity")
    if position <= capacity_slots:
        wait_s = 0
    else:
        # M/M/c 的位置型近似：每腾出一个槽位的期望间隔 = 1/(c*mu)
        wait_s = (position - capacity_slots) / (capacity_slots / mean_service_s)
    p50 = now + timedelta(seconds=wait_s)
    p90 = now + timedelta(seconds=wait_s * 1.8)   # 保守放大，避免单点假精确
    if window_end and p50 > window_end - drain_lead:
        # 跨窗口：只有知道下一窗口开始时间才给具体值，否则标记 unknown
        if next_window_start is None:
            return ETAInterval(None, None, "unknown", "cross_window_unknown")
        return ETAInterval(p50=next_window_start,
                           p90=next_window_start + timedelta(seconds=wait_s),
                           confidence="low", basis="cross_window")
    confidence = "high" if position <= capacity_slots else "medium"
    return ETAInterval(p50, p90, confidence, basis=f"pos={position},c={capacity_slots}")
```

调度器每周期把 `QueueSnapshot`（全局/租户深度、running、capacity、phase、headroom、ETA 参数）
写入 Redis `tidal:queue:snapshot`，TTL 30s；apiserver 的队列视图优先读缓存，缓存失效时回退到
`QueueRepo.depth()` 与 `position()` 的 PG 查询，并在响应 meta 中标记 `source=cache|pg`。
`position(task_id)` 契约只返回一个 int，本 Spec 定义为**全局位次（1-based）**，租户内位次由
apiserver 用租户深度另算；该决定写入接口注释，避免后续误解。深度查询：

```sql
SELECT tenant_id, count(*) AS depth
FROM queue_entries WHERE state = 'QUEUED'
GROUP BY GROUPING SETS ((tenant_id), ());
```

全局位次查询（与契约 `position(task_id) -> int` 对应；`$1` 为 task_id）：

```sql
SELECT count(*) + 1 AS position
FROM queue_entries q
JOIN queue_entries me ON me.task_id = $1
WHERE q.state = 'QUEUED'
  AND q.run_after <= now()
  AND (q.priority > me.priority
       OR (q.priority = me.priority AND q.queued_at < me.queued_at)
       OR (q.priority = me.priority AND q.queued_at = me.queued_at AND q.id < me.id));
```

若任务已不在 QUEUED（已准入/已终态），返回 0 并由 apiserver 解释为“已开始或已结束”。

### 2.9 抢占受害者选择（US-010 调度侧）

抢占只为保护推理 SLO 或窗口收尾，绝不用于“腾地方给另一个 Agent”。受害者选择是纯函数，
输入为任务快照，输出任务 ID 列表；实际 drain 与 checkpoint 由 runner/agent-runtime 完成。

```
function select_preemption_victims(tasks, need_slots, now, min_runtime_s=300,
                                   max_batch=100, exclude=set()):
    eligible = []
    for t in tasks:
        if t.state is not RUNNING: continue
        if t.id in exclude: continue
        runtime = (now - (t.started_at or now)).total_seconds()
        if runtime < min_runtime_s and not emergency: continue
        eligible.append(t)
    # 先牺牲“已建立检查点”的，再牺牲低优先级/新任务；绝不先杀无检查点的长任务
    eligible.sort(key=lambda t: (
        0 if (t.checkpoint_step > 0 or t.checkpoint_uri) else 1,
        t.priority,
        t.started_at or DATETIME_MAX,
        -t.est_cpu,
        t.id,
    ))
    out, freed = [], 0.0
    for t in eligible:
        if freed >= need_slots or len(out) >= max_batch: break
        out.append(t.id); freed += t.est_cpu
    return PreemptionPlan(tuple(out), reason, freed, capped=len(out) >= max_batch)
```

最小保护期默认 300s：刚启动 30 秒的任务还没建立第一个检查点，抢占等于白跑。紧急红线是唯一可以
绕过最小保护期的路径，但仍要求“至少产生过一次检查点”优先；若一个任务完全没有检查点且已运行
超过 2 小时，宁可先暂停准入并告警，也不要在红线时把它杀掉。该策略由 `emergency` 关键字参数
控制，默认 false，只有 watchdog 的硬红线事件传 true。

## 3. 服务设计

### 3.1 scheduler 主循环（asyncio，5 秒周期）

调度器是“单领导者执行、多副本热备”的模型。每个实例都运行 asyncio 事件循环与健康服务，
但只有持有 Redis 锁的实例执行写操作；备副本仍可响应 `/healthz`、`/metrics`，并在
`leader_is_leader{instance=...}` 指标上暴露状态。领导锁 TTL 15s，每 5s 续期一次；续期失败立即
降级为备副本并中止本轮剩余写操作。锁值使用 `instance_id:boot_id`，boot_id 每次进程启动随机生成，
防止旧进程恢复后误以为自己仍是领导者。

```
async def run_forever(stop_event):
    while not stop_event.is_set():
        started = monotonic()
        try:
            if leader.is_leader and await leader.renew(owner):
                pass
            elif await leader.try_acquire(owner):
                metrics.leader_changes.inc()
            if leader.is_leader:
                report = await run_once(await pg_clock.now())
                metrics.cycle_duration.observe(monotonic() - started)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("scheduler cycle failed")
            metrics.cycle_errors.inc()
        elapsed = monotonic() - started
        await sleep(max(0.0, schedule_interval_s - elapsed))   # 漂移补偿
```

`run_once(now)` 的阶段严格按顺序执行，每个阶段单独 try/except，前一阶段失败不清空后续阶段的
安全动作（例如 headroom 查询失败时仍要执行 drain 与过期处理）。阶段如下：

1. **时钟与配置**：`now = await pg_clock.now()`（数据库时间）；若日历版本变化则热加载。
2. **读取门禁**：从 `GateStateStore` 读 watchdog 发布的快照；缺失或 `snapshot.ts` 超过
   `2 * watchdog_interval` 视为失明，按 `headroom=0`、`stale=True` 处理。
3. **相位推进**：`admittable = hysteresis.update(snapshot.headroom, window_open) and not stale`；
   `decision = window_controller.evaluate(now, eligible=calendar.is_open(now),
   admittable=admittable, running=running_count)`。
4. **发布窗口状态**：写 Redis `tidal:window:state`（相位、headroom、next_transition、drain_at，
   TTL 30s），供 watchdog 与控制台读取；写失败只告警，不阻塞。
5. **Kueue 调和**：若 `desired_cluster_queue(...)` 与上次应用值不同，调用 `KueueReconciler.reconcile`；
   成功后在 Redis 记录 applied 值，失败记录指标并在下一周期重试。
6. **准入与派发**：仅当 `phase in (OPEN,)` 且 `admittable` 且 `not stale` 时执行。先算
   `AdmissionPlan`，再按需领取候选；若 `batch_size=0` 跳过但不清空本周期后续步骤。
7. **过期与风险**：把 `deadline < now` 且仍 QUEUED 的任务迁移 EXPIRED（每批 ≤200）；对 RUNNING
   且预计完成时间超过窗口关闭 + drain 预算的任务，调用一次 `JobLauncher.signal_drain`（幂等），
   不直接改状态。该阶段把“AT_RISK”写事件流，供控制台展示。
8. **抢占超时补偿**：扫描 `preempting_since` 超过 120s 仍为 RUNNING 的任务，调用
   `JobLauncher.cancel` 后按 `PREEMPTED` 迁移，`run_after` 设为下一窗口开始；所有迁移带 CAS。
9. **快照发布**：写 `tidal:queue:snapshot` 与调度器自身指标。

准入阶段的候选获取流程是：先 `tenant_repo.list()` 得到租户与 quota；对 `count_running >=
max_concurrent` 或当日 CPU·h / token 超硬配额的租户放入 `exclude_tenants`；调用
`queue_repo.dequeue_batch(limit=min(batch_max * 2, 1000), exclude_tenants=...)` 领取候选
（adapter 内部按 §2.7 两段式采样，保证每个活跃租户至少一个候选；oversample 2 倍给 fairshare
选择空间）；按 tenant 分组并对每组 `edf_sort` 后截断到
`per_tenant_cap`（默认 50）；构造 `ResourceUsage`（含 `evaluated_at=now`）；调用
`drf_allocate(..., capacity_slots=plan.batch_size)`；未选中的候选立即 `requeue` 回 QUEUED。
这里“领取”只是队列行状态，任务本身仍为 QUEUED，直到 dispatch 事务把状态改 ADMITTED。

派发（`dispatch.py`）对每个选中任务执行：

```
1. 重新读取 task；若 state != QUEUED 或 deadline < now，放弃并 requeue/expire。
2. 若 attempts >= max_attempts，迁移 FAILED（reason="attempts_exhausted"），不发 Job。
3. 计算 est 资源，若超出剩余预算则 requeue（保留原序），跳过。
4. 单事务：CAS tasks.state QUEUED->ADMITTED、lease_epoch+1、lease_owner=scheduler、
   lease_expires_at=now()+60s；queue_entries 置 ADMITTED（或删除）；插入 task_events。
5. 事务提交后调用 JobLauncher.launch(task, tenant)，超时 10s。
6. 失败：CAS ADMITTED->QUEUED（lease_epoch+1），run_after=now()+指数退避，
   不消耗 attempts；同时对 `queue_entries` 做 upsert（task_id 唯一），保留原 enqueue_seq
   与 queued_at，保证重排后不插队；成功：记录 job_name 到日志与指标，等待 runner 写回 RUNNING。
```

Job 创建必须幂等：`launch` 的 job 名固定为 `tidal-<task_id[:8]>`，runner 对同名 Job 执行
get-or-create，重复调用返回已存在的 Job。调度器不直接写 RUNNING，也不轮询 Job 状态；
RUNNING 由 runner 的 informer 写回，调度器只通过事件流感知。这是“准入先于建 Job”的硬约束：
任何时刻处于 Pending 的 Job 数量不超过本轮 `batch_size`，而不是整个队列。

### 3.2 领导者选举与栅栏

Redis 实现使用 `SET key value NX PX ttl` 抢锁，续期用 Lua 保证“值相等才续期”，释放同理。
栅栏令牌用于 Kueue patch 与批量派发：每次成功抢锁后 `INCR tidal:scheduler:fence` 得到单调
`fence`，所有外部写请求的日志与事件携带该值。Kueue patch 不原生支持 fencing token，因此改用
Redis 互斥锁 `tidal:cq:patch`（SET NX PX 5000）串行化，并在 patch 前再次确认领导权。
即使发生双主（网络分区导致旧主未及时感知），SKIP LOCKED 与任务级 `lease_epoch` 仍能阻止
双派发；最坏情况是同一个 Job 被两次 get-or-create，幂等层兜底。

### 3.3 与 Kueue stopPolicy 的交互

调度器是 ClusterQueue 的**唯一写者**。watchdog 只发布门禁状态，不直接 patch CQ，避免两个写者
在窗口边界与 SLO 暂停之间互相覆盖；research/02 §2.8.1 建议 watchdog patch CQ，本 Spec 依据
brief §5.1“平台 scheduler 只决定业务策略，Kueue 执行资源动作”收敛为单写者，属于职责细化而非
契约偏离。期望态映射如下（Agent CQ 名 `cq-tidal-agent`，推理 CQ 名 `cq-inference`，
cohort `tidal-shared`）：

| 相位/条件 | agent nominalQuota | agent stopPolicy | inference lendingLimit |
|---|---|---|---|
| CLOSED 且未到预热点 | 0 | HoldAndDrain | 0 |
| 预热（窗口开启前 5 分钟） | night_cpu | Hold | lend_limit |
| OPEN | night_cpu | None | lend_limit |
| PAUSED_BY_SLO | night_cpu | Hold | lend_limit |
| DRAINING | night_cpu | HoldAndDrain | lend_limit |
| CLOSED | 0 | HoldAndDrain | 0 |

窗口边界必须错位：drain 在关闭前 15 分钟开始（`stopPolicy: HoldAndDrain`，停止准入并优雅驱逐），
窗口正式关闭时再把 `nominalQuota` 归零、推理 `lendingLimit` 归零。这样不会出现“07:59 准入、
08:00 立刻驱逐”的批次。预热时先把配额拉起但保持 `Hold`，让 Kueue 的记账与调度器预热，避免
18:00 整点所有 CQ 同时变更造成惊群。

`KueueReconciler.reconcile` 的实现要求：先 GET 当前 CQ，比较 `spec.stopPolicy`、
`spec.resourceGroups[*].flavors[*].resources[*].nominalQuota`、推理 CQ 的 `lendingLimit`；
仅在有差异时构造 JSON Patch，并带 `test /metadata/resourceVersion` 做乐观并发控制；409 冲突时
重新 GET 并重试，最多 3 次、指数退避加抖动；patch 失败不阻塞其它阶段，但 `cq_patch_failure`
指标与告警必须触发。`stopPolicy` 是枚举字符串，`None` 在 JSON Patch 中用 `null`，
`Hold`/`HoldAndDrain` 用字符串；不得用删除字段的方式表达 `None`，否则 Kueue 可能回退到默认值。

SLO 暂停与恢复只改 `stopPolicy`（Hold / None），不改 `nominalQuota`；窗口开关才改配额。
紧急红线时先置 `Hold`（停止新准入），再由抢占路径驱逐；**不使用 HoldAndDrain**，因为
HoldAndDrain 的驱逐顺序不受平台控制，可能先杀无检查点任务。窗口关闭才使用 HoldAndDrain。

### 3.4 与 runner 的 JobLauncher 边界

`scheduler` 只依赖契约 §6 的 `JobLauncher` Protocol，不 import kubernetes 客户端。边界语义：

- `launch(task, tenant) -> str`：创建（或 get-or-create）单个 Job，返回 job 名；必须幂等；
  不得等待 Pod 调度完成；失败抛 `UpstreamError`，调度器按平台错误处理（不消耗 attempts）。
- `cancel(job_name)`：删除 Job 并等待其 Pod 终止；用于启动失败回滚与抢占超时。
- `signal_drain(job_name)`：向 Pod 注入优雅退出信号（SIGTERM/文件标记）；不删除 Job。
- runner 负责把 `ADMITTED→RUNNING`、`RUNNING→CHECKPOINTED/SUCCEEDED/FAILED/PREEMPTED`
  写回 PG 并发布事件；scheduler 的事件消费者据此推进后续状态与重新排队。
- 退出码 75 表示已检查点可恢复，runner 写 `CHECKPOINTED`；调度器收到后迁移
  `CHECKPOINTED→PREEMPTED→QUEUED`，并设置 `QueueEntry.run_after = next_window_start`。
- 退出码 2 表示可重试失败，runner 写 `FAILED` 后由调度器按 `attempts < max_attempts`
  决定重排；退出码 1 不可重试，直接 FAILED 并保留产物。

调度器与 runner 之间没有同步 RPC 依赖（除 launch/cancel/signal 三个命令）。所有状态以 PG 为
唯一事实源，事件流只是加速通知；即使 Redis Stream 全丢，5 秒轮询也能让状态最终一致。

DRAINING 阶段存在两个合法的终止来源：Kueue 的 `HoldAndDrain` 驱逐，以及调度器对
“预计无法在窗口内完成”的任务主动 `signal_drain`。两者可能先后到达同一 Pod，因此
runner/agent-runtime 的 SIGTERM 处理必须幂等（第一次进入优雅退出，后续忽略），
调度器也必须接受“已收到 drain 的任务继续运行到当前步骤边界”的延迟，不得重复下发取消。
抢占执行器维护 `preempting_since`，同一任务 120s 内只下发一次 drain。

### 3.5 watchdog 30 秒循环与 Prometheus 适配

watchdog 是独立 Deployment，单副本即可（无状态，可水平扩展但只会重复查询）。每个周期：

```
async def run_once(now):
    window = await gate_store.read_window_state()          # scheduler 发布，缺失则 fail-closed
    results = await client.instant_many(SIGNAL_SPECS)      # 并发上限 8，单查询 3s 超时
    bundle = assemble_signals(results, now, stale_after_s=90)
    snapshot = compute_headroom(bundle.values, REDLINES, directions=DIRECTIONS)
    snapshot = snapshot.model_copy(update={
        "ts": now,
        "window_open": window.open,
        "admittable": hysteresis.update(snapshot.headroom, window.open),
        "pool_thresholds": {"default": 0.25, "tp8": 0.35},
    })
    await gate_store.write(snapshot, window.phase)
    decision = detect_emergency(bundle, now, state, cfg)
    if decision.triggered:
        await emergency.publish(decision, snapshot)
        hysteresis.force_pause("emergency")                # 绕过 dwell
    return snapshot
```

PromQL 模板（与 research/03 §3.3.3 对齐，查询结果统一转成标量）：

```promql
# TTFT p99（秒）
histogram_quantile(0.99,
  sum by (le) (rate(vllm:time_to_first_token_seconds_bucket{model_name=~"$model"}[5m])))

# TPOT p99（秒）
histogram_quantile(0.99,
  sum by (le) (rate(vllm:inter_token_latency_seconds_bucket{model_name=~"$model"}[5m])))

# 推理队列深度（等待请求数）
sum(vllm:num_requests_waiting)

# KV 缓存空闲率（vLLM 暴露的是已用比例）
1 - max(vllm:gpu_cache_usage_perc)

# 节点 CPU 压力（PSI，取推理节点池最大值）
max(rate(node_pressure_cpu_waiting_seconds_total{pool="inference"}[5m]))

# 内存压力（PSI）
max(rate(node_pressure_memory_stalled_seconds_total{pool="inference"}[5m]))

# 拒绝率（429 占比，作为辅助信号）
sum(rate(http_requests_total{code="429"}[5m])) / clamp_min(sum(rate(http_requests_total[5m])), 1e-9)
```

`PrometheusClient` 要求：使用 `httpx.AsyncClient`，连接池复用，`/api/v1/query` 的 `time` 显式
传 `now`（避免依赖 Prometheus 本地时钟），响应解析为 `PromResult(series, ts, stale, error)`；
HTTP 非 2xx、`status != "success"`、空结果、NaN/Inf 全部视为不可用；单信号失败不影响其它信号
（`asyncio.gather(return_exceptions=True)`）；失败率与延迟打点。`assemble_signals` 对每个
`SignalSpec` 执行 reducer（`sum`/`max`/`avg`），再按注册表转换为统一单位（秒、比例、个数），
缺省值按 §2.3 的 fail-closed 规则填充，并输出 `stale_signals`。

`PrometheusMetricsSource.query_signals()` 严格实现契约 §6，返回 `dict[str, float]`，键名必须是
registry 中的原始信号名（不带单位后缀），失败信号以“裕量为 0 的值”出现。这样任何调用方
（watchdog 自身、集成测试、未来的 scheduler 直连）都不会把缺失误判为健康。

### 3.6 紧急抢占触发路径

硬红线（与常规滞回独立，不被最小驻留卡住）：

- `ttft_p99_s >= 2 × ttft_redline` 连续 `emergency_streak=2` 个采样（30s 采样即约 60s）；
- 或 `queue_depth > 4 × redline` 连续 2 个采样且 `kv_free_ratio < 0.1`；
- 或推理 5xx 比例 > 5% 持续 5 分钟（若网关指标可得）。

触发后：

1. watchdog 立即将 `hysteresis.force_pause("emergency")`，写 `gate_state`（phase=`PAUSED_BY_SLO`）。
2. watchdog 向 Redis Stream `tidal:sched:events` 发布
   `{"type":"emergency_preemption","reason":"ttft_redline","need_slots":N,"ts":...,"nonce":...}`，
   并用 `SETEX tidal:emergency:<nonce> 600 1` 去重。
3. scheduler 的事件消费者读取后，按 `select_preemption_victims(..., emergency=True)` 选受害者，
   逐批调用 `signal_drain`；`need_slots` 由 watchdog 用“当前 headroom 缺口 × ref_cpu”估算，
   上限 `preempt_batch_max=100`，超出部分下一周期继续，防止抢占风暴。
4. 每次抢占记录 `task_events`（reason=`slo_emergency`）与审计；窗口内的预期抢占不触发
   Alertmanager 告警（告警抑制与窗口状态耦合，见 brief §5.2）。
5. 连续 10 分钟干净采样或人工解除后，清除 `emergency_hold`，恢复正常滞回；恢复必须经过
   `start_streak` 才重新准入。

若事件流不可用，watchdog 仍会写 PG `gate_state`；scheduler 的 5s 轮询发现 `phase` 与
`emergency` 标志变化后走同一路径。两条通道都以 nonce 去重，保证最多一次执行（at-least-once
加幂等 drain）。

### 3.7 配置、健康检查与可观测性

`tidal/config.py` 的 `Settings` 在契约 §8 的基础上增加（默认值全部可被 `TIDAL_` 环境变量覆盖）：

```
admission_beta=0.5  ramp_up_s=600  ref_cpu_per_agent=2.0
agent_node_count=1250  agent_cpu_budget=125000
night_cpu_quota=20000  inference_lending_limit=60000
tp8_theta_stop=0.15  start_streak=3  min_state_s=600
prometheus_url="http://prometheus:9090"  prom_query_timeout_s=3  stale_after_s=90
emergency_ttft_multiplier=2.0  emergency_streak=2  emergency_cooldown_s=300
min_runtime_s=300  preempt_batch_max=100  claim_lease_s=30
leader_key="tidal:scheduler:leader"  leader_ttl_s=15
manual_override_ttl_min=240  tp8_theta_start=0.35
aging_alpha=0.2  aging_t_ref_s=3600
```

`Settings` 必须 frozen，秘密字段（`pg_dsn`、`redis_url`、`dev_auth_secret`）不得出现在日志、
`/metrics` 或健康检查响应中。启动时校验：`0 < theta_stop < theta_start <= 1`、
`batch_max > 0`、`density_cap_per_node > 0`、`drain_lead_min >= 0`、`tz` 可加载；不合法直接
拒绝启动（fail-fast），不允许带着错误配置运行。

健康检查：`/healthz` 只返回进程存活；`/readyz` 对 scheduler 检查 PG `SELECT 1`、Redis `PING`、
K8s API 可达、`gate_state` 新鲜度（>90s 则 degraded）；对 watchdog 检查 Prometheus 可达与
最后一次成功周期时间（>90s 返回 503，触发告警）。`/metrics` 暴露：

- scheduler：`tidal_scheduler_cycle_seconds`、`tidal_scheduler_admission_batch`、
  `tidal_scheduler_queue_claimed_total`、`tidal_scheduler_launch_failures_total`、
  `tidal_scheduler_preemption_signaled_total`、`tidal_scheduler_cq_patch_total{result}`、
  `tidal_scheduler_leader_is_leader`、`tidal_queue_depth{tenant}`、`tidal_headroom`。
- watchdog：`tidal_watchdog_query_seconds{signal}`、`tidal_watchdog_signal_stale_total{signal}`、
  `tidal_headroom`、`tidal_watchdog_gate_phase{phase}`、`tidal_emergency_total{reason}`。

所有日志使用结构化 JSON，字段至少包含 `event`、`cycle_id`、`task_id`、`tenant_id`、`phase`、
`reason`、`fence`；禁止打印任务 `params` 原文（可能含敏感数据）。

## 4. PostgreSQL DDL

数据库以 PG 16 为唯一事实源；Redis 只做唤醒、领导者锁与短缓存。所有时间列用 `timestamptz`，
默认值用数据库 `now()`；应用侧不得用本地时钟写租约或窗口边界。迁移文件建议由 Spec 01b 统一
放在 `platform/migrations/versions/`，本 Spec 提供目标 schema 与索引，scheduler 侧的仓储实现
必须与迁移保持一一对应。表按“单任务一行一状态”建模，队列作为独立表存在，便于 SKIP LOCKED
只锁队列行、不锁任务正文。

```sql
-- 租户
CREATE TABLE tenants (
  id               text PRIMARY KEY,
  owner_uid        text NOT NULL,
  display_name     text NOT NULL,
  kind             text NOT NULL CHECK (kind IN ('employee', 'team')),
  namespace        text NOT NULL UNIQUE,
  max_concurrent   integer NOT NULL DEFAULT 20 CHECK (max_concurrent > 0),
  daily_cpu_hours  numeric NOT NULL DEFAULT 200.0 CHECK (daily_cpu_hours > 0),
  daily_tokens     bigint  NOT NULL DEFAULT 20000000 CHECK (daily_tokens > 0),
  weight           numeric NOT NULL DEFAULT 1.0 CHECK (weight > 0),
  created_at       timestamptz NOT NULL DEFAULT now()
);

-- 任务（契约 models.Task 的持久化形态）
CREATE TABLE tasks (
  id               text PRIMARY KEY,                       -- uuid4 hex
  tenant_id        text NOT NULL REFERENCES tenants(id),
  owner_uid        text NOT NULL,
  task_type        text NOT NULL CHECK (task_type IN ('code_dev','code_eval','review','doc','data')),
  title            varchar(200) NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
  params           jsonb NOT NULL DEFAULT '{}'::jsonb,
  priority         smallint NOT NULL DEFAULT 50 CHECK (priority BETWEEN 0 AND 100),
  deadline         timestamptz,
  idempotency_key  text,
  request_hash     text,
  state            text NOT NULL DEFAULT 'DRAFT',
  attempts         smallint NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  max_attempts     smallint NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
  checkpoint_uri   text,
  checkpoint_step  integer NOT NULL DEFAULT 0,
  result_uri       text,
  error            text,
  est_cpu          real NOT NULL DEFAULT 2.0 CHECK (est_cpu > 0),
  est_mem_gb       real NOT NULL DEFAULT 4.0 CHECK (est_mem_gb > 0),
  est_duration_s   integer NOT NULL DEFAULT 1800 CHECK (est_duration_s > 0),
  tokens_used      bigint NOT NULL DEFAULT 0 CHECK (tokens_used >= 0),
  cpu_seconds      double precision NOT NULL DEFAULT 0 CHECK (cpu_seconds >= 0),
  lease_owner      text,
  lease_epoch      bigint NOT NULL DEFAULT 0,
  lease_expires_at timestamptz,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  queued_at        timestamptz,
  started_at       timestamptz,
  finished_at      timestamptz,
  version          bigint NOT NULL DEFAULT 0
);

CREATE UNIQUE INDEX uq_tasks_idem
  ON tasks (tenant_id, idempotency_key)
  WHERE idempotency_key IS NOT NULL;

CREATE INDEX idx_tasks_tenant_state ON tasks (tenant_id, state);
CREATE INDEX idx_tasks_deadline
  ON tasks (deadline) WHERE state IN ('QUEUED','RUNNING');
CREATE INDEX idx_tasks_lease
  ON tasks (lease_expires_at) WHERE state IN ('ADMITTED','RUNNING');
CREATE INDEX idx_tasks_reconcile
  ON tasks (state, updated_at)
  WHERE state IN ('ADMITTED','RUNNING','CHECKPOINTED','PREEMPTED');

-- 队列行：与 tasks 一一对应，只在排队期间存在
CREATE TABLE queue_entries (
  id                bigserial PRIMARY KEY,
  task_id           text NOT NULL UNIQUE REFERENCES tasks(id) ON DELETE CASCADE,
  tenant_id         text NOT NULL REFERENCES tenants(id),
  priority          smallint NOT NULL,
  deadline          timestamptz,
  enqueue_seq       bigint NOT NULL,
  queued_at         timestamptz NOT NULL DEFAULT now(),
  run_after         timestamptz NOT NULL DEFAULT now(),
  est_cpu           real NOT NULL CHECK (est_cpu > 0),
  est_mem_gb        real NOT NULL CHECK (est_mem_gb > 0),
  state             text NOT NULL DEFAULT 'QUEUED'
                    CHECK (state IN ('QUEUED','CLAIMED','ADMITTED')),
  claim_owner       text,
  claim_expires_at  timestamptz
);

-- SKIP LOCKED 出队专用部分索引：只覆盖排队行，体积小、命中快
CREATE INDEX idx_queue_claim
  ON queue_entries (priority DESC, queued_at ASC, id ASC)
  WHERE state = 'QUEUED';
CREATE INDEX idx_queue_tenant_ready
  ON queue_entries (tenant_id, priority DESC, queued_at ASC)
  WHERE state = 'QUEUED';
CREATE INDEX idx_queue_claim_expiry
  ON queue_entries (claim_expires_at)
  WHERE state = 'CLAIMED';

-- 状态事件：按月经分区，relay 发布后写 published_at
CREATE TABLE task_events (
  id          bigserial,
  task_id     text NOT NULL,
  from_state  text NOT NULL,
  to_state    text NOT NULL,
  ts          timestamptz NOT NULL DEFAULT now(),
  reason      text NOT NULL DEFAULT '',
  actor       text NOT NULL,
  event_id    uuid NOT NULL DEFAULT gen_random_uuid(),
  published_at timestamptz,
  PRIMARY KEY (id, ts)
) PARTITION BY RANGE (ts);

CREATE TABLE task_events_2026_11 PARTITION OF task_events
  FOR VALUES FROM ('2026-11-01') TO ('2026-12-01');
CREATE INDEX idx_events_task ON task_events (task_id, ts);
CREATE INDEX idx_events_unpublished ON task_events (ts) WHERE published_at IS NULL;

-- 用量：append-only，按天聚合由物化视图/定时任务完成
CREATE TABLE usage_records (
  id          bigserial PRIMARY KEY,
  tenant_id   text NOT NULL,
  task_id     text NOT NULL,
  ts          timestamptz NOT NULL DEFAULT now(),
  tokens      bigint NOT NULL DEFAULT 0 CHECK (tokens >= 0),
  cpu_seconds double precision NOT NULL DEFAULT 0 CHECK (cpu_seconds >= 0),
  source      text NOT NULL DEFAULT 'runner'
);
CREATE INDEX idx_usage_tenant_day ON usage_records (tenant_id, ts);

-- 审计：哈希链追加，禁止 UPDATE/DELETE
CREATE TABLE audit_log (
  id         bigserial PRIMARY KEY,
  ts         timestamptz NOT NULL DEFAULT now(),
  tenant_id  text,
  actor      text NOT NULL,
  action     text NOT NULL,
  target     text NOT NULL DEFAULT '',
  payload    jsonb NOT NULL DEFAULT '{}'::jsonb,
  prev_hash  text NOT NULL,
  hash       text NOT NULL UNIQUE
);
CREATE INDEX idx_audit_tenant_ts ON audit_log (tenant_id, ts DESC);

-- 门禁快照：watchdog 写、scheduler/console 读（单行）
CREATE TABLE gate_state (
  id          smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  ts          timestamptz NOT NULL,
  headroom    double precision NOT NULL CHECK (headroom BETWEEN 0 AND 1),
  margins     jsonb NOT NULL,
  window_open boolean NOT NULL,
  admittable  boolean NOT NULL,
  phase       text NOT NULL,
  stale       boolean NOT NULL DEFAULT false,
  version     bigint NOT NULL DEFAULT 0,
  updated_at  timestamptz NOT NULL DEFAULT now()
);
```

分区管理：`task_events` 每月一个分区，提前创建下月分区；保留 180 天，超期 `DETACH` 后归档。
`queue_entries` 的 `enqueue_seq` 由 apiserver 用 `nextval('queue_enqueue_seq')` 或 `bigserial`
生成，必须全局单调，测试用 `1000, 1001, ...` 构造。所有仓储 SQL 使用参数绑定，禁止字符串拼接；
`exclude_tenants` 用 `text[]` 传入，空数组时仍走同一语句，避免 SQL 分支。

事务边界与隔离级别：单任务状态迁移用 `READ COMMITTED` + 条件 UPDATE（CASP）；
审计 append 用 `SERIALIZABLE` 或 `pg_advisory_xact_lock(hashtext('audit'))` 保证哈希链不断裂；
出队用默认隔离级别即可，`SKIP LOCKED` 已避免阻塞。批量派发不做“一个大事务包 500 个任务”，
而是每任务一个短事务，避免长事务持有连接与锁。

权限：应用账号只授予 `SELECT/INSERT/UPDATE`（不含 `DELETE`）于任务与队列表；审计账号只
`INSERT/SELECT`；迁移账号单独。`tasks` 与 `queue_entries` 设 `fillfactor=90`，降低高 churn 下的
页分裂；autovacuum 对该两表使用更激进的阈值（`autovacuum_vacuum_scale_factor=0.02`）。

## 5. TDD 任务分解

执行纪律：每张卡先提交**失败的测试**（RED），再写最小实现（GREEN），最后重构（IMPROVE）。
测试全部使用 `pytest` + `pytest-asyncio`；域核心测试不得 `sleep`、不得读环境变量、不得连接
任何外部服务。所有 `now` 由测试构造（`FIXED_NOW = datetime(2026, 11, 20, 21, 0, tzinfo=ZoneInfo("Asia/Shanghai"))`）。
覆盖率门槛：`tidal/` ≥95%，`services/scheduler/` ≥85%，`services/watchdog/` ≥85%，总体 ≥90%；
CI 用 `pytest --cov=tidal --cov=services.scheduler --cov=services.watchdog --cov-fail-under=90`
并单独对域核心设置 95。测试命名统一为 `test_<行为>__<条件>__<期望>`，便于定位回归。

### 5.1 域核心任务卡

**C-01 领域模型与不可变性（US-009 基础）**
- RED：`tests/unit/domain/test_models.py`
- 文件：`tidal/models.py`、`tidal/statemachine.py`（仅导入）
- Given 构造合法 Task，When `with_checkpoint("s3://x", 3, now)`，Then 返回新对象、原对象
  `checkpoint_step` 不变、`updated_at==now`；Given `with_usage(100, 2.5, now)`，Then 累加而非覆盖；
  Given 非法 title/priority/负资源，Then `ValidationError`；Given frozen 模型赋值，Then 抛异常。
- 用例：18

**C-02 状态机全边与非法迁移（US-009）**
- RED：`tests/unit/domain/test_statemachine.py`
- 文件：`tidal/statemachine.py`、`tidal/errors.py`
- Given 契约迁移表全部合法边，When `validate_transition`，Then 不抛异常；Given 全部非法组合
  （用笛卡尔积减去合法边），Then `InvalidTransition` 且消息含 from/to；Given
  `SUCCEEDED→QUEUED`，Then 拒绝；Given `FAILED→QUEUED`、`EXPIRED→QUEUED`，Then 允许；
  Given 模块导入，Then 状态齐全自检通过。
- 用例：22

**C-03 日历基础判定（US-005）**
- RED：`tests/unit/domain/test_calendar.py`
- 文件：`tidal/calendar.py`
- Given 周五 21:00，When `is_open`，Then True；Given 周六 07:59，Then True（跨午夜片段）；
  Given 周六 09:00，Then True（周末全天）；Given 周一 02:00，Then True（周日晚窗口的清晨片段）；
  Given 周一 12:00，Then False；Given naive datetime，Then `ValidationError`。
- 用例：20

**C-04 节假日/调休/下一跳变/drain（US-005）**
- RED：`tests/unit/domain/test_calendar_edges.py`
- 文件：`tidal/calendar.py`
- Given 节假日 10-01，When 任意时刻，Then 全天开放；Given 调休周六，Then 09:00 关闭、
  18:00 开放；Given 窗口内 07:40，When `drain_start`，Then 返回 07:45；Given 关闭态，
  Then `drain_start` 返回 None；Given 任意时刻，When `next_transition`，Then 结果严格大于输入
  且确实发生开/关翻转；Given 手动 FORCE_CLOSED，Then 忽略日历规则。
- 用例：18

**C-05 窗口相位状态机（US-005/006）**
- RED：`tests/unit/domain/test_window.py`
- 文件：`tidal/window.py`
- Given CLOSED 且 eligible+admittable 连续 3 周期，Then OPEN；Given OPEN 且 admittable=false
  仅 1 周期，Then 仍 OPEN（滞回）；连续 2 周期，Then PAUSED_BY_SLO；Given OPEN 且 not eligible，
  Then DRAINING；Given CLOSED 且 not eligible，Then 仍 CLOSED；Given DRAINING 且 running=0，
  Then CLOSED；Given 切换后不足最小驻留，
  Then 拒绝 OPEN↔PAUSED；Given 各相位，Then `desired_cluster_queue` 映射符合 §3.3 表。
- 用例：16

**C-06 headroom 归一化与 min 合成（US-006）**
- RED：`tests/unit/domain/test_headroom.py`
- 文件：`tidal/headroom.py`
- Given signals 各维裕量 `{0.9, 0.5, 0.2}`，Then headroom=0.2 且等于 min；
  Given 某信号超红线，Then 该裕量 0；Given `higher_better` 值为 0，Then 0；
  Given 空 signals，Then headroom=0 且不抛异常；Given 未知信号，Then 按 lower_better；
  Given 输入含 NaN/Inf，Then 该信号裕量按 0 处理且不抛异常（fail-closed，由指标记录异常）。
- 用例：18

**C-07 滞回 Hysteresis（US-006）**
- RED：`tests/unit/domain/test_hysteresis.py`
- 文件：`tidal/headroom.py`
- Given headroom 在 0.24→0.26 抖动，Then 不进入 admittable（start_streak=3）；
  Given 连续 3 次 ≥0.25，Then True；Given 连续 2 次 <0.15，Then False；
  Given window_open=False，Then 恒为 False 且重置计数；Given 重新开启，Then 必须重新满足
  start_streak；Given stop_streak 配置为 1，Then 一次跌破即暂停。
- 用例：12

**C-08 租户内 EDF + 老化分数（US-007）**
- RED：`tests/unit/domain/test_fairshare_edf.py`
- 文件：`tidal/fairshare.py`
- Given deadline 无序且有 None，Then None 排最后、deadline 升序；Given 同 deadline，
  Then priority 降序、enqueue_seq 升序；Given 等待 0s/1800s/7200s，Then aging_boost 单调
  且钳制到 1.0；Given 输入列表，Then 不修改原列表（不可变）。
- 用例：14

**C-09 加权 DRF + 老化 + 平局（US-007）**
- RED：`tests/unit/domain/test_fairshare_drf.py`
- 文件：`tidal/fairshare.py`
- Given 两租户 usage 0.2/0.4、权重相等，Then 先选 0.2 的队首；Given 权重 2:1，
  Then 高权重在份额接近时优先；Given 低份额但队首 deadline 更近，Then EDF 在 round 后接管；
  Given capacity_slots=0，Then 返回空；Given 同租户多任务，Then 选中后局部 usage 递增且
  不会一次性吃满；Given 输入为空，Then 返回空；Given 结果数量，Then ≤capacity_slots。
- 用例：18

**C-10 准入名额计算（US-007）**
- RED：`tests/unit/domain/test_queue_admission.py`
- 文件：`tidal/queue.py`
- Given headroom=0.5、capacity_slots=1000、running=100、admitted=50、beta=0.5，
  Then gap=350、batch=175；Given 密度上限 96×10 与 CPU 预算 20/2=10，Then capacity=10（取 min）；
  Given 窗口开启 5 分钟（ramp=0.5），Then batch 减半；Given gap≤0，Then 0；
  Given batch 超 batch_max，Then 截断；Given headroom<0 或 >1，Then 钳制。
- 用例：16

**C-11 回填与预留时间轴（P1，US-007 扩展）**
- RED：`tests/unit/domain/test_backfill.py`
- 文件：`tidal/queue.py`
- Given 队首大任务预留 2 小时后开始，Given 小任务 30 分钟可跑完且资源够，Then 允许回填；
  Given 小任务会跨过预留开始点，Then 拒绝；Given 预留区间资源冲突，Then 拒绝；
  Given 回填后时间轴，Then 返回新对象且原时间轴不变；Given 无候选，Then 空列表。
- 用例：12

**C-12 ETA 与队列快照（US-004）**
- RED：`tests/unit/domain/test_eta.py`
- 文件：`tidal/eta.py`
- Given position ≤ capacity，Then p50=now；Given position=capacity+100、mean=1800s、
  capacity=1000，Then 等待约 180s；Given 跨窗口，Then 返回下一窗口且 confidence=low；
  Given 关闭态/no window_end，Then 仍返回区间但 basis 标记 unknown；Given p90，Then ≥p50。
- 用例：12

**C-13 抢占受害者选择（US-010）**
- RED：`tests/unit/domain/test_preemption.py`
- 文件：`tidal/preemption.py`
- Given 两个 RUNNING 任务，一个 checkpoint_step>0、一个为 0，Then 先选有检查点的；
  Given 运行 60s（<min_runtime=300），Then 跳过；Given emergency=True，Then 可绕过；
  Given need_slots 已满足，Then 停止；Given 超过 max_batch，Then capped=True；
  Given exclude 集合，Then 不选其中任务；Given 非 RUNNING，Then 不选。
- 用例：12

**C-14 错误体系、配置与契约签名快照（跨故事）**
- RED：`tests/unit/domain/test_errors_config.py`、`test_contract_signatures.py`
- 文件：`tidal/errors.py`、`tidal/config.py`、`tidal/ports.py`
- Given 每个错误子类，Then `code` 与 HTTP 状态符合契约 §7；Given 缺失必填配置，
  Then 启动失败且错误信息不含秘密；Given 环境变量覆盖，Then 生效；Given 用
  `inspect.signature` 校验契约 §1–§8 的公开方法，Then 参数名/顺序/默认值完全一致；
  Given 新增仅关键字参数，Then 白名单显式列出。
- 用例：10

### 5.2 scheduler 服务任务卡

**S-01 Redis 领导者选举（US-007 基础设施）**
- RED：`tests/unit/scheduler/test_leader.py`
- 文件：`services/scheduler/leader.py`、`adapters/redis.py`
- Given 锁空闲，When try_acquire，Then True 且 TTL 正确；Given 他人持有，Then False；
  Given 自己持有，When renew，Then 延长 TTL；Given 锁被他人抢走，When renew，
  Then False 并降级；Given 释放后再抢，Then 成功；Given 栅栏 INCR，Then 单调递增。
- 用例：10

**S-02 窗口状态推进与发布（US-005）**
- RED：`tests/unit/scheduler/test_window_state.py`
- 文件：`services/scheduler/window_state.py`
- Given 日历版本变化，Then 构造新 calendar 且旧周期不受影响；Given eligible/admittable
  组合，Then 相位与事件正确；Given Redis 写失败，Then 不阻塞循环且指标 +1；
  Given 相位变化，Then 发布 `next_transition` 与 `drain_at`。
- 用例：12

**S-03 准入阶段（US-006/007）**
- RED：`tests/unit/scheduler/test_admission.py`
- 文件：`services/scheduler/admission.py`
- Given headroom 快照与容量，Then 产出 AdmissionPlan；Given stale 快照，Then batch=0；
  Given 租户达到并发上限，Then 进入 exclude；Given 窗口剩余不足 drain 预算，Then batch=0；
  Given 有 CPU 超时任务，Then 二次裁剪且不超卖。
- 用例：12

**S-04 派发与失败补偿（US-007/009/010）**
- RED：`tests/unit/scheduler/test_dispatch.py`
- 文件：`services/scheduler/dispatch.py`
- Given 选中任务，Then 事务内 QUEUED→ADMITTED 并写事件，事务外 launch；Given launch
  超时，Then 回滚 QUEUED、run_after 退避、attempts 不变；Given 任务已被 runner 改为 RUNNING，
  Then CAS 失败并放弃；Given attempts 达上限，Then FAILED；Given 未选中候选，Then requeue
  且保留 enqueue_seq。
- 用例：16

**S-05 Kueue 期望态与 patch（US-005/006）**
- RED：`tests/unit/scheduler/test_kueue.py`
- 文件：`services/scheduler/kueue.py`、`services/scheduler/adapters/redis.py`
- Given OPEN，Then stopPolicy=None、lendingLimit=lend；Given PAUSED_BY_SLO，
  Then Hold；Given DRAINING/CLOSED，Then HoldAndDrain 且关闭时配额归零；Given 无差异，
  Then 不发 patch；Given 409，Then 重试 3 次；Given 拿不到 CQ 锁，Then 跳过并下周期重试。
- 用例：14

**S-06 抢占执行器（US-010）**
- RED：`tests/unit/scheduler/test_preemption.py`
- 文件：`services/scheduler/preemption.py`
- Given 受害者列表，Then 逐个 signal_drain 且记录事件；Given drain 120s 未完成，
  Then cancel 并迁移 PREEMPTED；Given 收到 CHECKPOINTED 事件，Then 迁移 PREEMPTED→QUEUED
  且 run_after=下一窗口；Given 重复事件，Then 幂等；Given cancel 失败，Then 保留 RUNNING
  并下一轮重试，不重复计数。
- 用例：14

**S-07 事件消费者与去重（US-009/010）**
- RED：`tests/unit/scheduler/test_events.py`
- 文件：`services/scheduler/events.py`
- Given runner 的 RUNNING 事件，Then 任务 attempts+1；Given 重复 event_id，Then 只处理一次；
  Given 非法状态迁移事件，Then 记录并 ack，不阻塞流；Given 紧急抢占事件，Then 触发执行器；
  Given XREADGROUP 超时，Then 下周期继续。
- 用例：10

**S-08 PG 仓储与 SKIP LOCKED（US-004/007/009）**
- RED：`tests/unit/scheduler/test_pg_adapters.py`（用 fake connection/记录 SQL），
  `tests/integration/test_queue_skip_locked.py`（有 Docker 时运行）
- 文件：`services/scheduler/adapters/pg.py`、`sql.py`
- Given dequeue_batch，Then SQL 含 `FOR UPDATE SKIP LOCKED`、`run_after <= now()`、
  租户排除参数；Given 空 exclude，Then 仍使用同一 SQL；Given 两段式采样，
  Then 每个活跃租户至少一个候选且总数不超 limit；Given 并发两个消费者，
  Then 无重复领取（集成）；Given position，Then 返回 1-based 全局位次；Given depth，
  Then 返回每租户与全局；Given CAS 失败，Then 返回冲突而非抛裸异常。
- 用例：14

**S-09 主循环与健康服务（跨故事）**
- RED：`tests/unit/scheduler/test_loop.py`
- 文件：`services/scheduler/loop.py`、`main.py`、`app.py`
- Given 单阶段抛异常，Then 其它阶段仍执行且循环不退出；Given 周期耗时 7s，
  Then 下一周期不叠加 sleep；Given 非领导者，Then 不写 CQ/不派发；Given 领导权丢失，
  Then 中止剩余写操作；Given `/readyz` 依赖失败，Then 503；Given 优雅停止，
  Then 取消任务并释放锁。
- 用例：12

### 5.3 watchdog 任务卡

**W-01 Prometheus 客户端（US-015）**
- RED：`tests/unit/watchdog/test_prometheus.py`
- 文件：`services/watchdog/prometheus.py`
- Given 正常响应，Then 解析为标量/样本；Given HTTP 500、超时、status=error、空结果，
  Then 标记 stale 且不抛裸异常；Given 样本时间戳早于 90s，Then stale=True；
  Given 8 个并发查询，Then 信号量生效；Given `time` 参数，Then 等于注入的 now。
- 用例：12

**W-02 信号注册表与归约（US-015）**
- RED：`tests/unit/watchdog/test_signals.py`
- 文件：`services/watchdog/signals.py`
- Given TTFT/TPOT/队列/KV/PSI 查询，Then PromQL 含正确的指标名与 5m 窗口；
  Given 多序列结果，Then sum/max/avg 符合 spec；Given KV 已用率，Then 转为空闲率；
  Given 缺失信号，Then 填充为裕量 0 的值并列入 stale；Given 单位转换，Then 秒/比例一致。
- 用例：12

**W-03 MetricsSource 实现（US-015）**
- RED：`tests/unit/watchdog/test_metrics_source.py`
- 文件：`services/watchdog/metrics_source.py`
- Given 全信号可用，Then `query_signals` 返回契约字典；Given 部分失败，
  Then 仍返回其余信号且失败项为 0 裕量；Given Prometheus 全挂，Then 不抛异常且全部 fail-closed；
  Given 调用两次，Then 无内部可变状态泄漏。
- 用例：8

**W-04 门禁与滞回（US-006）**
- RED：`tests/unit/watchdog/test_gate.py`
- 文件：`services/watchdog/gate.py`、`publish.py`
- Given headroom=0.5、窗口开，Then admittable 经过 start_streak 后 True；
  Given 两次跌破 θ_stop，Then False；Given stale，Then False；Given TP8 池，
  Then 使用 0.35/0.15；Given 发布，Then gate_state 与 Redis 一致；Given 写失败，
  Then 指标 +1 且下周期重试。
- 用例：12

**W-05 紧急红线检测（US-006/010）**
- RED：`tests/unit/watchdog/test_emergency.py`
- 文件：`services/watchdog/emergency.py`
- Given TTFT 达 2×红线连续 2 采样，Then triggered；Given 仅 1 采样，Then 不触发；
  Given 冷却期内再次触发，Then 抑制；Given 事件发布，Then nonce 去重且 need_slots>0；
  Given 窗口内预期抢占，Then 标记 suppress_alert；Given 恢复 10 分钟，Then 清除 hold。
- 用例：10

**W-06 watchdog 主循环（US-006/015）**
- RED：`tests/unit/watchdog/test_loop.py`
- 文件：`services/watchdog/loop.py`、`main.py`、`app.py`
- Given 一次周期，Then 查询→合成→写 gate_state→检测紧急按序执行；Given 查询超时，
  Then 周期在超时预算内结束且 fail-closed；Given scheduler 的窗口状态缺失，Then window_open=False；
  Given Prometheus 90s 不可达，Then readyz=503；Given 30s 周期，Then 漂移补偿。
- 用例：10

### 5.4 测试基础设施与统计

共享假件放在 `tests/unit/domain/fakes.py`（内存仓储、FakeClock、FakeLauncher、FakeMetricsSource），
scheduler/watchdog 测试通过显式 import 复用，避免跨目录隐式依赖。建议引入 `hypothesis` 对
`calendar.is_open`（任意时区时间）、`drf_allocate`（任意权重与资源）、`normalize_margin`
（任意浮点）做性质测试，作为固定用例的补充而非替代。异步测试统一 `pytest.mark.asyncio`，
禁止真实网络；Prometheus 用 `respx` 拦截，Redis 用 `fakeredis`，PG 用 SQL 记录型 fake，
集成测试通过环境变量 `TIDAL_TEST_PG_DSN` 存在时才运行，否则 skip。

任务卡统计：域核心 14 张、scheduler 9 张、watchdog 6 张，共 **29 张**；预计测试用例
域核心 218、scheduler 114、watchdog 64，合计 **396** 条。故事到卡片映射：

| 故事 | 任务卡 |
|---|---|
| US-004 队列可见 | C-12、S-08、S-09 |
| US-005 潮汐窗口 | C-03、C-04、C-05、S-02、S-05 |
| US-006 SLO 门禁 | C-05、C-06、C-07、S-03、S-05、W-01、W-02、W-04、W-05 |
| US-007 公平调度 | C-08、C-09、C-10、C-11、S-01、S-03、S-04、S-08 |
| US-009 状态机事件 | C-01、C-02、S-04、S-07、S-08 |
| US-010 抢占恢复（调度侧） | C-13、S-04、S-06、S-07、W-05 |
| US-015 监控接入 | W-01、W-02、W-03、W-06 |

## 6. 依赖、风险与开放问题

### 6.1 对外依赖

| 依赖方 | 本 Spec 依赖的接口/行为 | 失败时的影响与处理 |
|---|---|---|
| apiserver（Spec 01b） | `POST /api/v1/tasks` 落库、幂等索引、租户/配额 CRUD、审计 append、`QueueRepo.position/depth` 只读实现 | 提交侧不可用不影响已排队任务；scheduler 只在每周期读取租户与队列，读取失败则跳过本轮准入并保持运行任务不受影响 |
| runner（Spec 02） | `JobLauncher.launch/cancel/signal_drain`；RUNNING/CHECKPOINTED/终止写回；心跳与租约续期 | launch 失败回滚 QUEUED 并退避；写回缺失由超时补偿接管；两次连续周期无法确认则告警 |
| Kueue（集群组件） | `ClusterQueue.spec.stopPolicy`、`nominalQuota`、`lendingLimit`、`resourceVersion` | patch 失败不阻塞 drain 逻辑，但持续失败触发 P1 告警；已运行 Pod 不受影响 |
| Redis | 领导锁、CQ 互斥锁、门禁/窗口/队列快照缓存、事件流 | 锁不可用则所有副本不写（安全降级为只读）；缓存不可用则读 PG 兜底；事件流不可用则 5s 轮询兜底 |
| Prometheus/Thanos/VM | `/api/v1/query` 的 SLO 信号 | 失明即 fail-closed（停止准入），绝不放宽；watchdog 与 scheduler 均需报警 |
| PG 16 | 唯一事实源、`now()`、SKIP LOCKED、分区表 | 不可用则 scheduler 不派发、不迁移状态；已运行任务由 runner 维持；`/readyz` 503 |

依赖的版本假设：Python 3.12+、SQLAlchemy 2.0 async + asyncpg、Pydantic v2、pydantic-settings、
redis-py 5.x、httpx、kubernetes_asyncio（仅 runner 与 kueue 适配器）、Kueue v1beta2（research/02）。
scheduler 的 Kueue 适配器只允许 import `kubernetes_asyncio.client.CustomObjectsApi`，其余业务代码
不直接依赖 K8s SDK，便于单测替换。

### 6.2 并发、时钟与时区陷阱

1. **应用时钟不可信**：多副本容器时钟可能漂移数十毫秒到数秒；租约、`run_after`、窗口边界一律
   使用数据库 `now()`。纯域函数必须显式接收 `now`，禁止在域核心调用 `datetime.now()`；
   lint 规则禁止 `tidal/` 下出现 `datetime.now`/`time.time`。
2. **双主**：领导锁过期与进程停顿可能造成短暂双主。所有派发有 `SKIP LOCKED` + 队列 CLAIMED
   租约 + 任务级 `lease_epoch` 三重保护；CQ patch 有独立 Redis 互斥锁；Job 创建幂等。
   不要用“进程内布尔标志”判断领导权，必须每次写操作前确认锁仍归自己。
3. **长事务**：出队事务只做 SELECT/UPDATE 队列行；K8s 调用、事件发布、对象存储操作全部在事务外。
   任何跨网络调用持锁都会把队列吞吐拖垮，并放大优先级反转。
4. **跨午夜与日期边界**：窗口判定必须同时看当天与前一天；`next_transition` 的候选边界必须
   包含 24:00；禁止用 `datetime.replace` 拼接 aware 时间。所有日期以 `ZoneInfo("Asia/Shanghai")`
   解释，存储统一 UTC。
5. **节假日表误配**：节假日/调休表是人工维护的高危输入，必须有 schema 校验（日期合法、无重复、
   调休不与节假日冲突）、版本号、变更审计与“下一周窗口预览”测试；热加载失败时保留旧版本并告警，
   不得清空表导致“全天关闭”。
6. **事件重复与乱序**：Redis Stream 是 at-least-once，runner 写回也可能重试。消费端按
   `event_id` 去重，所有状态迁移用 CAS（期望状态 + 版本/租约），乱序事件若不再满足前置状态则
   记录并丢弃，不能强行回退状态。
7. **快照缓存过期**：`tidal:window:state` 与 `tidal:queue:snapshot` 都有 TTL；读取方必须把
   “缓存缺失/过期”当作失明，而不是当作“窗口关闭”或“队列为空”。队列为空与查询失败是两回事。
8. **指标查询风暴**：watchdog 每 30s 发约 7 条 PromQL；多副本或配置错误可能放大 10 倍。必须
   单副本部署 + Redis 周期锁，查询带超时与并发上限，失败重试只在本周期内做一次。

### 6.3 风险登记

| 风险 | 概率/影响 | 缓解 |
|---|---|---|
| R-1 契约漂移（开发为了方便改签名） | 中/高 | C-14 签名快照测试；PR 必须引用契约章节；扩展只允许仅关键字可选参数 |
| R-2 窗口边界误判导致白天占用推理资源 | 低/极高 | C-03/C-04 边界用例 + 生产前用真实日历回放一个月；FORCE_CLOSED 演练 |
| R-3 scheduler 与 apiserver 各写一套 SQL 导致行为分叉 | 中/中 | SQL 常量集中在 `scheduler/sql.py`，01b 复用；集成测试跑同一组用例 |
| R-4 大任务长期饥饿 | 中/中 | 老化 α=0.2、预留时间轴、P1 回填；监控“队首等待 > 2 个窗口”的租户 |
| R-5 抢占风暴（红线时一次杀太多） | 中/高 | `preempt_batch_max=100`、冷却 300s、分批下发、先 checkpoint 后无 checkpoint |
| R-6 检查点未建立就被抢占 | 中/中 | 最小保护期 300s；紧急路径优先选有检查点的任务；对无检查点长任务告警而非直接杀 |
| R-7 Prometheus 查询延迟拖垮 30s 周期 | 中/中 | 3s 单查询超时、并发 8、总预算 10s；超时 fail-closed，不等待 |
| R-8 Kueue patch 与人工变更冲突 | 中/低 | 单写者 + resourceVersion test + 重试；人工变更需走平台 API 并审计 |
| R-9 PG 队列表膨胀 | 中/中 | 只保留 QUEUED/CLAIMED 行；ADMITTED 后删除队列行；分区与激进 autovacuum |
| R-10 TP8 与 default 池阈值混用 | 低/高 | 独立 Hysteresis 实例；池路由由 runner 的 nodeSelector 决定；快照携带 pool_thresholds |
| R-11 非检查点任务（契约无 ck 字段） | 低/中 | P0 假设全部任务支持检查点（brief §5.4 强制）；若未来引入需扩展契约并记 QUESTIONS |
| R-12 跨窗口 ETA 给出误导性时间 | 中/低 | ETA 返回区间与 confidence；跨窗口只显示“下一窗口”，不显示具体时刻 |

开放问题（需在实现前归档到 `plans/QUESTIONS.md`）：Q-A 回填是否进入 P0（本 Spec 按 P1 基础版）；
Q-B TP8 池的识别信号由 runner 节点标签提供还是由任务声明；Q-C 非检查点任务的契约扩展；
Q-D 事件流选 Redis Stream 还是 PG outbox relay 作为主通道（本 Spec 双通道，PG 为事实源）。

## 7. 验收标准与完成定义

功能验收（与故事对齐）：

- US-004：提交后 10s 内可在队列视图看到全局位次、租户深度与 ETA 区间；跨窗口时显示下一窗口；
  缓存失效时回退 PG 且响应标记来源。
- US-005：给定任意时间，`is_open` 与真实日历一致；窗口关闭前 15 分钟进入 DRAINING；
  FORCE_OPEN/FORCE_CLOSED 在 5s 内生效并审计。
- US-006：headroom 取 min 而非平均；连续 2 周期低于 θ_stop 暂停，连续 3 周期高于 θ_start 恢复；
  信号失明时停止准入；TP8 池使用 0.35/0.15。
- US-007：两租户竞争时份额收敛；老化保证队首等待不超过 2 个窗口；单轮准入不超过
  `batch_max`，且同一租户不会被一轮放空。
- US-009：所有合法迁移有事件、所有非法迁移被拒绝；事件至少一次投递且消费幂等；审计哈希链连续。
- US-010（调度侧）：窗口收尾时运行任务收到 drain；120s 未退出则 cancel 并 PREEMPTED；
  检查点任务在新窗口从断点恢复；重复事件不产生重复排队。
- US-015：watchdog 30s 周期稳定运行；PromQL 覆盖 TTFT/TPOT/队列/KV/PSI；单信号失败不影响其它信号；
  Prometheus 不可达时 `/readyz` 503 且门禁 fail-closed。

工程完成定义：

1. 29 张任务卡全部先有失败测试、后有实现；域核心覆盖率 ≥95%，服务 ≥85%，总体 ≥90%。
2. `ruff`、`mypy --strict`（域核心）、`pytest` 全绿；无 `datetime.now()` 泄漏到域核心。
3. 所有新增配置进入 `Settings`，无魔法数字；秘密不出现在日志与指标。
4. `/healthz` `/readyz` `/metrics` 可用；scheduler 与 watchdog 的指标在本地 compose 栈可见。
5. 至少一组集成测试验证 SKIP LOCKED 并发不重复领取（有 Docker 时运行，无 Docker skip）。
6. 文档化扩展项（仅关键字参数、`ResourceUsage`、`WindowPhase`、`GateStateStore`、
   `ClusterCapacitySource`）并登记在契约签名快照测试中。
7. 与 runner/apiserver 的接口以 Protocol 为准，联调前用 fake 完成单元级闭环；联调后补充
   一条端到端路径：提交→排队→准入→launch→RUNNING→窗口关闭→CHECKPOINTED→下一窗口恢复。

## 8. 附：一个完整周期的时序

```
18:00:00  scheduler: 预热点已把 nominal 拉起，stopPolicy=None；ramp 从 0 开始
          -> phase OPEN, desired CQ {stopPolicy: None, nominal: 20000, lend: 60000}
20:02:00  admission: headroom .48 * capacity 30000 = 14400 target, gap 12000,
          ramp=0.2, batch = min(0.5*12000*0.2, 500) = 500
          -> dequeue 1000 candidates, EDF per tenant, DRF selects 500, requeue 500
          -> 500 个短事务 QUEUED->ADMITTED，事务外 launch（runner get-or-create）
20:02:05  runner 写回 RUNNING（attempts+1），scheduler 事件消费者更新快照
21:00:00  watchdog 采样：TTFT p99 1.2s（红线 1.5），KV free .18，PSI .06
          -> margins {ttft .2, kv .36, psi .4} -> headroom .2
          -> hydrate + hysteresis：仍 admittable（未连续 2 周期 < .2）
21:00:30  TTFT p99 1.9s（>=2*红线? 否，但 < θ_stop 连续 1 次）
21:01:00  连续 2 次 < θ_stop -> phase PAUSED_BY_SLO，stopPolicy Hold
          -> scheduler 停止准入，运行任务保留
21:30:00  headroom 回到 .42 连续 3 周期 -> OPEN，恢复准入（斜坡从当前档位继续）
07:45:00  calendar drain_start -> phase DRAINING，stopPolicy HoldAndDrain
          -> scheduler 对预计超时的运行任务调用 signal_drain
07:47:00  任务 checkpoint 后退出 75，runner 写 CHECKPOINTED，scheduler 转 PREEMPTED->QUEUED
          -> queue run_after = next window start（18:00）
08:00:00  phase CLOSED，agent nominalQuota 0，inference lendingLimit 0
18:00:00  下一窗口，run_after 到期，任务从检查点恢复
```

该时序同时是压测场景 A/B/C 的验收脚本：窗口开关次数、抢占次数、跨窗口恢复成功率、
重复副作用为零，均应可在本地 compose 栈复现。真实集群联调时，把 fake 的 `JobLauncher`
替换为 runner 的 HTTP/K8s 实现，域核心与调度循环代码不需要任何修改。