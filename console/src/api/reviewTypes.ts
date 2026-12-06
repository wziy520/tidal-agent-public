import { localizedMeta, t } from '../i18n';
import type { TaskEvent, TaskType } from './types';

/**
 * 契约镜像（Spec 15 §1–§3 / 14-product-decisions Q11–Q15）。
 * 后端 DTO 保持 snake_case；日期为 ISO 8601 字符串。
 */

export type RiskLevel = 'high' | 'medium' | 'low';

export type ReviewState = 'pending' | 'adopted' | 'rejected' | 'adopted_edited';

/** 工作台状态筛选；`all` 为全部历史。 */
export type ReviewStateFilter = ReviewState | 'all';

export type ReviewActionKind = 'adopt' | 'reject' | 'adopt_with_edits';

/** 规范化后的分发目标（代码默认 git_push + create_mr）。 */
export interface ReviewDistributionTarget {
  kind: 'git_push' | 'file_sync' | 'webhook' | 'console' | string;
  host?: string | null;
  repo?: string | null;
  branch?: string | null;
  create_mr?: boolean;
  mr_title?: string | null;
  path_prefix?: string | null;
  webhook_url?: string | null;
}

/** 采纳后的分发回执：MR URL / commit / 文件 URI（或失败原因）。 */
export interface ReviewDistributionReceipt {
  distribution_id?: string | null;
  kind?: string | null;
  state: string;
  result_ref?: string | null;
  mr_url?: string | null;
  commit?: string | null;
  uri?: string | null;
  error?: string | null;
  attempts?: number;
  target?: ReviewDistributionTarget | null;
}

/** 产物级待审条目：一产物一卡片（Q11）。 */
export interface ReviewItem {
  id: string;
  task_id: string;
  tenant_id: string;
  owner_uid: string;
  title: string;
  task_type: TaskType;
  artifact_uri: string | null;
  /** unified diff 或产物摘要，用于卡片预览。 */
  diff_summary: string;
  /** 文档类产物的预览文本；代码类为 null。 */
  document_preview: string | null;
  ai_self_review: string;
  risk_level: RiskLevel;
  review_state: ReviewState;
  created_at: string;
  updated_at?: string;
  /** 后端兼容别名：与 review_state 同值（ReviewQueueItemRead.state）。 */
  state?: ReviewState;
  adopted_at: string | null;
  rejected_at?: string | null;
  rejection_feedback?: string | null;
  /** 采纳将触发的分发目标（含默认 MR）。 */
  distribution?: ReviewDistributionTarget[];
  /** 采纳后的分发回执（MR/commit/文件 URI）。 */
  distribution_receipt?: ReviewDistributionReceipt[];
}

export interface ReviewArtifact {
  name?: string;
  path?: string;
  kind?: string;
  size?: number;
  sha256?: string;
  [key: string]: unknown;
}

export interface ReviewRiskFlag {
  code: string;
  level: RiskLevel;
  message: string;
}

/** GET /review/{task_id}：卡片 + 任务上下文/步骤/产物/风险依据。 */
export interface ReviewDetail extends ReviewItem {
  task: Record<string, unknown>;
  artifacts: ReviewArtifact[];
  steps: TaskEvent[];
  risk_flags: ReviewRiskFlag[];
  edited_artifact?: string | null;
}

/** POST /review/{task_id}/{adopt|reject|adopt-with-edits} 的响应。 */
export interface ReviewAction {
  task_id: string;
  action: ReviewActionKind;
  review_state: ReviewState;
  adopted_at: string | null;
  /** 分发记录（原始 DistributionRecord）。 */
  distribution?: Record<string, unknown>[];
  /** 分发回执（MR URL / commit / 文件 URI）。 */
  distribution_receipt?: ReviewDistributionReceipt[];
  /** 仅 reject 且 rerun=true 时返回：附反馈重跑的新任务。 */
  rerun_task_id?: string | null;
  /** 仅 reject 时回显反馈。 */
  feedback?: string | null;
  /** 编辑产物采纳标记（后端 _decision_payload.edited）。 */
  edited?: boolean;
  /** 采纳后是否已发送 IM/站内通知。 */
  notified?: boolean;
}

export interface ReviewListQuery {
  state?: ReviewStateFilter;
  risk?: RiskLevel;
  page?: number;
  limit?: number;
}

export type ReviewSort = 'risk' | 'created';

export const RISK_ORDER: Record<RiskLevel, number> = { high: 0, medium: 1, low: 2 };

/**
 * 风险徽标配色：前景/背景对均 ≥ 4.5:1（WCAG AA）。
 * 不使用 antd 浅色 Tag 预设（中/低风险仅 3.3:1）。
 */
export const RISK_META: Record<RiskLevel, { label: string; fg: string; bg: string }> = localizedMeta({
  high: { label: 'reviewRisk.high.label', fg: '#a8071a', bg: '#fff1f0' },
  medium: { label: 'reviewRisk.medium.label', fg: '#ad4e00', bg: '#fff7e6' },
  low: { label: 'reviewRisk.low.label', fg: '#237804', bg: '#f6ffed' },
});

/** 驳回按钮前景色（白底 5.57:1，替代 antd danger 的 3.27:1）。 */
export const DANGER_TEXT_COLOR = '#cf1322';

/** 审核页次级文本（白底 7.0:1，替代 colorTextSecondary 的 3.31:1）。 */
export const SECONDARY_TEXT_COLOR = '#595959';

