# TidalAgent 控制台（Console）开发 Spec

> 版本：v1.0 ｜ 日期：2026-11-22 ｜ 状态：待评审
> 上游依据：`plans/specs/00-architecture-brief.md`、`plans/specs/01a-domain-contract.md`（下称「契约」）、
> `plans/usecases/business-roles.md` §4、`plans/usecases/personas-and-tech-roles.md` §7。
> 文件边界：本 Spec 只负责仓库根目录 `console/**`。控制面接口、静态托管与部署清单分别由 apiserver Spec 与 Spec 06 负责，
> 本文涉及跨模块的部分一律标注「契约缺口」并给出前端降级方案，避免并行开发时互相等待。

## 1. 目标、范围与验收口径

控制台是 TidalAgent 唯一面向人的入口，承担四件事：让员工用企业身份安全登录、用最低门槛提交任务、
让任务的全生命周期（排队、执行、抢占、恢复、产物）可被理解、让平台的潮汐运行状态可被信任。
本期覆盖四个平台故事：US-001 登录、US-002 表单提交、US-016 任务列表/详情/日志/产物、US-017 潮汐大盘。
管理员页（租户、配额、审计）作为 US-001 角色体系与契约 §9 管理端点的最小可视化，纳入本期但只做只读与配额编辑，
不做租户生命周期编排。

明确的非目标：不做移动端原生应用（P1 走 IM Webhook）、不做模板市场与审批流（P1/P2）、不做产物在线协作编辑、
不做计费结算（Q-014 仅 showback）。控制台不实现任何业务规则判定：窗口是否开、任务能否准入、配额是否足够，
一律以服务端返回为准，前端只做展示与输入校验，**绝不复制域核心的调度算法**。

验收口径：`npm run typecheck`、`npm run test`（覆盖率行/函数/分支均 ≥80%）、`npm run build` 三绿；
四个故事的关键路径可用 MSW 完整走通；首屏在 4G 网络下 LCP < 2.5s；所有页面键盘可达、表单错误可被读屏播报。

设计原则：

1. **契约镜像不做字段转换**。线上字段沿用契约的 snake_case，TS 类型是对 Pydantic 模型的逐字段镜像，
   避免 camelCase 转换层带来的双份真相与漏字段。
2. **信封是唯一出口**。所有响应都经过 `{success,data,error,meta}` 解包，组件层拿到的永远是业务数据或 `ApiError`，
   不允许任何组件直接碰 `fetch`。
3. **服务器是真相**。列表、详情、大盘都是服务端状态，用 TanStack Query 缓存与轮询；Context 只保存会话与 UI 偏好。
4. **零代码优先**。职能岗只看到「选模板 → 传文件 → 填 3–5 个业务字段 → 提交」；技术岗的高级参数折叠在模板之后。
5. **中文默认**。界面文案、日期、数字、状态标签默认简体中文，i18n 结构保留英文扩展位。

## 2. 技术栈、工程约定与目录

| 关注点 | 选型 | 说明 |
|---|---|---|
| 框架 | React 18 + TypeScript 5（strict） | 函数组件 + hooks，禁用 class 组件 |
| 构建 | Vite 5 | 路由级懒加载，产物 `console/dist` |
| 组件库 | Ant Design 5 | 通过 `ConfigProvider` 注入 `zhCN` 与主题 token |
| 服务端状态 | TanStack Query v5 | 轮询、缓存、失效、错误重试策略统一在此层 |
| 路由 | React Router 6（data router） | `createBrowserRouter`，守卫在路由层 |
| 图表 | `@ant-design/plots` | Gauge/DualAxes/Bar，按需引入控制包体 |
| 日期 | dayjs（zh-cn） | 所有时间以 ISO 8601 字符串传输，展示按 `Asia/Shanghai` |
| 校验 | AntD Form + Ajv 2020-12 | 模板参数 schema 驱动，Ajv 只校验参数子树 |
| Mock | MSW 2 | 开发态浏览器 mock 与 vitest node mock 共用 handlers |
| 测试 | vitest + @testing-library/react + jsdom | 行为优先，禁用实现细节断言 |
| 质量 | ESLint + Prettier + tsc --noEmit | CI 必跑 |

环境变量只有三个，且都允许缺省：`VITE_API_BASE`（默认 `/api/v1`）、`VITE_DATA_MODE`（`live|mock`，默认 `live`）、
`VITE_USE_MOCK_DELAY`（mock 延迟毫秒）。生产环境不使用运行时配置注入，见 §12 的同源反代方案。

```
console/
├── package.json  vite.config.ts  tsconfig.json  index.html
├── src/
│   ├── main.tsx  App.tsx  router.tsx
│   ├── api/        client.ts types.ts auth.ts tasks.ts tidal.ts templates.ts admin.ts queryKeys.ts
│   ├── auth/       AuthContext.tsx tokenStore.ts RequireRole.tsx useAuth.ts
│   ├── hooks/      useTasks.ts useTask.ts useTidalStatus.ts useTaskLogs.ts useTemplates.ts
│   ├── components/ layout/ common/ tasks/ form/ dashboard/ admin/
│   ├── pages/      LoginPage.tsx TasksPage.tsx TaskNewPage.tsx TaskDetailPage.tsx DashboardPage.tsx AdminPage.tsx
│   ├── mocks/      browser.ts server.ts handlers.ts fixtures.ts
│   ├── i18n/       zh-CN.ts index.ts
│   └── utils/      idempotency.ts datetime.ts format.ts notify.ts
└── tests/          setup.ts  renderWithProviders.tsx
```

命名约定：组件/页面用 PascalCase 文件，hooks 用 `useXxx.ts`，纯函数用 camelCase；一个组件一个文件，
单文件 ≤400 行为宜、800 行硬上限；所有 props 必须显式 interface，禁止 `any` 与 `as unknown as` 逃逸。

## 3. 页面树与路由

| 路由 | 页面 | 访问控制 | 数据依赖 | 懒加载 |
|---|---|---|---|---|
| `/login` | 登录页 | 公开 | `POST /auth/dev-login` 或 OIDC 跳转 | 否 |
| `/` | 重定向到 `/tasks` | 需登录 | — | — |
| `/tasks` | 任务列表（筛选+分页） | 需登录 | `GET /tasks` | 是 |
| `/tasks/new` | 新建任务（四步向导） | 需登录 | `GET /templates` | 是 |
| `/tasks/:id` | 任务详情（时间线+日志+产物） | 需登录且任务属本租户 | `GET /tasks/:id` 等 | 是 |
| `/dashboard` | 潮汐大盘 | 需登录 | `GET /tidal/status` 等 | 是 |
| `/admin` | 管理首页（重定向 `/admin/tenants`） | `tenant-admin` 或 `platform-admin` | — | 是 |
| `/admin/tenants` | 租户列表与配额编辑 | `platform-admin`（租户配额允许 `tenant-admin` 只读） | `GET /tenants` | 是 |
| `/admin/audit` | 审计日志 | `platform-admin` / `auditor` | `GET /audit` | 是 |
| `*` | 404 | — | — | 否 |

路由用 data router 声明，守卫以 `element` 包装而非在每个页面里写判断，保证「未登录」与「无权限」是两种不同结果：
未登录跳 `/login?returnTo=<encoded>`，已登录但角色不足渲染 403 页面（不跳登录，避免用户误以为掉线）。

