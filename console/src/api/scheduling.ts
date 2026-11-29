import { apiGet, apiPost, apiPut, toastUnlessSilent } from './client';
import type {
  LiveVolume,
  SchedulingPauseScope,
  SchedulingPauseState,
  SchedulingPolicy,
} from './types';

/** 调度策略控制面（12-scheduling-policy-control §4，platform-admin）。 */
export async function getPolicy(): Promise<SchedulingPolicy> {
  return apiGet<SchedulingPolicy>('/admin/scheduling-policy');
}

export async function updatePolicy(policy: SchedulingPolicy): Promise<SchedulingPolicy> {
  try {
    return await apiPut<SchedulingPolicy>('/admin/scheduling-policy', policy);
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}

/** 实时量级（任意已认证角色可读；页面层再做 admin 守卫）。 */
export async function live(): Promise<LiveVolume> {
  return apiGet<LiveVolume>('/scheduling/live');
}

async function setPaused(
  action: 'pause' | 'resume',
  scope: SchedulingPauseScope,
): Promise<SchedulingPauseState> {
  try {
    return await apiPost<SchedulingPauseState>(`/admin/scheduling/${action}`, scope);
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}

export async function pause(scope: SchedulingPauseScope): Promise<SchedulingPauseState> {
  return setPaused('pause', scope);
}

export async function resume(scope: SchedulingPauseScope): Promise<SchedulingPauseState> {
  return setPaused('resume', scope);
}