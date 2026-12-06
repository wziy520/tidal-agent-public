import { Select } from 'antd';
import { GlobalOutlined } from '@ant-design/icons';
import { LOCALES, setLocale, t, useLocale, type Locale } from '../../i18n';

export interface LanguageSwitcherProps {
  className?: string;
}

/** Locale selector; the choice is persisted and re-renders the whole shell. */
export function LanguageSwitcher({ className }: LanguageSwitcherProps) {
  const locale = useLocale();
  return (
    <Select<Locale>
      size="small"
      value={locale}
      onChange={(value) => setLocale(value)}
      aria-label={t('locale.switch')}
      className={className}
      suffixIcon={<GlobalOutlined aria-hidden="true" />}
      options={LOCALES.map(({ value, label }) => ({ value, label }))}
    />
  );
}