```tsx
// src/router.tsx
const router = createBrowserRouter([
  { path: '/login', element: <LoginPage /> },
  {
    element: <RequireAuth><AppLayout /></RequireAuth>,
    children: [
      { index: true, element: <Navigate to="/tasks" replace /> },
      { path: 'tasks', element: <Suspense fallback={<PageSkeleton />}><TasksPage /></Suspense> },
      { path: 'tasks/new', element: <Suspense fallback={<PageSkeleton />}><TaskNewPage /></Suspense> },
      { path: 'tasks/:id', element: <Suspense fallback={<PageSkeleton />}><TaskDetailPage /></Suspense> },
      { path: 'dashboard', element: <Suspense fallback={<PageSkeleton />}><DashboardPage /></Suspense> },
      {
        path: 'admin',
        element: <RequireRole roles={['tenant-admin', 'platform-admin']}><AdminPage /></RequireRole>,
        children: [
          { index: true, element: <Navigate to="tenants" replace /> },
          { path: 'tenants', element: <TenantAdminPage /> },
          { path: 'audit', element: <RequireRole roles={['platform-admin', 'auditor']}><AuditPage /></RequireRole> },
        ],
      },
    ],
  },
  { path: '*', element: <NotFoundPage /> },
]);
```

登录流程（US-001）：生产走 OIDC Authorization Code + PKCE，由 apiserver 回调后下发平台 JWT；
开发态走 `POST /auth/dev-login`，请求体 `{username}`，返回 `{access_token, refresh_token, expires_in, user}`。
登录成功后只允许跳回 `returnTo` 且必须是站内相对路径，防开放重定向。JWT 的 claims 只读用于 UI 展示与角色守卫，
签名校验永远在服务端。

## 4. 类型镜像（与契约逐字段对齐）

`src/api/types.ts` 是前端与契约之间唯一的映射点。日期一律用 ISO 字符串，枚举一律用字符串联合类型，
字段名保持 snake_case，宁可与后端同丑陋也不引入转换层。

```ts
export type TaskType = 'code_dev' | 'code_eval' | 'review' | 'doc' | 'data';

export type TaskState =
  | 'DRAFT' | 'QUEUED' | 'ADMITTED' | 'RUNNING' | 'CHECKPOINTED' | 'PREEMPTED'
  | 'SUCCEEDED' | 'FAILED' | 'CANCELLED' | 'EXPIRED';

export const TERMINAL_STATES: ReadonlySet<TaskState> =
  new Set(['SUCCEEDED', 'FAILED', 'CANCELLED', 'EXPIRED']);

export interface Task {
  id: string;
  tenant_id: string;
  owner_uid: string;
  task_type: TaskType;
  title: string;
  params: Record<string, unknown>;
  priority: number;
  deadline: string | null;
  idempotency_key: string | null;
  state: TaskState;
  attempts: number;
  max_attempts: number;
  checkpoint_uri: string | null;
  checkpoint_step: number;
  result_uri: string | null;
  error: string | null;
  est_cpu: number;
  est_mem_gb: number;
  est_duration_s: number;
  tokens_used: number;
  cpu_seconds: number;
  created_at: string;
  updated_at: string;
  queued_at: string | null;
  started_at: string | null;
  finished_at: string | null;
}

export interface TaskEvent {
  task_id: string;
  from_state: TaskState;
  to_state: TaskState;
  ts: string;
  reason: string;
  actor: string;
}

export interface TaskCreate {
  task_type: TaskType;
  title: string;
  params: Record<string, unknown>;
  priority: number;
  deadline: string | null;
  template_id?: string;
}

export interface TenantQuota {
  max_concurrent: number;
  daily_cpu_hours: number;
  daily_tokens: number;
  weight: number;
}

export interface Tenant {
  id: string;
  owner_uid: string;
  display_name: string;
  kind: 'employee' | 'team';
  namespace: string;
  quota: TenantQuota;
  created_at: string;
}

export interface HeadroomSnapshot {
  ts: string;
  margins: Record<string, number>;
  headroom: number;
  window_open: boolean;
  admittable: boolean;
  pool_thresholds: Record<string, number>;
}

export interface UsageRecord {
  tenant_id: string;
  task_id: string;
  ts: string;
  tokens: number;
  cpu_seconds: number;
}
```

信封与分页也在此定义，所有 API 函数返回已解包的值：

```ts
export interface ApiErrorPayload { code: string; message: string; }
export interface PageMeta { total: number; page: number; limit: number; }
export interface ApiEnvelope<T> {
  success: boolean;
  data: T | null;
  error: ApiErrorPayload | null;
  meta: PageMeta | null;
}
export interface Page<T> { items: T[]; meta: PageMeta; }
```

控制台需要的扩展类型（模板、日志、产物、窗口、吞吐）不属于域核心，集中放在 `types.ts` 下半区并标注
「console extension，待 apiserver Spec 冻结」：`Template`、`TemplateParamSchema`、`Artifact`、`TaskLogChunk`、
`WindowState`、`QueueSummary`、`ThroughputPoint`、`TenantUsageRow`、`AuditEntry`。扩展类型只做展示，
不得反向污染 `Task` 等契约镜像。

状态元数据集中在一处，禁止在组件里散落 switch：

```ts
export interface StateMeta { label: string; color: string; terminal: boolean; order: number; hint: string; }
export const STATE_META: Record<TaskState, StateMeta> = {
  DRAFT: { label: '草稿', color: 'default', terminal: false, order: 0, hint: '尚未提交入队' },
  QUEUED: { label: '排队中', color: 'gold', terminal: false, order: 1, hint: '等待潮汐窗口与准入' },
  ADMITTED: { label: '已准入', color: 'blue', terminal: false, order: 2, hint: '已获得调度名额' },
  RUNNING: { label: '运行中', color: 'processing', terminal: false, order: 3, hint: '正在执行，按步骤检查点' },
  CHECKPOINTED: { label: '已检查点', color: 'cyan', terminal: false, order: 4, hint: '状态已快照，可安全恢复' },
  PREEMPTED: { label: '被抢占', color: 'volcano', terminal: false, order: 5, hint: '为推理让路，将重新排队' },
  SUCCEEDED: { label: '成功', color: 'success', terminal: true, order: 6, hint: '产物已就绪' },
  FAILED: { label: '失败', color: 'error', terminal: true, order: 7, hint: '可查看日志并手动重试' },
  CANCELLED: { label: '已取消', color: 'default', terminal: true, order: 8, hint: '由用户或管理员取消' },
  EXPIRED: { label: '已过期', color: 'warning', terminal: true, order: 9, hint: '超过截止时间，可延期重排' },
};
```

## 5. 组件分解与 Props 契约

组件按「布局 / 通用 / 任务 / 表单 / 大盘 / 管理」分目录，每个文件只解决一个问题。下列为全部需要新建的组件文件，
Props 必须原样落地，跨组件复用的类型从 `api/types.ts` 导入，不在组件内重复定义。

### 5.1 布局与通用组件

