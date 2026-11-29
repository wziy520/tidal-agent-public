import { useState } from 'react';
import { Input, Typography } from 'antd';
import { t } from '../../../i18n';

export interface JsonFallbackFieldProps {
  id?: string;
  value?: unknown;
  onChange?: (value: unknown) => void;
  disabled?: boolean;
  placeholder?: string;
  'aria-label'?: string;
}

function stringify(value: unknown): string {
  if (value === undefined || value === null) return '';
  if (typeof value === 'object') return JSON.stringify(value, null, 2);
  return String(value);
}

/** 未支持 schema 的降级编辑：JSON 文本域，非法内容不写回表单并就地报错。 */
export function JsonFallbackField({
  id,
  value,
  onChange,
  disabled = false,
  placeholder,
  'aria-label': ariaLabel,
}: JsonFallbackFieldProps) {
  const [text, setText] = useState(() => stringify(value));
  const [error, setError] = useState<string | null>(null);

  const commit = (raw: string): void => {
    if (raw.trim() === '') {
      setError(null);
      onChange?.(undefined);
      return;
    }
    try {
      const parsed: unknown = JSON.parse(raw);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        setError(t('form.jsonNotObject'));
        return;
      }
      setError(null);
      onChange?.(parsed);
    } catch {
      setError(t('form.jsonInvalid'));
    }
  };

  return (
    <div>
      <Input.TextArea
        id={id}
        aria-label={ariaLabel ?? t('form.json')}
        value={text}
        disabled={disabled}
        placeholder={placeholder ?? '{\n  "key": "value"\n}'}
        autoSize={{ minRows: 3, maxRows: 10 }}
        onChange={(event) => {
          setText(event.target.value);
          if (error) setError(null);
        }}
        onBlur={(event) => commit(event.target.value)}
        status={error ? 'error' : undefined}
      />
      {error ? (
        <Typography.Text type="danger" role="alert" style={{ fontSize: 12 }}>
          {error}
        </Typography.Text>
      ) : null}
    </div>
  );
}