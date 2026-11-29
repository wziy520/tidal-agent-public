import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import dayjs from 'dayjs';
import { buildQuery } from '../src/api/client';
import { RelativeTime } from '../src/components/common/RelativeTime';
import { tokenStore } from '../src/auth/tokenStore';
import { stripAnsi } from '../src/utils/ansi';
import {
  defaultDeadlineFrom,
  formatDateTime,
  formatDuration,
  formatRelative,
} from '../src/utils/datetime';
import { formatBytes, formatNumber, formatPercent, safeRatio, truncateMiddle } from '../src/utils/format';
import {
  clearDraft,
  createDraft,
  createUuid,
  loadDraft,
  rotateDraft,
  saveDraft,
} from '../src/utils/idempotency';

describe('工具函数与令牌存储', () => {
  it('UUID 幂等键符合 v4 格式且唯一', () => {
    const first = createUuid();
    const second = createUuid();
    expect(first).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
    expect(first).not.toBe(second);
  });

  it('草稿在 sessionStorage 中复用同一幂等键，轮换后变化', () => {
    const draft = createDraft();
    saveDraft(draft);
    expect(loadDraft().idempotency_key).toBe(draft.idempotency_key);
    const rotated = rotateDraft();
    expect(rotated.idempotency_key).not.toBe(draft.idempotency_key);
    clearDraft();
    expect(loadDraft().idempotency_key).not.toBe(rotated.idempotency_key);
  });

  it('令牌存储维护内存 access token、过期判断与清理', () => {
    tokenStore.setSession({
      access_token: 'access',
      refresh_token: 'refresh',
      expires_in: 3600,
      user: { uid: 'u', tenantId: 't', role: 'employee', displayName: '员工' },
    });
    expect(tokenStore.accessToken).toBe('access');
    expect(tokenStore.isExpired()).toBe(false);
    expect(tokenStore.getRefreshToken()).toBe('refresh');
    tokenStore.clear();
    expect(tokenStore.isExpired()).toBe(true);
    expect(tokenStore.hasRefreshToken()).toBe(false);
  });

  it('字节/数字/百分比格式化', () => {
    expect(formatBytes(512)).toBe('512 B');
    expect(formatBytes(12_480)).toBe('12 KB');
    expect(formatBytes(1_048_576)).toBe('1.0 MB');
    expect(formatBytes(Number.NaN)).toBe('—');
    expect(formatNumber(18400000)).toBe('18,400,000');
    expect(formatPercent(0.284)).toBe('28%');
    expect(safeRatio(1.4)).toBe(1);
    expect(safeRatio(-0.2)).toBe(0);
    expect(truncateMiddle('abcdefghijklmnopqrstuvwxyz', 4, 4)).toBe('abcd…wxyz');
  });

  it('中文时间格式与相对时间', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-11-22T12:00:00.000Z'));
    expect(formatDateTime('2026-11-22T00:00:00.000Z')).toMatch(/^2026-11-2[12] \d{2}:00:00$/);
    expect(formatDateTime(null)).toBe('—');
    expect(formatRelative(new Date(Date.now() - 10_000).toISOString())).toBe('刚刚');
    expect(formatDuration(7_265_000)).toBe('02:01:05');
    expect(formatDuration(-1000)).toBe('00:00:00');
    vi.useRealTimers();
  });

  it('默认截止时间始终晚于当前 5 分钟以上', () => {
    const deadline = dayjs(defaultDeadlineFrom());
    expect(deadline.isAfter(dayjs().add(5, 'minute'))).toBe(true);
  });

  it('查询字符串跳过空值', () => {
    expect(buildQuery({ page: 2, state: undefined, q: '', type: 'doc' })).toBe('?page=2&type=doc');
    expect(buildQuery({})).toBe('');
  });

  it('ANSI 控制序列剥离后保留文本', () => {
    expect(stripAnsi('\u001b[31merror\u001b[0m ok')).toBe('error ok');
  });

  it('RelativeTime 空值展示 fallback', () => {
    render(<RelativeTime value={null} fallback="未记录" />);
    expect(screen.getByText('未记录')).toBeInTheDocument();
  });
});