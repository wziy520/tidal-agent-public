import type { Dayjs } from 'dayjs';
import type { ClearanceLevel, DistributionKind, TaskType } from '../../api/types';

/** 向导内的 MCP 工具调用草稿：args 以 JSON 文本编辑，提交时解析为对象。 */
export interface WizardMcpToolFormValue {
  connector_id: string;
  tool: string;
  args_json: string;
}

export interface WizardFormValues {
  title: string;
  task_type: TaskType;
  template_id?: string;
  /** Workflow catalogue submission (Spec 13 §7). */
  workflow_id?: string;
  data_level?: ClearanceLevel;
  reviewer_uid?: string;
  params: Record<string, unknown>;
  deadline: Dayjs | null;
  priority: number;
  /** §13 结果分发：随 Task.params.distribution 提交，不可变快照。 */
  distribution_kind?: DistributionKind;
  distribution_host?: string;
  distribution_repo?: string;
  distribution_branch?: string;
  distribution_create_mr?: boolean;
  distribution_mr_title?: string;
  distribution_path_prefix?: string;
  distribution_webhook_url?: string;
  /** E6a：Task.params.mcp_tools（connector 属本人 + tool ∈ allowed_tools）。 */
  mcp_tools?: WizardMcpToolFormValue[];
  mcp_draft_connector?: string;
  mcp_draft_tool?: string;
  mcp_draft_args?: string;
  context_refs?: string[];
}

export const WIZARD_STEP_COUNT = 6;