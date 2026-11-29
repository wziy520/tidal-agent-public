/**
 * 契约镜像（绑定 01a-domain-contract.md §1/§2/§9）。
 * 后端 DTO 字段保持 snake_case；日期一律 ISO 8601 字符串。
 * 例外：`SessionUser` 是控制台内部视图模型，由 api/sessionDto 从
 * `SessionUserDto`（snake_case）显式映射，组件不直接消费后端 DTO。
 */

export type TaskType = 'code_dev' | 'code_eval' | 'review' | 'doc' | 'data';

export type TaskState =
  | 'DRAFT'
  | 'QUEUED'
  | 'ADMITTED'
  | 'RUNNING'
  | 'CHECKPOINTED'
  | 'PREEMPTED'
  | 'SUCCEEDED'
  | 'FAILED'
  | 'CANCELLED'
  | 'EXPIRED';

export const TASK_TYPES: readonly TaskType[] = ['code_dev', 'code_eval', 'review', 'doc', 'data'];

export const TASK_STATES: readonly TaskState[] = [
  'DRAFT',
  'QUEUED',
  'ADMITTED',
  'RUNNING',
  'CHECKPOINTED',
  'PREEMPTED',
  'SUCCEEDED',
  'FAILED',
  'CANCELLED',
  'EXPIRED',
];

export const TERMINAL_STATES: ReadonlySet<TaskState> = new Set([
  'SUCCEEDED',
  'FAILED',
  'CANCELLED',
  'EXPIRED',
]);

export const CANCELABLE_STATES: ReadonlySet<TaskState> = new Set([
  'DRAFT',
  'QUEUED',
  'ADMITTED',
  'RUNNING',
  'CHECKPOINTED',
]);

export type ClearanceLevel = 'L1' | 'L2' | 'L3' | 'L4';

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
  /** Server-resolved workflow clearance floor (Spec 13, P0-5). */
  clearance?: ClearanceLevel;
  data_level?: ClearanceLevel;
  workflow_id?: string | null;
  reviewer_uid?: string | null;
  batch_id?: string | null;
  batch_index?: number;
  batch_size?: number;
  parent_task_id?: string | null;
  /** Review workbench state (Spec 15 §1); present on task reads after review. */
  review_state?: 'pending' | 'adopted' | 'rejected' | 'adopted_edited' | null;
  adopted_at?: string | null;
  created_at: string;
  updated_at: string;
  queued_at: string | null;
  started_at: string | null;
  finished_at: string | null;
  /** Present on TaskRead responses (null unless the task is QUEUED). */
  queue_position?: number | null;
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
  /** Workflow submission entry: the definition's params_schema is the contract. */
  workflow_id?: string;
  /** A caller may only raise the workflow clearance floor. */
  data_level?: ClearanceLevel;
  clearance?: ClearanceLevel;
  reviewer_uid?: string;
  batch?: {
    items?: Record<string, unknown>[];
    matrix?: Record<string, unknown[]>;
    max_children?: number;
  };
}

/** GET /workflows 的目录行（WorkflowDef.params_schema 为提交契约）。 */
export interface WorkflowCatalogEntry {
  id: string;
  title: string;
  task_type: TaskType;
  clearance: ClearanceLevel;
  version: number;
  step_count: number;
  domain_cell: string | null;
  window: string | null;
  distribution_kinds: string[];
  params_schema: TemplateParamSchema;
  example_params: Record<string, unknown>;
}

/** POST /tasks/{id}/cancel 的响应（01a §9；不是完整 Task）。 */
export interface TaskCancelResult {
  task_id: string;
  state: TaskState;
  already_cancelled: boolean;
  cancelled_at: string | null;
}

export interface TenantQuota {
  max_concurrent: number;
  daily_cpu_hours: number;
  daily_tokens: number;
  weight: number;
  /** Additive E1 quotas (0 = not enabled). */
  storage_gb: number;
  mcp_calls_per_day: number;
  egress_gb: number;
}

export interface Tenant {
  id: string;
  owner_uid: string;
  display_name: string;
  kind: 'employee' | 'team' | 'org_unit';
  namespace: string;
  quota: TenantQuota;
  status: string;
  created_at: string;
  org_unit_id: string | null;
  bu: string | null;
  data_domain: string | null;
  sovereignty_profile: string | null;
}

