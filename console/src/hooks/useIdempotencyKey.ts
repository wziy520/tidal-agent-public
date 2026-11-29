import { useCallback, useState } from 'react';
import { loadDraft, rotateDraft, type TaskDraft } from '../utils/idempotency';

/** 进入向导生成一次 UUID；仅提交成功/显式新建草稿后轮换（05-console §9.4）。 */
export function useIdempotencyKey(): { idempotencyKey: string; rotate: () => void; draftId: string } {
  const [draft, setDraft] = useState<TaskDraft>(() => loadDraft());
  const rotate = useCallback(() => {
    setDraft(rotateDraft());
  }, []);
  return { idempotencyKey: draft.idempotency_key, draftId: draft.draft_id, rotate };
}