`components/layout/AppLayout.tsx`：左侧导航（任务、新建、大盘、管理）、顶栏（租户名、角色、退出）、内容区与面包屑。
Props 无外部入参，数据来自 `useAuth()`。`SideNav` 依据角色过滤菜单，`TopBar` 展示 `display_name` 与角色中文名。

```ts
// components/layout/AppLayout.tsx / SideNav.tsx / TopBar.tsx
export interface SideNavProps { collapsed: boolean; onCollapse: (v: boolean) => void; }
export interface TopBarProps { user: SessionUser; onLogout: () => void; }
```

`components/common/StateTag.tsx`、`EmptyState.tsx`、`PageSkeleton.tsx`、`ErrorBoundary.tsx`、`RelativeTime.tsx`、
`ConfirmButton.tsx`（二次确认）。

```ts
export interface StateTagProps { state: TaskState; showHint?: boolean; }
export interface EmptyStateProps { title: string; description?: string; action?: React.ReactNode; }
export interface RelativeTimeProps { value: string | null; fallback?: string; updateIntervalMs?: number; }
export interface ConfirmButtonProps {
  children: React.ReactNode;
  title: string;
  description?: string;
  danger?: boolean;
  onConfirm: () => void | Promise<void>;
}
```

`ErrorBoundary` 是类组件（React 限制），捕获渲染异常后展示「页面出错 + 请求 ID + 重试」，并上报 `web-vitals`/Sentry 适配点。

### 5.2 任务列表与详情

`components/tasks/TaskFilters.tsx`、`TaskTable.tsx`、`TaskStateTimeline.tsx`、`TaskLogViewer.tsx`、
`TaskArtifactList.tsx`、`TaskQueuePosition.tsx`、`TaskSummaryCard.tsx`。

```ts
export interface TaskFiltersValue { state?: TaskState; task_type?: TaskType; q?: string; }
export interface TaskFiltersProps {
  value: TaskFiltersValue;
  onChange: (next: TaskFiltersValue) => void;
  disabled?: boolean;
}

export interface TaskTableProps {
  tasks: Task[];
  loading?: boolean;
  meta: PageMeta | null;
  page: number;
  pageSize: number;
  onPageChange: (page: number, pageSize: number) => void;
  onRowClick: (task: Task) => void;
  onCancel?: (task: Task) => void;
}

export interface TaskSummaryCardProps { task: Task; onCancel: () => void; cancelling?: boolean; }

export interface TaskStateTimelineProps {
  events: TaskEvent[];
  currentState: TaskState;
  attempts: number;
  maxAttempts: number;
  loading?: boolean;
}

export interface TaskLogViewerProps {
  taskId: string;
  active: boolean;        // 任务非终态时为 true，驱动轮询
  tail?: number;          // 默认 5000 行
  height?: number;        // 默认 420
}

export interface Artifact {
  name: string;
  path: string;
  kind: 'file' | 'directory';
  size: number;
  sha256: string;
}

export interface TaskArtifactListProps {
  taskId: string;
  artifacts: Artifact[];
  loading?: boolean;
  onDownload: (artifact: Artifact) => void;
}

export interface TaskQueuePositionProps { taskId: string; enabled: boolean; }
```

时间线渲染规则（US-016 的核心可读性）：事件按 `ts` 升序；`RUNNING→CHECKPOINTED→PREEMPTED→QUEUED` 必须表现为
「同一任务的循环回路」而不是线性新增，用 AntD Timeline 的 `color` 与自定义 `dot` 区分，并在回路起点显示
「第 N 次尝试」；当前状态节点高亮且显示相对时间；`reason` 与 `actor` 以次要文本展示，`system:*` 显示为
「系统调度」而非原始英文。空事件时展示「已提交，等待进入队列」而不是空白。

日志查看器：分块拉取尾部日志，超过阈值显示「已截断，仅显示最近 5000 行」并给出下载完整日志入口；
运行中每 3s 轮询，终态后停止；新日志到达时若用户未手动上滚则自动滚到底部，用户上滚后暂停自动滚动并提示
「有 N 条新日志」；日志中的 ANSI 颜色做白名单渲染，其余按纯文本转义，防止日志内容注入。

产物列表：读取 manifest 后按 `artifacts[]` 展示名称、类型、大小、sha256；下载走短时签名 URL，点击后先
`HEAD` 校验再跳转；manifest 缺失时降级为「产物索引不可用，请稍后重试」，不伪造文件列表。

### 5.3 表单组件

`components/form/TaskWizard.tsx`、`StepTaskType.tsx`、`StepTemplate.tsx`、`StepParams.tsx`、`StepSchedule.tsx`、
`ParamFormRenderer.tsx`、`fields/FileField.tsx`、`fields/JsonFallbackField.tsx`。

```ts
export interface TaskWizardProps {
  templates: Template[];
  initialTaskType?: TaskType;
  submitting: boolean;
  onSubmit: (payload: TaskCreate, idempotencyKey: string) => Promise<Task>;
}

export interface StepTaskTypeProps { value?: TaskType; onChange: (t: TaskType) => void; }

export interface StepTemplateProps {
  templates: Template[];
  taskType: TaskType;
  value?: string;            // template_id
  onChange: (t: Template) => void;
}

export interface StepParamsProps {
  template: Template;
  form: FormInstance;
  onBack: () => void;
  onNext: () => Promise<void>;
}

export interface ParamFormRendererProps {
  schema: TemplateParamSchema;
  namePrefix?: string;       // 默认 'params'
  disabled?: boolean;
  onSchemaError?: (errors: string[]) => void;
}
```

具体表单行为见 §9。

### 5.4 潮汐大盘组件

`components/dashboard/WindowStatusCard.tsx`、`HeadroomGauge.tsx`、`MarginBars.tsx`、`QueueSummaryCards.tsx`、
`ThroughputChart.tsx`、`TenantUsageTop.tsx`。

```ts
export interface WindowState {
  open: boolean;
  state: 'OPEN' | 'CLOSED' | 'DRAINING';
  override: 'auto' | 'force_open' | 'force_closed';
  next_transition: string;
  drain_start: string | null;
  server_time: string;
}
export interface WindowStatusCardProps { window: WindowState; loading?: boolean; }

export interface HeadroomGaugeProps { snapshot: HeadroomSnapshot; activePool?: 'default' | 'tp8'; }
export interface MarginBarsProps { margins: Record<string, number>; thresholds: Record<string, number>; }

export interface QueueSummary { queued: number; running: number; admitted_today: number; completed_today: number; }
export interface QueueSummaryCardsProps { summary: QueueSummary; loading?: boolean; }

export interface ThroughputPoint { ts: string; queued: number; running: number; completed: number; }
export interface ThroughputChartProps {
  data: ThroughputPoint[];
  loading?: boolean;
  window: '1h' | '6h' | '24h';
  onWindowChange: (w: '1h' | '6h' | '24h') => void;
}

export interface TenantUsageRow {
  tenant_id: string; display_name: string; tasks: number; cpu_hours: number; tokens: number;
}
export interface TenantUsageTopProps {
  rows: TenantUsageRow[];
  metric: 'cpu_hours' | 'tokens';
  onMetricChange: (m: 'cpu_hours' | 'tokens') => void;
  loading?: boolean;
}
```

### 5.5 管理页组件

`components/admin/TenantTable.tsx`、`QuotaEditor.tsx`、`AuditTable.tsx`。

