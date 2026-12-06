import { localizedMeta } from '../i18n';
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

export const STATE_META: Record<TaskState, StateMeta> = localizedMeta({
  DRAFT: { label: 'state.DRAFT.label', color: 'default', terminal: false, order: 0, hint: 'state.DRAFT.hint' },
  QUEUED: { label: 'state.QUEUED.label', color: 'gold', terminal: false, order: 1, hint: 'state.QUEUED.hint' },
  ADMITTED: { label: 'state.ADMITTED.label', color: 'blue', terminal: false, order: 2, hint: 'state.ADMITTED.hint' },
  RUNNING: { label: 'state.RUNNING.label', color: 'processing', terminal: false, order: 3, hint: 'state.RUNNING.hint' },
  CHECKPOINTED: { label: 'state.CHECKPOINTED.label', color: 'cyan', terminal: false, order: 4, hint: 'state.CHECKPOINTED.hint' },
  PREEMPTED: { label: 'state.PREEMPTED.label', color: 'volcano', terminal: false, order: 5, hint: 'state.PREEMPTED.hint' },
  SUCCEEDED: { label: 'state.SUCCEEDED.label', color: 'success', terminal: true, order: 6, hint: 'state.SUCCEEDED.hint' },
  FAILED: { label: 'state.FAILED.label', color: 'error', terminal: true, order: 7, hint: 'state.FAILED.hint' },
  CANCELLED: { label: 'state.CANCELLED.label', color: 'default', terminal: true, order: 8, hint: 'state.CANCELLED.hint' },
  EXPIRED: { label: 'state.EXPIRED.label', color: 'warning', terminal: true, order: 9, hint: 'state.EXPIRED.hint' },
});

export const TASK_TYPE_META: Record<TaskType, { label: string; description: string }> = localizedMeta({
  code_dev: { label: 'taskType.code_dev.label', description: 'taskType.code_dev.description' },
  code_eval: { label: 'taskType.code_eval.label', description: 'taskType.code_eval.description' },
  review: { label: 'taskType.review.label', description: 'taskType.review.description' },
  doc: { label: 'taskType.doc.label', description: 'taskType.doc.description' },
  data: { label: 'taskType.data.label', description: 'taskType.data.description' },
});

export const ROLE_META: Record<Role, { label: string }> = localizedMeta({
  employee: { label: 'role.employee' },
  'tenant-admin': { label: 'role.tenant-admin' },
  'platform-admin': { label: 'role.platform-admin' },
  auditor: { label: 'role.auditor' },
});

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

export const CREDENTIAL_PURPOSE_META: Record<CredentialPurpose, { label: string; hint: string }> = localizedMeta({
  git_push: { label: 'credentialPurpose.git_push.label', hint: 'credentialPurpose.git_push.hint' },
  git_clone: { label: 'credentialPurpose.git_clone.label', hint: 'credentialPurpose.git_clone.hint' },
  mcp: { label: 'credentialPurpose.mcp.label', hint: 'credentialPurpose.mcp.hint' },
  file_sync: { label: 'credentialPurpose.file_sync.label', hint: 'credentialPurpose.file_sync.hint' },
  webhook: { label: 'credentialPurpose.webhook.label', hint: 'credentialPurpose.webhook.hint' },
});

export const CREDENTIAL_STATUS_META: Record<CredentialStatus, { label: string; color: string }> = localizedMeta({
  active: { label: 'credentialStatus.active.label', color: 'success' },
  revoked: { label: 'credentialStatus.revoked.label', color: 'default' },
  expired: { label: 'credentialStatus.expired.label', color: 'warning' },
});

export const DISTRIBUTION_KIND_META: Record<DistributionKind, { label: string }> = localizedMeta({
  git_push: { label: 'distributionKind.git_push.label' },
  file_sync: { label: 'distributionKind.file_sync.label' },
  webhook: { label: 'distributionKind.webhook.label' },
  console: { label: 'distributionKind.console.label' },
});

export const DISTRIBUTION_STATE_META: Record<
  DistributionState,
  { label: string; color: string; timelineColor: string; hint: string }
> = localizedMeta({
  pending: { label: 'distributionState.pending.label', color: 'default', timelineColor: 'gray', hint: 'distributionState.pending.hint' },
  distributing: { label: 'distributionState.distributing.label', color: 'processing', timelineColor: 'blue', hint: 'distributionState.distributing.hint' },
  delivered: { label: 'distributionState.delivered.label', color: 'success', timelineColor: 'green', hint: 'distributionState.delivered.hint' },
  failed: { label: 'distributionState.failed.label', color: 'error', timelineColor: 'red', hint: 'distributionState.failed.hint' },
  conflict_mr: {
    label: 'distributionState.conflict_mr.label',
    color: 'warning',
    timelineColor: 'orange',
    hint: 'distributionState.conflict_mr.hint',
  },
});

export const SETTLEMENT_STATE_META: Record<
  SettlementState,
  { label: string; color: string; timelineColor: string }
> = localizedMeta({
  pending: { label: 'settlementState.pending.label', color: 'gold', timelineColor: 'gray' },
  confirmed: { label: 'settlementState.confirmed.label', color: 'blue', timelineColor: 'blue' },
  settled: { label: 'settlementState.settled.label', color: 'success', timelineColor: 'green' },
  disputed: { label: 'settlementState.disputed.label', color: 'error', timelineColor: 'red' },
});

