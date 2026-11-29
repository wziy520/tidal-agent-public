/** UUID 幂等键生成与草稿会话存储（01a §9 提交幂等；05-console §9.4）。 */

export interface TaskDraft {
  draft_id: string;
  idempotency_key: string;
  created_at: string;
}

const STORAGE_KEY = 'tidal.draft.v1';

export function createUuid(): string {
  const cryptoObj = typeof globalThis.crypto !== 'undefined' ? globalThis.crypto : undefined;
  if (cryptoObj && typeof cryptoObj.randomUUID === 'function') {
    return cryptoObj.randomUUID();
  }
  // RFC 4122 v4 fallback（仅用于不支持 randomUUID 的旧浏览器/jsdom）
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (char) => {
    const random = (Math.random() * 16) | 0;
    const value = char === 'x' ? random : (random & 0x3) | 0x8;
    return value.toString(16);
  });
}

export function createDraft(): TaskDraft {
  return {
    draft_id: createUuid(),
    idempotency_key: createUuid(),
    created_at: new Date().toISOString(),
  };
}

function readStorage(): Storage | null {
  try {
    return typeof window !== 'undefined' ? window.sessionStorage : null;
  } catch {
    return null;
  }
}

export function loadDraft(): TaskDraft {
  const storage = readStorage();
  const raw = storage?.getItem(STORAGE_KEY);
  if (raw) {
    try {
      const parsed = JSON.parse(raw) as Partial<TaskDraft>;
      if (typeof parsed.idempotency_key === 'string' && parsed.idempotency_key.length > 0) {
        return {
          draft_id: typeof parsed.draft_id === 'string' ? parsed.draft_id : createUuid(),
          idempotency_key: parsed.idempotency_key,
          created_at: typeof parsed.created_at === 'string' ? parsed.created_at : new Date().toISOString(),
        };
      }
    } catch {
      // 损坏的草稿直接丢弃并重建
    }
  }
  const draft = createDraft();
  saveDraft(draft);
  return draft;
}

export function saveDraft(draft: TaskDraft): void {
  try {
    readStorage()?.setItem(STORAGE_KEY, JSON.stringify(draft));
  } catch {
    // 隐私模式/配额满时降级为内存幂等键，不阻塞提交
  }
}

export function clearDraft(): void {
  try {
    readStorage()?.removeItem(STORAGE_KEY);
  } catch {
    // ignore
  }
}

/** 提交成功后轮换幂等键，避免下一次任务复用旧键。 */
export function rotateDraft(): TaskDraft {
  clearDraft();
  const draft = createDraft();
  saveDraft(draft);
  return draft;
}