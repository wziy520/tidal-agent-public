import { apiGet, apiPut, toastUnlessSilent } from './client';
import type { NotificationPreference, NotificationPreferenceUpdate } from './types';

/** 通知偏好（01a §13.3，按 uid）。 */
export async function getPreferences(): Promise<NotificationPreference> {
  return apiGet<NotificationPreference>('/notifications/preferences');
}

export async function updatePreferences(
  payload: NotificationPreferenceUpdate,
): Promise<NotificationPreference> {
  try {
    return await apiPut<NotificationPreference>('/notifications/preferences', payload);
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}