```ts
export interface TenantTableProps {
  tenants: Tenant[]; total: number; page: number; pageSize: number;
  onPageChange: (page: number, pageSize: number) => void;
  onEditQuota: (tenant: Tenant) => void;
  canEdit: boolean;
}
export interface QuotaEditorProps {
  tenant: Tenant | null; open: boolean; submitting?: boolean;
  onCancel: () => void; onSubmit: (quota: TenantQuota) => Promise<void>;
}
export interface AuditEntry {
  id: string; tenant_id: string; actor_uid: string; action: string;
  target: string; ts: string; hash: string; prev_hash: string;
}
export interface AuditTableProps {
  entries: AuditEntry[]; total: number; page: number; pageSize: number;
  onPageChange: (page: number, pageSize: number) => void;
}
```

## 6. API 客户端层

### 6.1 统一 fetch 封装

`src/api/client.ts` 负责四件事：拼 base URL、注入 Bearer、解包信封、把错误归一成 `ApiError`。组件层永远不
直接调用 `fetch`。错误 toast 通过注入的 `notify` 触发（在 `App` 内用 AntD `App.useApp()` 绑定，避免静态方法
脱离主题上下文）；401 不发业务 toast，而是发出全局事件由认证层处理。

```ts
export class ApiError extends Error {
  constructor(
    public readonly code: string,
    message: string,
    public readonly status: number,
    public readonly requestId?: string,
  ) { super(message); this.name = 'ApiError'; }
}

const API_BASE = import.meta.env.VITE_API_BASE ?? '/api/v1';
const unauthorized = new EventTarget();
export const onUnauthorized = (fn: () => void) => {
  const h = () => fn();
  unauthorized.addEventListener('unauthorized', h);
  return () => unauthorized.removeEventListener('unauthorized', h);
};

export async function requestEnvelope<T>(path: string, init: RequestInit = {}): Promise<ApiEnvelope<T>> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 15_000);
  try {
    const res = await fetch(`${API_BASE}${path}`, {
      ...init,
      signal: controller.signal,
      headers: {
        'Content-Type': 'application/json',
        ...(tokenStore.accessToken ? { Authorization: `Bearer ${tokenStore.accessToken}` } : {}),
        ...init.headers,
      },
    });
    if (res.status === 401) {
      unauthorized.dispatchEvent(new Event('unauthorized'));
      throw new ApiError('AuthError', '登录已过期，请重新登录', 401);
    }
    const body = (await res.json()) as ApiEnvelope<T>;
    if (!res.ok || !body.success || body.error) {
      const err = body.error ?? { code: `HTTP_${res.status}`, message: '请求失败' };
      throw new ApiError(err.code, err.message, res.status, res.headers.get('X-Request-Id') ?? undefined);
    }
    return body;
  } finally {
    clearTimeout(timer);
  }
}

export async function apiGet<T>(path: string): Promise<T> {
  const body = await requestEnvelope<T>(path);
  return body.data as T;
}

export async function getPage<T>(path: string, query: Record<string, unknown>): Promise<Page<T>> {
  const qs = new URLSearchParams();
  Object.entries(query).forEach(([k, v]) => {
    if (v !== undefined && v !== null && v !== '') qs.set(k, String(v));
  });
  const body = await requestEnvelope<T[]>(`${path}?${qs.toString()}`);
  return { items: body.data ?? [], meta: body.meta ?? { total: 0, page: 1, limit: 20 } };
}
```

错误映射表（统一在 `utils/notify.ts` 与调用处处理）：

| 状态/错误码 | 展示策略 | 额外动作 |
|---|---|---|
| 400 `ValidationError` | 字段级错误回填表单，同时 toast 摘要 | 不重试 |
| 401 `AuthError` | 不 toast，清理会话并发 `unauthorized` | 跳登录并带 returnTo |
| 403 `ForbiddenError` | 页面级 403 或操作按钮 toast | 不重试 |
| 404 `NotFound` | 详情页展示「任务不存在或无权访问」 | 提供返回列表 |
| 409 `Conflict` / `InvalidTransition` | toast 说明当前状态不允许该操作 | 刷新详情 |
| 409（提交幂等冲突） | 提示「已存在相同任务」并跳转既有任务 | 见 §9 幂等节 |
| 429 `QuotaExceeded` | toast + 展示配额与预计可执行时间 | 保留表单内容 |
| 502 `UpstreamError` | toast「上游暂时不可用」+ 重试按钮 | 有限重试 |
| 网络中断/超时 | 全局离线提示条 | 恢复后自动重取 |

重试策略由 Query 层统一：GET 对 5xx/网络错误最多重试 2 次（指数退避 1s/2s），4xx 一律不重试；
mutation 从不自动重试，避免重复取消或重复提交。

### 6.2 Query Keys 规范

```ts
// src/api/queryKeys.ts
export const queryKeys = {
  me: ['me'] as const,
  tasks: {
    all: ['tasks'] as const,
    list: (f: TaskFiltersValue & { page: number; pageSize: number }) => ['tasks', 'list', f] as const,
    detail: (id: string) => ['tasks', 'detail', id] as const,
    events: (id: string) => ['tasks', 'events', id] as const,
    logs: (id: string, tail: number) => ['tasks', 'logs', id, tail] as const,
    artifacts: (id: string) => ['tasks', 'artifacts', id] as const,
    position: (id: string) => ['tasks', 'position', id] as const,
  },
  templates: { list: (t?: TaskType) => ['templates', t ?? 'all'] as const },
  tidal: {
    status: ['tidal', 'status'] as const,
    metrics: (w: '1h' | '6h' | '24h') => ['tidal', 'metrics', w] as const,
    usageTop: (metric: string) => ['tidal', 'usage-top', metric] as const,
  },
  admin: {
    tenants: (page: number) => ['admin', 'tenants', page] as const,
    audit: (page: number) => ['admin', 'audit', page] as const,
  },
} as const;
```

所有 key 从叶子到根可被 `invalidateQueries` 前缀匹配：取消任务后失效 `queryKeys.tasks.all`；
提交成功后失效列表并预取详情。

### 6.3 轮询策略

| 资源 | 间隔 | 停止条件 | 说明 |
|---|---|---|---|
| 任务详情 | 5s | 进入终态 | 仅非终态轮询，终态后改为手动刷新 |
| 任务事件 | 5s | 进入终态 | 与详情共用节拍，可合并为一次复合查询 |
| 队列位置 | 10s | 离开 QUEUED/ADMITTED | 排队中才有意义 |
| 日志尾部 | 3s | 任务终态或用户暂停 | 页面隐藏时暂停 |
| 潮汐大盘 | 10s | 永不自动停 | 页面隐藏时暂停，恢复可见立即刷新 |
| 任务列表 | 15s | 页面隐藏 | 仅第一页自动刷新，避免干扰分页阅读 |

实现统一用 `refetchInterval` 回调，便于读取最新数据决定是否继续：

```ts
export function useTask(id: string) {
  return useQuery({
    queryKey: queryKeys.tasks.detail(id),
    queryFn: () => api.tasks.get(id),
    refetchInterval: (q) => {
      const task = q.state.data;
      return task && !TERMINAL_STATES.has(task.state) ? 5_000 : false;
    },
    refetchIntervalInBackground: false,
    staleTime: 2_000,
    retry: (count, err) => !(err instanceof ApiError && err.status < 500) && count < 2,
  });
}
```

