import dayjs from 'dayjs';
import 'dayjs/locale/zh-cn';
import relativeTime from 'dayjs/plugin/relativeTime';
import { reviewMessages } from './review';
import { zhCN } from './zh-CN';

const messages: Record<string, string> = { ...zhCN, ...reviewMessages };

dayjs.extend(relativeTime);
dayjs.locale('zh-cn');

export const DEFAULT_LOCALE = 'zh-CN';

/** 轻量 translator：支持 `{name}` 插值；缺失 key 返回 key 本身并留出英文扩展位。 */
export function t(key: string, params?: Record<string, string | number>): string {
  const template = messages[key] ?? key;
  if (!params) return template;
  return template.replace(/\{(\w+)\}/g, (match, name: string) =>
    Object.prototype.hasOwnProperty.call(params, name) ? String(params[name]) : match,
  );
}

export { dayjs };