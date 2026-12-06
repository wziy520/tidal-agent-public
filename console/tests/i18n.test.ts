import { afterEach, describe, expect, it } from 'vitest';
import { enReviewMessages } from '../src/i18n/en-review';
import { enUS } from '../src/i18n/en-US';
import { getLocale, setLocale, t } from '../src/i18n';
import { reviewMessages } from '../src/i18n/review';
import { zhCN } from '../src/i18n/zh-CN';

const zhKeys = new Set([...Object.keys(zhCN), ...Object.keys(reviewMessages)]);
const enKeys = new Set([...Object.keys(enUS), ...Object.keys(enReviewMessages)]);

describe('i18n dictionaries', () => {
  afterEach(() => setLocale('zh-CN'));

  it('en-US defines every zh-CN key and nothing else', () => {
    expect([...zhKeys].filter((key) => !enKeys.has(key))).toEqual([]);
    expect([...enKeys].filter((key) => !zhKeys.has(key))).toEqual([]);
  });

  it('switching locale changes translations immediately', () => {
    setLocale('en-US');
    expect(getLocale()).toBe('en-US');
    expect(t('nav.tasks')).toBe('Tasks');

    setLocale('zh-CN');
    expect(t('nav.tasks')).toBe('任务');
  });

  it('interpolates parameters in both locales', () => {
    setLocale('en-US');
    expect(t('common.total', { total: 7 })).toBe('7 total');
    setLocale('zh-CN');
    expect(t('common.total', { total: 7 })).toBe('共 7 条');
  });

  it('falls back to the key for unknown entries', () => {
    expect(t('does.not.exist')).toBe('does.not.exist');
  });
});