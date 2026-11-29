/**
 * 通知适配层：App 内用 AntD App.useApp() 注入 handler，避免静态 message 脱离主题上下文。
 * 测试可 spyOn(notify, 'error')；未注入时静默降级（不允许组件直接 import message）。
 */

export type NotifyLevel = 'success' | 'error' | 'warning' | 'info';

export type NotifyHandler = (level: NotifyLevel, message: string, description?: string) => void;

let handler: NotifyHandler | null = null;

export const notify = {
  setHandler(next: NotifyHandler | null): void {
    handler = next;
  },
  success(message: string, description?: string): void {
    handler?.('success', message, description);
  },
  error(message: string, description?: string): void {
    handler?.('error', message, description);
  },
  warning(message: string, description?: string): void {
    handler?.('warning', message, description);
  },
  info(message: string, description?: string): void {
    handler?.('info', message, description);
  },
  clear(): void {
    handler = null;
  },
};

export function isAbortError(error: unknown): boolean {
  return error instanceof Error && error.name === 'AbortError';
}