万级用户同时观看同一大盘会造成集中打点。前端对大盘轮询加 ±10% 随机抖动；后端建议返回 `ETag`，
前端带 `If-None-Match`，命中 304 时不更新图表，降低带宽与重渲染。该优化列为 P0 的「可选项」，
不阻塞主链路。

## 7. 认证、全局状态与 i18n

`src/auth/tokenStore.ts` 维护会话：访问令牌默认只放内存（防 XSS 持久化窃取），刷新令牌在开发态放
`sessionStorage`，生产态由 apiserver 通过 `HttpOnly; Secure; SameSite=Lax` Cookie 下发，前端只持有访问令牌。
提供 `get/set/clear/expiresAt` 与 `isExpired(clockSkew=30s)`。

`src/auth/AuthContext.tsx` 暴露最小接口：

```ts
export type Role = 'employee' | 'tenant-admin' | 'platform-admin' | 'auditor';
export interface SessionUser { uid: string; tenantId: string; role: Role; displayName: string; }
export interface AuthContextValue {
  user: SessionUser | null;
  isAuthenticated: boolean;
  login: (username: string) => Promise<void>;
  logout: () => Promise<void>;
  hasRole: (...roles: Role[]) => boolean;
}
```

令牌刷新采用**单飞（single-flight）**：任一请求 401 时，若已有刷新进行中则复用同一 Promise；刷新成功重放
原请求一次，刷新失败清理会话并跳登录。刷新阈值设为剩余寿命 < 20%，避免临界过期。登录/登出/刷新都写审计
（服务端职责），前端不伪造。

角色守卫分两层：路由层 `RequireAuth` 与 `RequireRole`，组件层 `withRole` HOC 用于隐藏按钮。
前端守卫只改善体验，**不是安全边界**：所有管理端操作仍由 apiserver 校验 claims。

```tsx
// src/auth/RequireRole.tsx
export function RequireRole({ roles, children }: { roles: Role[]; children: React.ReactNode }) {
  const { user } = useAuth();
  const location = useLocation();
  if (!user) return <Navigate to={`/login?returnTo=${encodeURIComponent(location.pathname + location.search)}`} replace />;
  if (!roles.includes(user.role)) return <ForbiddenPage required={roles} current={user.role} />;
  return <>{children}</>;
}

export function withRole<P extends object>(Component: React.ComponentType<P>, roles: Role[]) {
  return function RoleGuarded(props: P) {
    return <RequireRole roles={roles}><Component {...props} /></RequireRole>;
  };
}
```

访问 `/admin` 的角色矩阵：`platform-admin` 可看租户、配额与审计；`tenant-admin` 可看本租户配额（只读）；
`auditor` 仅可看审计；`employee` 显示 403 且不泄露「存在哪些管理页」。

i18n 用轻量字典 + `react-i18next`，`lng: 'zh-CN'`、`fallbackLng: 'zh-CN'`。同时设置
`ConfigProvider locale={zhCN}`、`dayjs.locale('zh-cn')`。文案 key 按页面分组（`task.state.RUNNING`、
`task.form.titleRequired`），禁止在组件里硬编码中文；日期统一 `YYYY-MM-DD HH:mm:ss`，相对时间用于列表与时间线。

全局状态不做 Redux/Zustand：服务端状态归 TanStack Query，会话归 AuthContext，主题/侧栏折叠等 UI 状态归
本地 Context 或 `useState`。这是刻意选择——TidalAgent 的复杂度在服务端调度，前端不应再造一个状态机。

## 8. 潮汐大盘（US-017）

大盘回答四个问题：**现在能不能跑、还剩多少余量、队列消化得怎么样、谁在用量**。页面为三段式栅格，
首屏不滚动即可看到窗口与 headroom。

第一行三卡：

1. `WindowStatusCard`：显示「开放 / 已关闭 / 排水中」三态标签、当前 override 来源（自动日历/管理员强制）、
   下一次切换的倒计时。倒计时以服务端 `server_time` 为基准计算偏移，避免客户端时钟漂移导致「明明开了却显示负数」。
   排水中额外显示 drain 截止时间与「新任务将暂停准入」提示。
2. `HeadroomGauge`：`@ant-design/plots` Gauge，值取 `snapshot.headroom`，并在表盘上标注 `theta_start`
   （默认 0.25，TP=8 池 0.35）与 `theta_stop`（0.15）两个刻度线。颜色三段：≥θ_start 绿、[θ_stop, θ_start) 黄、
   <θ_stop 红。必须显著标注「headroom = 各信号裕量的最小值」，禁止展示任何平均值，防止误导。
3. `QueueSummaryCards`：排队数、运行数、今日准入、今日完成四个数字卡，附 15 分钟趋势箭头。

第二行：

4. `MarginBars`：把 `margins` 按升序排列，每根横条一个信号（TTFT、TPOT、推理队列深度、KV 缓存、CPU、内存、PSI），
   条长即裕量，最小项加「短板」徽标并高亮，其余项淡化。点击信号可展开该信号的原始值与红线说明。这是
   「短板决定」原则的可视化落点。
5. `ThroughputChart`：`@ant-design/plots` DualAxes，左轴队列深度（折线）、右轴完成吞吐（面积），支持 1h/6h/24h
   切换。数据来自 `GET /tidal/metrics?window=`；若该端点未实现，则前端用 10s 轮询的 status 在内存中滚动累积最近
   60 个点并明确标注「实时累积视图」，不假装有历史数据。

第三行：

6. `TenantUsageTop`：Top10 租户用量，可在 CPU·h 与 token 两个口径间切换；表格列含租户名、任务数、用量、占比条。
   数据来自 `GET /usage/top?limit=10`；无权限或端点缺失时展示「当前角色不可见跨租户用量」，不报错。

大盘的空态与异常态必须区分：加载中显示骨架；接口失败显示「数据暂不可用，上次更新于 HH:mm」并保留旧值；
窗口关闭时头部横幅提示「当前不接受新任务，已排队任务将在下个窗口执行」，而不是把大盘变成一整块红色错误。
所有数字卡与图表在移动端纵向堆叠，宽度 <768px 时隐藏次要列。

## 9. 任务表单（US-002）

表单是职能岗能否用起来的分水岭。目标是最短路径四次点击：**选类型 → 选模板 → 填参数 → 定时间并提交**。
采用 AntD `Steps` + 单个 `Form` 实例，分步只控制展示与校验范围，最终一次提交，避免多表单状态合并问题。

### 9.1 步骤与校验

- 第 1 步「任务类型」：5 张可选卡片（代码开发、代码评测、评审、文档处理、数据处理），显示中文名、一句话说明、
  典型耗时与产物形态。选择后进入下一步。
- 第 2 步「模板」：按「平台内置 / 团队 / 个人」分组，默认选中该类型最近使用的模板。模板卡片展示版本号、
  适用角色、产物清单与「下载示例输入」。**选择模板即确定 `task_type` 与默认资源**，后续不再让用户改类型，
  避免类型与参数错配。