export interface HeadroomSnapshot {
  /** null when the cached snapshot is unavailable (partial data). */
  ts: string | null;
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

export interface ApiErrorPayload {
  code: string;
  message: string;
  /** 可选结构化详情（如幂等冲突的 `[{task_id}]`）。 */
  details?: unknown;
}

export interface PageMeta {
  total: number;
  page: number;
  limit: number;
}

export interface ApiEnvelope<T> {
  success: boolean;
  data: T | null;
  error: ApiErrorPayload | null;
  meta: PageMeta | null;
}

export interface Page<T> {
  items: T[];
  meta: PageMeta;
}

export interface StateMeta {
  label: string;
  color: string;
  terminal: boolean;
  order: number;
  hint: string;
}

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

export const TASK_TYPE_META: Record<TaskType, { label: string; description: string }> = {
  code_dev: { label: '代码开发', description: '批量改代码、补测试、修类型，产出可审阅补丁' },
  code_eval: { label: '代码评测', description: '跑评测集、对比基线、输出指标报告' },
  review: { label: '评审', description: '按规则集审查代码或文档，输出问题清单' },
  doc: { label: '文档处理', description: '文档结构化、周报汇总、巡检与一致性检查' },
  data: { label: '数据处理', description: '取数、清洗、报表生成与异常标注' },
};

export const ROLE_META: Record<Role, { label: string }> = {
  employee: { label: '员工' },
  'tenant-admin': { label: '租户管理员' },
  'platform-admin': { label: '平台管理员' },
  auditor: { label: '审计员' },
};

/* ------------------------------------------------------------------ */
/* §13 结果分发与凭据模型（01a-domain-contract §13.1 逐字段镜像）        */
/* ------------------------------------------------------------------ */

export type CredentialPurpose = 'git_push' | 'git_clone' | 'mcp' | 'file_sync' | 'webhook';

export const CREDENTIAL_PURPOSES: readonly CredentialPurpose[] = [
  'git_push',
  'git_clone',
  'mcp',
  'file_sync',
  'webhook',
];

export type CredentialStatus = 'active' | 'revoked' | 'expired';

/**
 * 契约中的 `ciphertext` / `dek_wrapped` 永不出 vault 进程，因此也不出现在前端类型与响应中。
 * 这里刻意只镜像元数据，任何“展示密文”的实现都会在类型层被拒绝。
 */
export interface Credential {
  id: string;
  owner_uid: string;
  purpose: CredentialPurpose;
  host: string;
  scope: Record<string, unknown>;
  status: CredentialStatus;
  expires_at: string | null;
  created_at: string;
  last_used_at: string | null;
}

export interface CredentialCreate {
  purpose: CredentialPurpose;
  host: string;
  scope: Record<string, unknown>;
  /** 明文仅随注册请求上行一次；服务端加密后不再返回。 */
  secret: string;
  ttl_s: number;
}

export type DistributionKind = 'git_push' | 'file_sync' | 'webhook' | 'console';

export interface DistributionTarget {
  kind: DistributionKind;
  host: string | null;
  repo: string | null;
  branch: string | null;
  create_mr: boolean;
  mr_title: string | null;
  path_prefix: string | null;
  webhook_url: string | null;
}

export type DistributionState = 'pending' | 'distributing' | 'delivered' | 'failed' | 'conflict_mr';

export interface DistributionRecord {
  id: string;
  task_id: string;
  owner_uid: string;
  target: DistributionTarget;
  state: DistributionState;
  attempts: number;
  result_ref: string | null;
  error: string | null;
  created_at: string;
  updated_at: string;
}

export type SettlementState = 'pending' | 'confirmed' | 'settled' | 'disputed';

export interface SettlementRecord {
  id: string;
  tenant_id: string;
  /** "2026-11" */
  period: string;
  cpu_hours: number;
  tokens: number;
  task_count: number;
  /** Decimal 以字符串传输，避免浮点精度丢失。 */
  amount: string;
  currency: string;
  state: SettlementState;
  confirmed_by: string | null;
  settled_at: string | null;
  created_at: string;
  updated_at: string;
}

export type NotificationChannel = 'im' | 'email' | 'inapp';

export interface NotificationPreference {
  uid: string;
  channels: NotificationChannel[];
  events: string[];
  im_webhook: string | null;
  email: string | null;
}

export interface NotificationPreferenceUpdate {
  channels: NotificationChannel[];
  events: string[];
  im_webhook: string | null;
  email: string | null;
}

/** console extension：结算状态登记时间线（§13.3 要求状态登记+审计，事件形状待 01b 冻结）。 */
export interface SettlementEvent {
  id: string;
  settlement_id: string;
  from_state: SettlementState | null;
  to_state: SettlementState;
  actor: string;
  ts: string;
}

/* ------------------------------------------------------------------ */
/* §13 状态元数据（集中维护，组件禁止散落 switch）                       */
/* ------------------------------------------------------------------ */

export const CREDENTIAL_PURPOSE_META: Record<CredentialPurpose, { label: string; hint: string }> = {
  git_push: { label: 'Git 推送', hint: '推送补丁或创建 MR，非快进时建 MR 回退' },
  git_clone: { label: 'Git 克隆', hint: '只读克隆仓库，最小仓库 scope' },
  mcp: { label: 'MCP 服务', hint: 'MCP server 访问凭据，服务端代理注入' },
  file_sync: { label: '文件同步', hint: '同步到用户空间前缀' },
  webhook: { label: 'Webhook', hint: '任务事件回调，仅白名单域名' },
};

export const CREDENTIAL_STATUS_META: Record<CredentialStatus, { label: string; color: string }> = {
  active: { label: '生效中', color: 'success' },
  revoked: { label: '已吊销', color: 'default' },
  expired: { label: '已过期', color: 'warning' },
};

export const DISTRIBUTION_KIND_META: Record<DistributionKind, { label: string }> = {
  git_push: { label: 'Git 推送' },
  file_sync: { label: '文件同步' },
  webhook: { label: 'Webhook' },
  console: { label: '控制台' },
};

export const DISTRIBUTION_STATE_META: Record<
  DistributionState,
  { label: string; color: string; timelineColor: string; hint: string }
> = {
  pending: { label: '待分发', color: 'default', timelineColor: 'gray', hint: '等待任务终态后由 distributor 执行' },
  distributing: { label: '分发中', color: 'processing', timelineColor: 'blue', hint: '服务端代理正在执行' },
  delivered: { label: '已送达', color: 'success', timelineColor: 'green', hint: '结果已写入目标' },
  failed: { label: '分发失败', color: 'error', timelineColor: 'red', hint: '可重试，最多 3 次' },
  conflict_mr: {
    label: '冲突（已建 MR）',
    color: 'warning',
    timelineColor: 'orange',
    hint: '非快进冲突已回退为合并请求，绝不 force-push',
  },
};

export const SETTLEMENT_STATE_META: Record<
  SettlementState,
  { label: string; color: string; timelineColor: string }
> = {
  pending: { label: '待确认', color: 'gold', timelineColor: 'gray' },
  confirmed: { label: '已确认', color: 'blue', timelineColor: 'blue' },
  settled: { label: '已结算', color: 'success', timelineColor: 'green' },
  disputed: { label: '有争议', color: 'error', timelineColor: 'red' },
};

export const NOTIFICATION_CHANNEL_META: Record<NotificationChannel, { label: string }> = {
  im: { label: 'IM 即时消息' },
  email: { label: '邮件' },
  inapp: { label: '站内信' },
};

export const NOTIFICATION_CHANNELS: readonly NotificationChannel[] = ['im', 'email', 'inapp'];

export interface NotificationEventOption {
  value: string;
  label: string;
}

export const NOTIFICATION_EVENTS: readonly NotificationEventOption[] = [
  { value: 'task.succeeded', label: '任务成功' },
  { value: 'task.failed', label: '任务失败' },
  { value: 'task.preempted', label: '任务被抢占' },
  { value: 'distribution.delivered', label: '分发完成' },
  { value: 'distribution.failed', label: '分发失败' },
  { value: 'settlement.confirmed', label: '结算确认' },
  { value: 'settlement.disputed', label: '结算争议' },
  { value: 'credential.expiring', label: '凭据即将过期' },
];

/* ------------------------------------------------------------------ */
/* Session（auth）                                                     */
/* ------------------------------------------------------------------ */

export type Role = 'employee' | 'tenant-admin' | 'platform-admin' | 'auditor';

/** 控制台内部视图模型（camelCase）；由 api/auth 从后端 DTO 映射。 */
export interface SessionUser {
  uid: string;
  tenantId: string;
  role: Role;
  displayName: string;
}

/** 后端 ``/auth/me`` 与登录响应中的 snake_case 用户（契约权威）。 */
export interface SessionUserDto {
  uid: string;
  tenant_id: string;
  role: Role;
  display_name: string;
  scopes: string[];
}

/** 后端 ``POST /auth/{dev-login,refresh}`` 响应。 */
export interface LoginApiResponse {
  access_token: string;
  refresh_token: string;
  token_type: 'bearer';
  expires_in: number;
  user: SessionUserDto;
}

export interface LoginResponse {
  access_token: string;
  refresh_token: string;
  expires_in: number;
  user: SessionUser;
}

/* ------------------------------------------------------------------ */
/* console extension（待 apiserver Spec 冻结，仅用于展示）             */
/* ------------------------------------------------------------------ */

export interface TemplateParamField {
  type: 'string' | 'number' | 'integer' | 'boolean' | 'array' | 'object';
  title?: string;
  description?: string;
  enum?: string[];
  format?: 'uri';
  minLength?: number;
  maxLength?: number;
  pattern?: string;
  minimum?: number;
  maximum?: number;
  multipleOf?: number;
  items?: {
    type: 'string' | 'number' | 'integer' | 'object';
    enum?: string[];
    properties?: Record<string, TemplateParamField>;
  };
  default?: unknown;
  example?: unknown;
  'ui:widget'?: 'text' | 'textarea' | 'file' | 'json';
  'ui:options'?: {
    accept?: string[];
    maxSizeMB?: number;
    maxItems?: number;
    placeholder?: string;
  };
  'ui:group'?: 'basic' | 'advanced';
}

export interface TemplateParamSchema {
  type: 'object';
  required: string[];
  properties: Record<string, TemplateParamField>;
}

export interface Template {
  id: string;
  name: string;
  task_type: TaskType;
  version: string;
  group: 'platform' | 'team' | 'personal';
  description: string;
  roles: string[];
  zero_code: boolean;
  params_schema: TemplateParamSchema;
  default_params: Record<string, unknown>;
  example_params: Record<string, unknown>;
  artifacts: string[];
  est_duration_s: number;
  sensitivity?: 'public' | 'internal' | 'confidential';
}

/** 后端 ``TemplateRecord``（GET /templates 的权威响应行）。 */
export interface TemplateRecord {
  id: string;
  scope: 'platform' | 'team' | 'personal';
  tenant_id: string | null;
  name: string;
  display_name: string;
  task_type: TaskType;
  version: number;
  params_schema: TemplateParamSchema;
  defaults: Record<string, unknown>;
  artifact_schema: Record<string, unknown> | null;
  checkpoint_unit: 'none' | 'file' | 'shard' | 'class' | 'repo' | 'day';
  est_cpu: number;
  est_mem_gb: number;
  est_duration_s: number;
  trust_level: 'trusted' | 'untrusted';
  description: string;
  roles: string[];
  zero_code: boolean;
  example_params: Record<string, unknown>;
  artifacts: string[];
  sensitivity: 'public' | 'internal' | 'confidential';
  is_active: boolean;
  created_by: string;
  created_at: string;
}

export interface Artifact {
  name: string;
  path: string;
  kind: 'file' | 'directory';
  size: number;
  sha256: string;
}

export interface ArtifactManifest {
  version: string;
  generated_at: string;
}

export interface TaskArtifactsResponse {
  manifest: ArtifactManifest | null;
  artifacts: Artifact[];
  result_uri: string | null;
}

export interface TaskLogChunk {
  lines: string[];
  truncated: boolean;
  cursor: string;
}

export interface WindowState {
  open: boolean;
  state: 'OPEN' | 'CLOSED' | 'DRAINING';
  override: 'auto' | 'force_open' | 'force_closed';
  next_transition: string | null;
  drain_start: string | null;
  server_time: string;
}

export interface QueueSummary {
  queued: number;
  running: number;
  admitted_today: number;
  completed_today: number;
  queued_delta?: number;
  running_delta?: number;
  queued_global?: number;
  running_global?: number;
}

export interface ThroughputPoint {
  ts: string;
  queued: number;
  running: number;
  completed: number;
}

export interface TenantUsageRow {
  tenant_id: string;
  display_name: string;
  tasks: number;
  cpu_hours: number;
  tokens: number;
}

/** Daily showback row (01a §13 / usage_service). */
export interface UsageDailyRow {
  date: string;
  tenant_id: string;
  task_count: number;
  succeeded: number;
  failed: number;
  success_rate: number;
  tokens_in: number;
  tokens_out: number;
  cpu_hours: number;
  cost_estimate: number;
}

/** Tenant daily plan/quota snapshot embedded in ``/tidal/status``. */
export interface QuotaSnapshot {
  max_concurrent: number;
  daily_cpu_hours_used: number;
  daily_cpu_hours_limit: number;
  daily_tokens_used: number;
  daily_tokens_limit: number;
}

export interface TidalStatus {
  window: WindowState;
  headroom: HeadroomSnapshot;
  summary: QueueSummary;
  quota?: QuotaSnapshot;
}

export interface QueuePosition {
  task_id: string;
  state: TaskState;
  position: number;
  global_position: number;
  estimated_window_start: string;
}

/** 01a audit hash-chain row (``AuditEntryRead``). */
export interface AuditEntry {
  seq: number;
  ts: string;
  tenant_id: string | null;
  actor: string;
  action: string;
  resource_type: string;
  resource_id: string | null;
  payload: Record<string, unknown>;
  request_id: string;
  ip: string | null;
  prev_hash: string;
  hash: string;
}

export interface UploadResult {
  uri: string;
  fields?: Record<string, string>;
}

/* ------------------------------------------------------------------ */
/* E6 用户自助 MCP 配置（11-user-selfservice §1）                       */
/* ------------------------------------------------------------------ */

export type McpCategory = 'code' | 'collaboration' | 'data' | 'business' | 'infrastructure';

export type McpAuthModel = 'U1' | 'U2' | 'U3' | 'U4';

export type McpPriority = 'P0' | 'P1' | 'P2';

export type McpSensitivity = 'public' | 'internal' | 'confidential';

export type McpToolLevel = 'L1' | 'L2' | 'L3';

/** ACTIVE=已审批钉住；PENDING=首次发现未审批；CHANGED=schema 漂移需重新审批。 */
export type ToolPinnedStatus = 'ACTIVE' | 'PENDING' | 'CHANGED';

export interface McpToolInfo {
  name: string;
  description: string;
  level: McpToolLevel;
  /** 与 03-gateways §2.5 一致的哈希钉住身份（mock 为确定性伪哈希）。 */
  tool_uid: string;
  pinned_status: ToolPinnedStatus;
}

export interface CatalogConnector {
  id: string;
  name: string;
  category: McpCategory;
  category_label?: string;
  /** JSON-RPC 2.0 over Streamable HTTP / SSE 等传输协议标签。 */
  protocol: string;
  auth_model: McpAuthModel;
  auth_models?: string[];
  mapped_roles: string[];
  roles?: string[];
  sensitivity: McpSensitivity;
  priority: McpPriority;
  description: string;
  tools: McpToolInfo[];
  /** Registry linkage (true when the mcp-gateway has the server registered). */
  server_name?: string;
  registered?: boolean;
  identity_mode?: string;
  data_level?: string;
  tool_names?: string[];
}

/** 01a §13.1 / 11-user-selfservice：owner_uid 强绑定，frozen。 */
export interface UserConnectorConfig {
  id: string;
  owner_uid: string;
  connector_id: string;
  credential_id: string | null;
  allowed_tools: string[];
  defaults: Record<string, unknown>;
  created_at: string;
  updated_at: string | null;
}

export interface UserConnectorConfigCreate {
  connector_id: string;
  credential_id: string | null;
  allowed_tools: string[];
  defaults: Record<string, unknown>;
}

export interface UserConnectorConfigUpdate {
  credential_id: string | null;
  allowed_tools: string[];
  defaults: Record<string, unknown>;
}

/** Task.params.mcp_tools 元素（11-user-selfservice §1）。 */
export interface McpToolCall {
  connector_id: string;
  tool: string;
  args: Record<string, unknown>;
}

export interface ConnectorToolInfo extends McpToolInfo {
  input_schema?: Record<string, unknown>;
  schema_hash?: string;
  state?: string;
  allowed?: boolean;
}

export interface ConnectorToolsResponse {
  config_id: string;
  connector_id: string;
  server_name?: string;
  discovered_at: string;
  tools: ConnectorToolInfo[];
  tool_count?: number;
}

export const MCP_CATEGORY_META: Record<McpCategory, { label: string; color: string }> = {
  code: { label: '代码与交付', color: 'blue' },
  collaboration: { label: '协同与知识', color: 'geekblue' },
  data: { label: '数据与观测', color: 'cyan' },
  business: { label: '业务系统', color: 'purple' },
  infrastructure: { label: '平台基础', color: 'green' },
};

export const MCP_AUTH_META: Record<McpAuthModel, { label: string; hint: string }> = {
  U1: { label: 'U1 用户委托', hint: 'OAuth2 授权码 / RFC 8693 token exchange，权限随人走' },
  U2: { label: 'U2 服务身份', hint: 'client_credentials 平台级只读，不带个人数据' },
  U3: { label: 'U3 静态令牌', hint: 'PAT / API key，Vault 信封加密并按 (uid, host) 绑定' },
  U4: { label: 'U4 mTLS', hint: '集群内双向证书 + SPIFFE，仅作传输层认证' },
};

export const MCP_PRIORITY_META: Record<McpPriority, { label: string; color: string }> = {
  P0: { label: 'P0', color: 'red' },
  P1: { label: 'P1', color: 'orange' },
  P2: { label: 'P2', color: 'default' },
};

export const MCP_SENSITIVITY_META: Record<McpSensitivity, { label: string; color: string }> = {
  public: { label: '公开', color: 'green' },
  internal: { label: '内部', color: 'blue' },
  confidential: { label: '机密', color: 'volcano' },
};

export const MCP_TOOL_LEVEL_META: Record<McpToolLevel, { label: string; color: string; hint: string }> = {
  L1: { label: 'L1 只读', color: 'green', hint: '只读工具自动放行' },
  L2: { label: 'L2 写入', color: 'orange', hint: '写入需二次确认与审批令牌' },
  L3: { label: 'L3 特权', color: 'red', hint: '特权操作默认关闭，需双人审批' },
};

export const TOOL_PIN_META: Record<ToolPinnedStatus, { label: string; color: string; hint: string }> = {
  ACTIVE: { label: '已钉住', color: 'success', hint: 'tool_uid 与审批快照一致' },
  PENDING: { label: '待审批', color: 'warning', hint: '首次发现不自动批准，调用将返回 TOOL_NOT_APPROVED' },
  CHANGED: { label: '哈希变更', color: 'error', hint: '上游 schema 漂移，需管理员重新审批' },
};

/* ------------------------------------------------------------------ */
/* E6 PAT 个人访问令牌（11-user-selfservice §2）                        */
/* ------------------------------------------------------------------ */

export type PatScope =
  | 'tasks:read'
  | 'tasks:write'
  | 'credentials:read'
  | 'credentials:write'
  | 'mcp:configure'
  | 'settlements:read'
  | 'pats:manage';

export const PAT_SCOPES: readonly PatScope[] = [
  'tasks:read',
  'tasks:write',
  'credentials:read',
  'credentials:write',
  'mcp:configure',
  'settlements:read',
  'pats:manage',
];

export const PAT_SCOPE_META: Record<PatScope, { label: string; hint: string }> = {
  'tasks:read': { label: '任务只读', hint: '查询任务、事件、日志与产物' },
  'tasks:write': { label: '任务读写', hint: '提交、取消任务并读取结果' },
  'credentials:read': { label: '凭据只读', hint: '列出本人 vault 凭据元数据' },
  'credentials:write': { label: '凭据管理', hint: '注册与吊销本人 vault 凭据' },
  'mcp:configure': { label: 'MCP 配置', hint: '管理本人 MCP 连接器配置' },
  'settlements:read': { label: '结算只读', hint: '查看租户结算单（需相应角色）' },
  'pats:manage': { label: 'PAT 管理', hint: '创建、列出与吊销个人访问令牌' },
};

export type PatStatus = 'active' | 'expired' | 'revoked';

/** 仅元数据：token_hash 永不下发，明文只在创建响应中出现一次。 */
export interface PersonalAccessToken {
  id: string;
  owner_uid: string;
  name: string;
  scopes: PatScope[];
  expires_at: string | null;
  last_used_at: string | null;
  revoked: boolean;
  revoked_at: string | null;
  created_at: string;
}

export interface PersonalAccessTokenCreate {
  name: string;
  scopes: PatScope[];
  expires_in_days: number;
}

/** 创建响应：token 明文仅此一次；pat 为元数据。 */
export interface PersonalAccessTokenIssue {
  token: string;
  pat: PersonalAccessToken;
}

export const PAT_STATUS_META: Record<PatStatus, { label: string; color: string }> = {
  active: { label: '生效中', color: 'success' },
  expired: { label: '已过期', color: 'warning' },
  revoked: { label: '已吊销', color: 'default' },
};

export function patStatus(pat: PersonalAccessToken, now: number = Date.now()): PatStatus {
  if (pat.revoked) return 'revoked';
  if (pat.expires_at && Date.parse(pat.expires_at) <= now) return 'expired';
  return 'active';
}

/* ------------------------------------------------------------------ */
/* E7 调度策略控制面与分发隔离审计（12-scheduling-policy-control §1–3） */
/* ------------------------------------------------------------------ */

/** 优先级 band 匹配条件（12 §1，全部可选，AND 语义）。 */
export interface PriorityBandMatch {
  task_type?: TaskType;
  bu?: string;
  priority_min?: number;
  clearance?: string;
}

/** 优先级 band：weight 越大越优先；preempt_lower 仅 tidal 内部走 checkpoint。 */
export interface PriorityBand {
  name: string;
  weight: number;
  match: PriorityBandMatch;
  preempt_lower: boolean;
}

/** 单租户量级覆写（12 §2）。 */
export interface TenantVolume {
  max_concurrent: number;
  rate: number;
}

/** 动态量级控制（12 §2）。 */
export interface VolumeControl {
  global_concurrency_cap: number;
  admission_rate_per_cycle: number;
  cycle_interval_s: number;
  density_cap_per_node: number;
  batch_max: number;
  per_tenant_overrides: Record<string, TenantVolume>;
  global_paused: boolean;
  paused_tenants: string[];
}

/** 可配置调度策略（12 §1，PG 存储，scheduler 按 version 热加载）。 */
export interface SchedulingPolicy {
  id: string;
  priority_bands: PriorityBand[];
  /** task_type → priority_bands 下标（code_dev→P1 等）。 */
  task_type_defaults: Partial<Record<TaskType, number>>;
  bu_weights: Record<string, number>;
  volume: VolumeControl;
  updated_by: string;
  updated_at: string;
  version: number;
}

export type SchedulingPauseScope = { global: true } | { tenant_id: string };

/** 暂停/恢复响应（12 §4：body 二选一 global|tenant_id）。 */
export interface SchedulingPauseState {
  global_paused: boolean;
  paused_tenants: string[];
}

/** 实时量级快照（12 §2：GET /api/v1/scheduling/live）。 */
export interface LiveVolume {
  running: number;
  admitted: number;
  queue_depth: number;
  headroom: number;
  available_slots: number;
  per_tenant_running: Record<string, number>;
  paused: boolean;
  paused_tenants?: string[];
  policy_version: number;
}

export type IsolationAuditResult = 'delivered' | 'failed' | 'blocked';

/** 分发隔离审计行（12 §3）：owner 三重绑定 + 存储前缀隔离。 */
export interface IsolationAuditEntry {
  id: string;
  owner_uid: string;
  credential_id: string;
  host: string;
  scope: string;
  owner_bind_verified: boolean;
  result: IsolationAuditResult;
  ts: string;
}

export const ISOLATION_RESULT_META: Record<
  IsolationAuditResult,
  { label: string; color: string; hint: string }
> = {
  delivered: { label: '已送达', color: 'success', hint: 'owner 绑定与存储前缀均校验通过' },
  failed: { label: '分发失败', color: 'error', hint: '分发执行失败，需结合 owner 绑定状态排查' },
  blocked: { label: '已拦截', color: 'warning', hint: '跨 owner 前缀或越权访问被拒绝' },
};