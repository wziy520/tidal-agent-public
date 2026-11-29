import { STATE_META, TASK_STATES, type TaskState } from '../../api/types';

export { TASK_STATES };

export const TASK_STATE_LABELS: Record<TaskState, string> = Object.fromEntries(
  TASK_STATES.map((state) => [state, STATE_META[state].label]),
) as Record<TaskState, string>;