- 第 3 步「参数」：由模板的 `params_schema` 渲染（见 9.2）。零代码模板只暴露业务字段；技术岗模板可展开
  「高级参数」（镜像 digest、检查点单位、资源请求），默认折叠。
- 第 4 步「时间与优先级」：截止时间、优先级、复核信息与提交。

每步「下一步」先 `form.validateFields(stepFieldNames)`，失败时聚焦第一个错误字段并保持当前步；步骤条允许回退，
回退不丢值。标题必填、1–200 字符（对齐契约）；截止时间必须晚于当前时间 5 分钟以上；优先级 0–100。

### 9.2 动态参数渲染

`ParamFormRenderer` 支持 JSON Schema 的一个受控子集，覆盖 5 类处理器的实际需要：

| schema 形态 | 控件 | 校验 |
|---|---|---|
| `type: string` | Input / TextArea（`ui:widget` 指定） | minLength/maxLength/pattern |
| `type: string, enum: [...]` | Select | 必须命中枚举 |
| `type: number/integer` | InputNumber | minimum/maximum/multipleOf |
| `type: boolean` | Switch | — |
| `type: array, items: string` | Select tags / TextArea 逐行 | 去重、最多 N 项 |
| `type: string, format: uri` | Input + URL 校验 | 协议白名单 |
| `ui:widget: file` | `FileField`（上传后回填对象存储 URI 数组） | 扩展名、单文件大小、数量 |
| 未支持的组合 | `JsonFallbackField` 文本域 | Ajv 校验，错误定位到 JSON Pointer |

文件字段走「预签名上传」扩展端点，返回 `{uri}` 后写入 `params.files`；若上传服务未就绪，`FileField` 降级为
「粘贴对象存储 URI」并给出模板示例，保证后端联调不被阻塞。每个模板必须提供示例输入，用户可一键填入以便自测。

五类任务的兜底硬编码子表单（当模板没有 schema 时使用，字段名与后端处理器约定一致）：

| 类型 | 必填字段 | 可选字段 |
|---|---|---|
| `code_dev` | `repo_url`、`instruction`、`target_paths[]` | `branch`、`test_command`、`base_image` |
| `code_eval` | `suite_id`、`candidate_ref` | `baseline_ref`、`metrics[]`、`timeout_s` |
| `review` | `scope_paths[]`、`ruleset` | `severity_threshold`、`language` |
| `doc` | `source_files[]`、`doc_template` | `output_format`（md/docx）、`language` |
| `data` | `dataset_ref`、`query_or_sql` | `output_format`（csv/xlsx）、`row_limit` |

### 9.3 截止时间与优先级

截止时间用 `DatePicker showTime`，禁用过去时间，默认为「下一个潮汐窗口结束前 2 小时」并显示提示
「若错过本窗口，将顺延到下一窗口」。时区固定 `Asia/Shanghai`，提交前转 ISO UTC 字符串。
契约只有单一 `deadline` 字段，因此本期不引入 soft/hard 双截止（技术岗 §7.5 的需求列为 P1，
届时以 `params.deadline_kind` 或契约扩展承载，前端预留展示位）。优先级用 Slider + 三个预设
（低 30 / 普通 50 / 高 80），默认 50；高优先级旁提示「仅影响租户内 EDF 与 DRF，不保证立即执行」。

### 9.4 幂等键

进入向导时生成一次 `crypto.randomUUID()`，与草稿 ID 一起存入 `sessionStorage`；同一草稿的多次点击、网络重试
都携带同一个键。提交时同时写入 `Idempotency-Key` 请求头与 body 的 `idempotency_key`（契约允许 header 可选，
双写便于服务端选择）。仅在「提交成功」或用户显式点击「新建草稿」后重新生成。服务端返回 409 且响应体带既有
任务 ID 时，提示「相同任务已存在」并提供「查看既有任务」按钮，不重复创建。提交按钮在请求期间禁用并显示进度，
成功后失效列表缓存并跳转 `/tasks/:id`；失败保留全部输入并聚焦错误。

### 9.5 可用性细节

离开有未保存内容的页面时弹出确认；提交失败后 toast 与字段错误同时给出；所有字段有 `<label>` 与
`aria-describedby`；错误摘要用 `role="alert"`；步骤切换后焦点移到步骤标题；表单支持键盘完成全流程。
标题与参数中的用户输入一律按文本渲染，不使用 `dangerouslySetInnerHTML`。

## 10. 开发态 Mock 与联调

两种模式由 `VITE_DATA_MODE` 决定，代码路径完全一致，只切换数据源：

1. **live**：Vite dev server 将 `/api` 代理到 apiserver（默认 `http://localhost:8000`），同源避免 CORS；
   生产同样走同源反代，因此前端不需要感知后端域名。
2. **mock**：MSW 在浏览器启动，复用 `src/mocks/handlers.ts`；无后端时也能完整演示四个故事。

```ts
// vite.config.ts（片段）
export default defineConfig({
  server: {
    proxy: { '/api': { target: 'http://localhost:8000', changeOrigin: true } },
  },
  build: { target: 'es2020', sourcemap: 'hidden' },
});
```

`handlers.ts` 必须按契约真实返回信封，并覆盖以下场景，供手工验收与自动化测试共用：

- 登录成功/失败、401 过期、403 越权；
- 任务列表分页与状态筛选、空列表；
- 任务详情在 QUEUED→ADMITTED→RUNNING→CHECKPOINTED→PREEMPTED→QUEUED→RUNNING→SUCCEEDED 之间推进（可用
  `?scenario=` 或时间驱动），用于演示时间线回路；
- 提交成功 201、重复幂等键 409、配额超限 429、参数校验 400；
- 日志分块与截断、产物 manifest、签名下载 302；
- 大盘窗口开/关/排水中、headroom 高低、吞吐序列、Top10 用量。

`fixtures.ts` 用工厂函数生成确定性数据（固定随机种子），并通过 `satisfies Task` 等类型断言保证 fixture 与
契约镜像同步；任何字段改名都会在 `tsc` 阶段暴露。Mock 默认注入 150–400ms 随机延迟，便于验证骨架屏与竞态；
可用 `VITE_USE_MOCK_DELAY=0` 关闭。MSW 的 `server.ts` 在 vitest 中复用同一批 handlers，保证「测试通过 =
mock 契约正确」。

## 11. TDD 任务分解（vitest + Testing Library）

测试基座：`vitest` + `jsdom` + `@testing-library/react` + `@testing-library/user-event` + MSW node server。
`tests/setup.ts` 负责启动/重置 server、清理 QueryClient、mock `matchMedia` 与 `ResizeObserver`（AntD 依赖）。
覆盖率阈值写入配置：lines/functions/branches/statements 均 80%。断言原则：按角色/标签/文本查询，
不对 AntD 内部类名断言，不用大快照；轮询与倒计时用 fake timers；每个测试自建 QueryClient，禁止跨用例共享缓存。

