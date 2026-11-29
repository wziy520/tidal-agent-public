import { apiGet, apiPost } from './client';

/** 工作流审批门（approval_gate）：签署/驳回。 */

export interface TaskApproval {
  approval_id: string;
  task_id: string;
  action: string;
  args_hash: string;
  policy: string;
  note: string;
  required: number;
  state: 'pending' | 'approved' | 'rejected';
  approvers: string[];
  approved_by: string[];
  signed_by_me: boolean;
  can_sign: boolean;
  expires_at: string;
  created_at: string;
}

export async function list(taskId: string): Promise<TaskApproval[]> {
  return apiGet<TaskApproval[]>(
    `/tasks/${encodeURIComponent(taskId)}/approvals`,
  );
}

export async function approve(
  taskId: string,
  approvalId: string,
): Promise<TaskApproval> {
  return apiPost<TaskApproval>(
    `/tasks/${encodeURIComponent(taskId)}/approvals/${encodeURIComponent(approvalId)}/approve`,
    {},
  );
}

export async function reject(
  taskId: string,
  approvalId: string,
): Promise<TaskApproval> {
  return apiPost<TaskApproval>(
    `/tasks/${encodeURIComponent(taskId)}/approvals/${encodeURIComponent(approvalId)}/reject`,
    {},
  );
}