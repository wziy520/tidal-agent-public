import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import * as notificationsApi from '../api/notifications';
import { queryKeys } from '../api/queryKeys';
import type { NotificationPreferenceUpdate } from '../api/types';
import { shouldRetry } from './queryPolicy';

export function useNotificationPreferences() {
  return useQuery({
    queryKey: queryKeys.notifications.preferences,
    queryFn: notificationsApi.getPreferences,
    staleTime: 30_000,
    retry: shouldRetry,
  });
}

export function useUpdateNotificationPreferences() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload: NotificationPreferenceUpdate) =>
      notificationsApi.updatePreferences(payload),
    onSuccess: (preference) => {
      queryClient.setQueryData(queryKeys.notifications.preferences, preference);
    },
  });
}