| 编号 | 任务 | 先写的测试 | 验收标准 | 依赖 | 预估 |
|---|---|---|---|---|---|
| TC-01 | 工程基座与测试环境 | `tests/setup.ts` 能启动 MSW；渲染一个带 QueryClient 的组件 | `npm test` 空跑通过；类型检查通过；覆盖率命令可执行 | 无 | 0.5d |
| TC-02 | 信封解包与错误归一 | 成功信封返回 data；错误信封抛 ApiError；401 触发 unauthorized 且不 toast | 三类用例全绿；meta 正确透传；超时触发 AbortError 映射 | TC-01 | 1d |
| TC-03 | 会话与令牌刷新 | 过期令牌触发一次刷新；并发 401 只刷新一次；刷新失败清会话 | 单飞 Promise 被复用；刷新后原请求重放一次；登出清空存储 | TC-02 | 1d |
| TC-04 | 角色守卫 | 未登录访问受保护路由跳登录并带 returnTo；employee 访问 /admin 显示 403；platform-admin 放行；withRole 隐藏按钮 | 四种角色矩阵全绿；returnTo 为站内路径；403 不泄露菜单 | TC-03 | 1d |
| TC-05 | 状态标签与元数据 | 10 个状态均渲染中文标签与颜色；终态判定正确 | `STATE_META` 覆盖全部枚举；无硬编码文案 | TC-01 | 0.5d |
| TC-06 | 状态时间线 | 事件按时间升序；当前状态高亮；抢占-恢复显示为回路并标注尝试次数；空事件有提示 | 回路用例含 CHECKPOINTED/PREEMPTED/QUEUED；actor=system 显示中文 | TC-05 | 1.5d |
| TC-07 | 列表筛选/分页/URL 同步 | 修改筛选写入 query string；刷新后状态保持；翻页请求正确参数；空态可清空筛选 | URL 可分享复现；非法 state 被忽略；不产生重复请求 | TC-02 | 1.5d |
| TC-08 | 向导分步校验 | 标题空阻止下一步；截止时间早于现在被拒；必填参数缺失阻止提交；合法输入只生成一个幂等键 | 步骤条停留正确；错误聚焦首字段；幂等键在提交头与 body 一致 | TC-02 | 2d |
| TC-09 | 五类动态参数表单 | 5 种类型各自的必填/类型/枚举校验；不支持 schema 走 JSON 兜底并由 Ajv 报错 | 每类至少 2 个用例；JSON Pointer 错误可定位；文件字段回填 URI | TC-08 | 2d |
| TC-10 | 幂等与 409 | 重复提交返回 409 时展示既有任务入口；成功后才重置键；网络重试复用同键 | 409 不重复创建；跳转既有任务 ID 正确；失败保留输入 | TC-08 | 1d |
| TC-11 | 详情轮询与终态停止 | 非终态每 5s 请求一次；进入 SUCCEEDED 后停止；页面隐藏不轮询 | fake timers 下请求次数精确；终态后无额外请求 | TC-02 | 1d |
| TC-12 | 日志查看器 | tail 参数生效；截断提示；运行中轮询、终态停止；上滚暂停自动滚动并提示新行数 | 转义 HTML 不执行；下载完整日志入口存在 | TC-11 | 1.5d |
| TC-13 | 产物清单与下载 | manifest 渲染文件列表；缺失 manifest 降级；下载走签名 URL；大小与 sha256 展示 | 无伪造数据；加载/空/错误三态齐全 | TC-11 | 1d |
| TC-14 | 大盘面板 | headroom 取 min 且高亮短板；窗口倒计时用 server_time 校正；吞吐 10s 轮询；Top10 指标切换 | 时钟偏移用例：客户端快 5 分钟仍显示正确剩余；无平均化 | TC-02 | 2d |
| TC-15 | MSW 契约场景 | 每个 handler 的信封形状符合类型；409/429/401 场景可触发；fixtures 通过类型断言 | handlers 与 fixtures `tsc` 通过；测试复用同一 handlers | TC-01 | 1d |
| TC-16 | 构建与懒加载冒烟 | 每个路由独立 chunk；首屏不加载图表 chunk；构建产物可被静态服务器托管 | `npm run build` 成功；大小预算达标；404 回退 index.html | 全部 | 1d |

四个重点任务的测试先行示例（先红后绿）：

```tsx
// TC-02：信封解包
it('成功信封返回 data', async () => {
  server.use(http.get('/api/v1/tasks/t1', () =>
    HttpResponse.json({ success: true, data: taskFixture, error: null, meta: null })));
  await expect(api.tasks.get('t1')).resolves.toMatchObject({ id: 't1', state: 'RUNNING' });
});

it('错误信封抛 ApiError 并提示', async () => {
  server.use(http.post('/api/v1/tasks', () =>
    HttpResponse.json({ success: false, data: null,
      error: { code: 'QuotaExceeded', message: '配额不足' }, meta: null }, { status: 429 })));
  await expect(api.tasks.create(payload, 'key-1')).rejects.toMatchObject({ code: 'QuotaExceeded', status: 429 });
  expect(notify.error).toHaveBeenCalledWith('配额不足');
});

// TC-04：角色守卫
it('未登录访问 /admin 跳登录并携带 returnTo', async () => {
  renderApp({ initialEntries: ['/admin'], session: null });
  expect(await screen.findByRole('heading', { name: '登录' })).toBeInTheDocument();
  expect(window.location.search).toContain('returnTo=%2Fadmin');
});

it('employee 访问 /admin 显示 403 而非跳登录', async () => {
  renderApp({ initialEntries: ['/admin'], session: employeeSession });
  expect(await screen.findByText('无访问权限')).toBeInTheDocument();
  expect(screen.queryByRole('heading', { name: '登录' })).not.toBeInTheDocument();
});

// TC-06：时间线回路
it('抢占-恢复链路渲染为回路并标注尝试次数', () => {
  render(<TaskStateTimeline events={preemptLoopEvents} currentState="RUNNING" attempts={2} maxAttempts={3} />);
  expect(screen.getByText('第 2 次尝试')).toBeInTheDocument();
  expect(screen.getAllByText('运行中')).toHaveLength(2);
  expect(screen.getByText('系统调度')).toBeInTheDocument();
});

// TC-08：分步校验
it('标题为空时阻止进入下一步', async () => {
  const user = userEvent.setup();
  render(<TaskWizard templates={templates} submitting={false} onSubmit={vi.fn()} />);
  await user.click(screen.getByRole('button', { name: '下一步' }));
  expect(await screen.findByText('请输入任务标题')).toBeInTheDocument();
  expect(screen.getByText('第 1 步，共 4 步')).toBeInTheDocument();
});
```

完成定义：全部任务卡验收项通过；`npm run test -- --coverage` 四项 ≥80%；`npm run typecheck` 与 `npm run build`
无错误；四个故事用手工脚本在 mock 与 live 两种模式各走一遍；无 console 报错与 React key 警告；
关键页面通过 `@axe-core/react` 的基本扫描（无 critical 问题）。

## 12. 构建与部署

构建：`npm ci && npm run build`，产物在 `console/dist`。Vite 配置要求：`base` 由 `VITE_BASE_PATH` 控制（默认 `/`）；
路由级 `React.lazy` + `Suspense`；`manualChunks` 拆分 `react`、`antd`、`@ant-design/plots`、`dayjs`；
`build.target = 'es2020'`；`sourcemap: 'hidden'` 并在制品中单独保留供排障；关闭生产 console 输出。
包体预算：首屏 JS（gzip）≤ 500KB，图表 chunk 仅在 `/dashboard` 加载；超预算则 CI 失败。

