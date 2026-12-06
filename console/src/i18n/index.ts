import { useSyncExternalStore } from 'react';
import dayjs from 'dayjs';
import 'dayjs/locale/zh-cn';
import 'dayjs/locale/en';
import relativeTime from 'dayjs/plugin/relativeTime';
import { enReviewMessages } from './en-review';
import { enUS } from './en-US';
import { reviewMessages } from './review';
import { zhCN } from './zh-CN';

dayjs.extend(relativeTime);

export type Locale = 'zh-CN' | 'en-US';

export const DEFAULT_LOCALE: Locale = 'zh-CN';

export const LOCALES: ReadonlyArray<{ value: Locale; label: string }> = [
  { value: 'zh-CN', label: '中文' },
  { value: 'en-US', label: 'English' },
];

const LOCALE_STORAGE_KEY = 'tidal.locale.v1';

const dictionaries: Record<Locale, Record<string, string>> = {
  'zh-CN': { ...zhCN, ...reviewMessages },
  'en-US': { ...enUS, ...enReviewMessages },
};

function dayjsLocale(locale: Locale): string {
  return locale === 'en-US' ? 'en' : 'zh-cn';
}

function readStoredLocale(): Locale | null {
  try {
    if (typeof window === 'undefined') return null;
    const stored = window.localStorage.getItem(LOCALE_STORAGE_KEY);
    return stored === 'en-US' || stored === 'zh-CN' ? stored : null;
  } catch {
    // Storage disabled: fall back to the default without breaking rendering.
    return null;
  }
}

let currentLocale: Locale = readStoredLocale() ?? DEFAULT_LOCALE;
dayjs.locale(dayjsLocale(currentLocale));

const listeners = new Set<() => void>();

export function getLocale(): Locale {
  return currentLocale;
}

export function setLocale(locale: Locale): void {
  if (locale === currentLocale) return;
  currentLocale = locale;
  dayjs.locale(dayjsLocale(locale));
  try {
    if (typeof window !== 'undefined') {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
    }
  } catch {
    // Persisting is best-effort; the in-memory locale still applies.
  }
  listeners.forEach((listener) => listener());
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** Re-renders the calling component whenever the locale changes. */
export function useLocale(): Locale {
  return useSyncExternalStore(subscribe, getLocale, () => DEFAULT_LOCALE);
}

/**
 * Turns `label` / `hint` / `description` strings in a metadata table into
 * locale-aware getters. Entries store translation keys; reading `.label`
 * returns the text for the active locale, so existing render sites keep
 * working and update on locale change.
 */
export function localizedMeta<T extends object>(meta: T): T {
  for (const entry of Object.values(meta) as Array<Record<string, unknown>>) {
    if (typeof entry !== 'object' || entry === null) continue;
    for (const field of ['label', 'hint', 'description', 'title', 'name']) {
      const key = entry[field];
      if (typeof key !== 'string') continue;
      Object.defineProperty(entry, field, {
        get: () => t(key),
        enumerable: true,
        configurable: true,
      });
    }
  }
  return meta;
}

/** Locale-aware getters for a flat `Record<string, key>` label map. */
export function localizedMap<T extends Record<string, string>>(map: T): T {
  for (const name of Object.keys(map)) {
    const key = map[name];
    Object.defineProperty(map, name, {
      get: () => t(key),
      enumerable: true,
      configurable: true,
    });
  }
  return map;
}

/** Enum option labels whose wire values stay untranslated (zh value -> localized text). */
const enumLabels: Record<Locale, Record<string, string>> = {
  'zh-CN': {},
  'en-US': {
    结构化摘要: 'Structured summary',
    周报: 'Weekly report',
    巡检清单: 'Inspection checklist',
    技术岗: 'Technical users',
  },
};

/** Translates a display-only enum value, returning the raw value when unmapped. */
export function tEnum(value: string): string {
  return enumLabels[currentLocale][value] ?? value;
}

/** Lightweight translator: supports `{name}` interpolation; missing keys fall back to zh-CN, then the key. */
export function t(key: string, params?: Record<string, string | number>): string {
  const template = dictionaries[currentLocale][key] ?? dictionaries[DEFAULT_LOCALE][key] ?? key;
  if (!params) return template;
  return template.replace(/\{(\w+)\}/g, (match, name: string) =>
    Object.prototype.hasOwnProperty.call(params, name) ? String(params[name]) : match,
  );
}

export { dayjs };
