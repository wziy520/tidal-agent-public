import dayjs from 'dayjs';
import { t } from '../i18n';

export const DATETIME_FORMAT = 'YYYY-MM-DD HH:mm:ss';
export const TIME_FORMAT = 'HH:mm:ss';

export function formatDateTime(value: string | null | undefined): string {
  if (!value) return '—';
  const parsed = dayjs(value);
  return parsed.isValid() ? parsed.format(DATETIME_FORMAT) : '—';
}

export function formatTime(value: string | null | undefined): string {
  if (!value) return '—';
  const parsed = dayjs(value);
  return parsed.isValid() ? parsed.format(TIME_FORMAT) : '—';
}

export function formatDate(value: string | null | undefined): string {
  if (!value) return '—';
  const parsed = dayjs(value);
  return parsed.isValid() ? parsed.format('YYYY-MM-DD') : '—';
}

export function formatRelative(value: string | null | undefined, fallback = '—'): string {
  if (!value) return fallback;
  const parsed = dayjs(value);
  if (!parsed.isValid()) return fallback;
  const diffSeconds = dayjs().diff(parsed, 'second');
  if (diffSeconds >= 0 && diffSeconds < 45) return t('time.justNow');
  return parsed.fromNow();
}

/** 毫秒时长 → HH:mm:ss（倒计时展示）。负数归零。 */
export function formatDuration(ms: number): string {
  const totalSeconds = Math.max(0, Math.floor(ms / 1000));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  return [hours, minutes, seconds].map((part) => String(part).padStart(2, '0')).join(':');
}

/** 下一个潮汐窗口结束前 2 小时的默认截止时间（窗口 20:00–08:00，Asia/Shanghai）。 */
export function defaultDeadlineFrom(now: Date = new Date()): string {
  const current = dayjs(now);
  const hour = current.hour();
  let windowEnd = current.hour(8).minute(0).second(0).millisecond(0);
  if (hour >= 20) {
    windowEnd = current.add(1, 'day').hour(8).minute(0).second(0).millisecond(0);
  } else if (hour < 8) {
    windowEnd = current.hour(8).minute(0).second(0).millisecond(0);
  } else {
    windowEnd = current.hour(20).minute(0).second(0).millisecond(0).add(12, 'hour');
  }
  const candidate = windowEnd.subtract(2, 'hour');
  const minimum = current.add(10, 'minute');
  if (candidate.isAfter(minimum)) return candidate.toISOString();
  if (windowEnd.isAfter(minimum)) return windowEnd.toISOString();
  return current.add(2, 'hour').toISOString();
}

export function toIsoString(value: dayjs.Dayjs | null | undefined): string | null {
  if (!value || !value.isValid()) return null;
  return value.toISOString();
}