运行时配置策略：**采用同源 `/api` 反代**，前端只认相对路径，因此不需要在容器启动时注入配置，也不存在
「构建时环境变量」与多环境制品不一致的问题。若必须分离域名，则通过 ingress 将 `/api` 路由到 apiserver，
前端仍不改。

方案 A（与 Spec 06 对齐，推荐）：由 apiserver 静态托管。挂载 `console/dist`，对非 `/api`、非静态资源的路径
回退到 `index.html` 以支持 BrowserRouter：

```python
app.mount("/assets", StaticFiles(directory="console/dist/assets"), name="assets")
@app.get("/{spa_path:path}")
async def spa_fallback(spa_path: str):
    file = Path("console/dist") / spa_path
    return FileResponse(file) if file.is_file() else FileResponse("console/dist/index.html")
```

方案 B：nginx 托管（制品 `console/dist`），同源反代 `/api/` 到 `tidal-apiserver:8000`：

```nginx
server {
  listen 80;
  root /usr/share/nginx/html;
  index index.html;
  location /api/ { proxy_pass http://tidal-apiserver:8000; proxy_set_header X-Request-Id $request_id; }
  location /assets/ { expires 1y; add_header Cache-Control "public, immutable"; try_files $uri =404; }
  location / { try_files $uri $uri/ /index.html; add_header Cache-Control "no-cache"; }
  add_header X-Content-Type-Options nosniff;
  add_header Referrer-Policy strict-origin-when-cross-origin;
  add_header Content-Security-Policy "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; connect-src 'self'";
  gzip on; gzip_types text/css application/javascript application/json image/svg+xml;
}
```

Docker 多阶段：`node:20-alpine` 构建 → `nginx:alpine` 运行，仅拷贝 `dist` 与 nginx 配置，镜像不含源码与
`node_modules`。Helm（Spec 06）中对应 `console.image`、`console.replicas`、`ingress.hosts[].paths` 与
`/healthz` 探针；健康检查由 nginx 或 apiserver 提供，前端本身不需要额外探针端点。

CI 顺序：`install → typecheck → lint → test --coverage → build → 包体预算检查 → 构建镜像`。任一环节失败即阻断。
可观测性：`ErrorBoundary` 捕获渲染错误并带 `X-Request-Id` 上报；接入 `web-vitals` 上报 LCP/INP/CLS；
不做前端埋点收集用户内容，仅采集页面与耗时。

## 13. 契约缺口、风险与开放问题

契约 §9 已冻结的端点直接对接：登录后的任务 CRUD、`GET /tasks`、`GET /tasks/{id}`、`POST /tasks/{id}/cancel`、
`GET /queue/position/{task_id}`、`GET /tidal/status`、`/tenants`、`/audit`、`/usage/daily`。以下端点为控制台
完整可用所必需，但 §9 未明确，需在 apiserver Spec（01b）冻结；前端统一封装在 `src/api/*.ts`，联调时只改适配层，
不改组件：

| 方法/路径 | 用途 | 建议响应 | 未实现时的降级 |
|---|---|---|---|
| `POST /auth/dev-login` | 开发态登录 | `{access_token,refresh_token,expires_in,user}` | 仅 OIDC 可用，开发态无法登录 |
| `POST /auth/refresh` | 刷新令牌 | 同上（轮换 refresh） | 过期即重新登录 |
| `GET /me` | 会话自检 | `SessionUser` | 从 JWT claims 解析 |
| `GET /tasks/{id}/events` | 状态时间线 | `TaskEvent[]` | 仅展示当前状态，隐藏时间线 |
| `GET /tasks/{id}/logs?tail=` | 日志尾部 | `{lines,truncated,cursor}` | 展示「日志服务未接入」 |
| `GET /tasks/{id}/artifacts` | 产物 manifest | `{manifest,artifacts[]}` | 仅展示 `result_uri` 单文件 |
| `POST /uploads` | 预签名上传 | `{uri,fields}` | 手动粘贴对象存储 URI |
| `GET /templates?task_type=` | 模板契约 | `Template[]` | 使用 5 类硬编码子表单 |
| `GET /tidal/metrics?window=` | 吞吐序列 | `ThroughputPoint[]` | 客户端滚动累积 |
| `GET /usage/top?limit=10` | 租户用量 Top10 | `TenantUsageRow[]` | 展示「不可见」占位 |
| `PATCH /tasks/{id}` | 调优先级（US-150，P1） | `Task` | 不提供该操作 |

风险与缓解：

1. **轮询放大**：万级用户 × 5s/10s 轮询会放大 QPS。缓解：按状态停止、页面隐藏暂停、大盘抖动、ETag/304，
   并将 P1 的 SSE/WebSocket 作为演进路径；后端需按租户限流。
2. **令牌安全**：内存令牌在刷新页面后丢失，需静默刷新；生产使用 HttpOnly Cookie 承载 refresh，
   禁止把长寿命令牌写 localStorage；CSP 限制脚本来源，降低 XSS 面。
3. **图表包体**：`@ant-design/plots` 体积大，必须独立 chunk + 路由懒加载；大盘首屏可先渲染数字卡再挂图表。
4. **倒计时漂移**：一律使用服务端 `server_time` 计算偏移，标签页休眠恢复后重新校准，避免倒计时跳变。
5. **时间语义**：所有时间以 UTC ISO 传输、按 `Asia/Shanghai` 展示；跨午夜窗口在文案中明确「次日」，
   防止用户误读截止时间。
6. **角色越权预期**：前端守卫可能被绕过，所有管理端写操作必须服务端再校验；前端 403 文案不暴露资源是否存在。
7. **契约演进**：扩展类型与端点集中在 `types.ts` 与 `api/*`，组件只依赖解包后的数据；后端字段变更时
   在编译期暴露，而不是线上静默出错。

需在 `plans/QUESTIONS.md` 追加的决策建议（由架构方确认，本 Spec 不直接修改该文件）：D-05x「控制台登录端点与
令牌承载方式」、D-05y「模板作为契约对象的 API 形状」、D-06x「控制台静态托管归属（apiserver 或 nginx）」。
在确认前，本 Spec 的默认实现为：dev-login + 内存 access token + HttpOnly refresh cookie、模板 schema 下发、
同源 `/api` 反代，且所有端点适配层可替换。

## 14. 完成定义（DoD）

- 四个故事（US-001/002/016/017）在 mock 与 live 模式均可端到端走通，且交互路径与本文一致；
- 所有组件文件与 Props 与 §5 一致，无 `any`、无跨层直连 `fetch`、无硬编码中文文案；
- 契约镜像与 §4 一致，`Task/TaskEvent/HeadroomSnapshot/TenantQuota/Tenant/UsageRecord` 字段可逐项对照；
- 轮询、错误、空态、加载态、终态停止均有测试覆盖，覆盖率四项 ≥80%；
- 角色矩阵（employee/tenant-admin/platform-admin/auditor）在路由与按钮两层均验证通过；
- 构建产物可由 apiserver 或 nginx 托管，SPA 回退、缓存头、CSP 与包体预算达标；
- 契约缺口清单已与 apiserver Spec 对齐并记录，未实现端点有明确降级且不影响主链路演示。