export const REVIEW_STATE_META: Record<ReviewState, { label: string; color: string }> = localizedMeta({
  pending: { label: 'reviewState.pending.label', color: 'blue' },
  adopted: { label: 'reviewState.adopted.label', color: 'success' },
  rejected: { label: 'reviewState.rejected.label', color: 'default' },
  adopted_edited: { label: 'reviewState.adopted_edited.label', color: 'purple' },
});

/**
 * Defensive lookup for review_state coming from a newer backend.
 *
 * The workbench must never crash (or render `undefined`) when a server emits
 * a state outside this build's union; the raw value is shown with the neutral
 * style instead.  This closes the D-track “审核状态越界” residual.
 */
export function reviewStateMeta(state: string | null | undefined): {
  label: string;
  color: string;
} {
  if (state && state in REVIEW_STATE_META) {
    return REVIEW_STATE_META[state as ReviewState];
  }
  return { label: state ? t('reviewState.unknown', { state }) : t('reviewState.pending.label'), color: 'default' };
}

/** 风险优先（high→medium→low）或以产物时间倒序；纯函数便于测试。 */
export function sortReviewItems(
  items: readonly ReviewItem[],
  sort: ReviewSort = 'risk',
): ReviewItem[] {
  const copy = [...items];
  if (sort === 'created') {
    return copy.sort((a, b) => b.created_at.localeCompare(a.created_at));
  }
  return copy.sort(
    (a, b) =>
      RISK_ORDER[a.risk_level] - RISK_ORDER[b.risk_level] ||
      b.created_at.localeCompare(a.created_at),
  );
}

/* ------------------------------------------------------------------ */
/* 用户度量反馈（Spec 15 §2）                                          */
/* ------------------------------------------------------------------ */

export interface FeedbackRecord {
  id: string;
  owner_uid: string;
  task_id: string;
  tenant_id: string;
  time_saved_hours: number | null;
  quality_rating: number | null;
  usefulness: number | null;
  suggestions: string;
  created_at: string;
}

/**
 * POST /tasks/{task_id}/feedback 请求体。
 * 后端只要求「至少一个度量或建议」，控制台可逐项提交；UI 仍引导填写
 * 人时 + 两项评分，以保证价值度量质量。
 */
export interface FeedbackCreate {
  time_saved_hours?: number;
  quality_rating?: number;
  usefulness?: number;
  suggestions?: string;
}

/* ------------------------------------------------------------------ */
/* 度量与 showback（Spec 15 §3）                                       */
/* ------------------------------------------------------------------ */

export interface AdoptionTrendPoint {
  /** YYYY-MM-DD */
  date: string;
  adoption_rate: number;
  adopted: number;
  rejected: number;
}

export interface AdoptionMetrics {
  period: string;
  /** null/undefined 表示全局（platform-admin 未指定租户）。 */
  tenant_id?: string | null;
  adopted: number;
  rejected: number;
  pending?: number;
  decided?: number;
  /** adopted / (adopted + rejected)，0..1。 */
  adoption_rate: number;
  /** 已交付产物数（SUCCEEDED 且有 result_uri），Q3 北极星分母。 */
  delivered?: number;
  /** adopted / delivered，0..1。 */
  delivery_adoption_rate?: number;
  trend: AdoptionTrendPoint[];
}

export interface ValueByType {
  task_type: TaskType;
  tasks: number;
  hours_saved: number;
}

export interface ValueMetrics {
  period: string;
  tenant_id?: string | null;
  /** 节省人时 = Σ(系数初估 + 用户反馈校准)。 */
  time_saved_hours: number;
  /** 后端同义字段（hours_saved = time_saved_hours）。 */
  hours_saved?: number;
  task_count: number;
  succeeded_count?: number;
  adopted_count?: number;
  coefficient_hours?: number;
  feedback_hours?: number;
  feedback_tasks?: number;
  quality_avg: number;
  usefulness_avg: number;
  feedback_count: number;
  /** 仅采纳产物贡献的人时（Q3：驳回不计入）。 */
  adopted_task_count?: number;
  adopted_hours_saved?: number;
  candidate_hours_saved?: number;
  by_task_type?: ValueByType[];
}

export interface DepartmentShowback {
  department: string;
  tenant_count: number;
  task_count: number;
  adopted: number;
  adoption_rate: number;
  time_saved_hours: number;
  quality_avg: number;
}

export interface ShowbackRow {
  tenant_id: string;
  org_unit_id: string;
  task_count: number;
  succeeded_count: number;
  tokens: number;
  cpu_hours: number;
  hours_saved: number;
  adopted: number;
  rejected: number;
  adoption_rate: number;
  quality_avg: number;
}

export interface ShowbackTotals {
  task_count: number;
  succeeded_count: number;
  tokens: number;
  cpu_hours: number;
  hours_saved: number;
  adopted: number;
  rejected: number;
  adoption_rate: number;
  quality_avg: number;
}

export interface ShowbackMetrics {
  period: string;
  departments: DepartmentShowback[];
  trend: AdoptionTrendPoint[];
  rows?: ShowbackRow[];
  totals?: ShowbackTotals;
}

/** 看板页面聚合视图：由 adoption/value/showback 三个端点合并。 */
export interface MetricsSummary {
  adoption: AdoptionMetrics;
  value: ValueMetrics;
  showback: ShowbackMetrics;
}