export const NOTIFICATION_CHANNEL_META: Record<NotificationChannel, { label: string }> = localizedMeta({
  im: { label: 'notificationChannel.im.label' },
  email: { label: 'notificationChannel.email.label' },
  inapp: { label: 'notificationChannel.inapp.label' },
});

export const NOTIFICATION_CHANNELS: readonly NotificationChannel[] = ['im', 'email', 'inapp'];

export interface NotificationEventOption {
  value: string;
  label: string;
}

export const NOTIFICATION_EVENTS: readonly NotificationEventOption[] = localizedMeta([
  { value: 'task.succeeded', label: 'notificationEvent.task.succeeded.label' },
  { value: 'task.failed', label: 'notificationEvent.task.failed.label' },
  { value: 'task.preempted', label: 'notificationEvent.task.preempted.label' },
  { value: 'distribution.delivered', label: 'notificationEvent.distribution.delivered.label' },
  { value: 'distribution.failed', label: 'notificationEvent.distribution.failed.label' },
  { value: 'settlement.confirmed', label: 'notificationEvent.settlement.confirmed.label' },
  { value: 'settlement.disputed', label: 'notificationEvent.settlement.disputed.label' },
  { value: 'credential.expiring', label: 'notificationEvent.credential.expiring.label' },
]);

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

export const MCP_CATEGORY_META: Record<McpCategory, { label: string; color: string }> = localizedMeta({
  code: { label: 'mcpCategory.code.label', color: 'blue' },
  collaboration: { label: 'mcpCategory.collaboration.label', color: 'geekblue' },
  data: { label: 'mcpCategory.data.label', color: 'cyan' },
  business: { label: 'mcpCategory.business.label', color: 'purple' },
  infrastructure: { label: 'mcpCategory.infrastructure.label', color: 'green' },
});

export const MCP_AUTH_META: Record<McpAuthModel, { label: string; hint: string }> = localizedMeta({
  U1: { label: 'mcpAuth.U1.label', hint: 'mcpAuth.U1.hint' },
  U2: { label: 'mcpAuth.U2.label', hint: 'mcpAuth.U2.hint' },
  U3: { label: 'mcpAuth.U3.label', hint: 'mcpAuth.U3.hint' },
  U4: { label: 'mcpAuth.U4.label', hint: 'mcpAuth.U4.hint' },
});

export const MCP_PRIORITY_META: Record<McpPriority, { label: string; color: string }> = localizedMeta({
  P0: { label: 'P0', color: 'red' },
  P1: { label: 'P1', color: 'orange' },
  P2: { label: 'P2', color: 'default' },
});

export const MCP_SENSITIVITY_META: Record<McpSensitivity, { label: string; color: string }> = localizedMeta({
  public: { label: 'mcpSensitivity.public.label', color: 'green' },
  internal: { label: 'mcpSensitivity.internal.label', color: 'blue' },
  confidential: { label: 'mcpSensitivity.confidential.label', color: 'volcano' },
});

export const MCP_TOOL_LEVEL_META: Record<McpToolLevel, { label: string; color: string; hint: string }> = localizedMeta({
  L1: { label: 'mcpToolLevel.L1.label', color: 'green', hint: 'mcpToolLevel.L1.hint' },
  L2: { label: 'mcpToolLevel.L2.label', color: 'orange', hint: 'mcpToolLevel.L2.hint' },
  L3: { label: 'mcpToolLevel.L3.label', color: 'red', hint: 'mcpToolLevel.L3.hint' },
});

export const TOOL_PIN_META: Record<ToolPinnedStatus, { label: string; color: string; hint: string }> = localizedMeta({
  ACTIVE: { label: 'toolPin.ACTIVE.label', color: 'success', hint: 'toolPin.ACTIVE.hint' },
  PENDING: { label: 'toolPin.PENDING.label', color: 'warning', hint: 'toolPin.PENDING.hint' },
  CHANGED: { label: 'toolPin.CHANGED.label', color: 'error', hint: 'toolPin.CHANGED.hint' },
});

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

export const PAT_SCOPE_META: Record<PatScope, { label: string; hint: string }> = localizedMeta({
  'tasks:read': { label: 'patScope.tasks:read.label', hint: 'patScope.tasks:read.hint' },
  'tasks:write': { label: 'patScope.tasks:write.label', hint: 'patScope.tasks:write.hint' },
  'credentials:read': { label: 'patScope.credentials:read.label', hint: 'patScope.credentials:read.hint' },
  'credentials:write': { label: 'patScope.credentials:write.label', hint: 'patScope.credentials:write.hint' },
  'mcp:configure': { label: 'patScope.mcp:configure.label', hint: 'patScope.mcp:configure.hint' },
  'settlements:read': { label: 'patScope.settlements:read.label', hint: 'patScope.settlements:read.hint' },
  'pats:manage': { label: 'patScope.pats:manage.label', hint: 'patScope.pats:manage.hint' },
});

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

export const PAT_STATUS_META: Record<PatStatus, { label: string; color: string }> = localizedMeta({
  active: { label: 'patStatus.active.label', color: 'success' },
  expired: { label: 'patStatus.expired.label', color: 'warning' },
  revoked: { label: 'patStatus.revoked.label', color: 'default' },
});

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
> = localizedMeta({
  delivered: { label: 'isolationResult.delivered.label', color: 'success', hint: 'isolationResult.delivered.hint' },
  failed: { label: 'isolationResult.failed.label', color: 'error', hint: 'isolationResult.failed.hint' },
  blocked: { label: 'isolationResult.blocked.label', color: 'warning', hint: 'isolationResult.blocked.hint' },
});