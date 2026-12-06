import { useEffect, useMemo, useRef } from 'react';
import { Collapse, Form, Input, InputNumber, Select, Switch, Typography } from 'antd';
import type { Rule } from 'antd/es/form';
import type { NamePath } from 'antd/es/form/interface';
import type { TemplateParamField, TemplateParamSchema } from '../../api/types';
import { t, tEnum } from '../../i18n';
import { FileField } from './fields/FileField';
import { JsonFallbackField } from './fields/JsonFallbackField';

export interface ParamFormRendererProps {
  schema: TemplateParamSchema;
  namePrefix?: string;
  disabled?: boolean;
  onSchemaError?: (errors: string[]) => void;
}

const URI_PATTERN = /^(https?|s3|oss|gs):\/\//i;

function isUnsupported(field: TemplateParamField): boolean {
  if (field.type === 'object') return true;
  if (field.type === 'array' && field.items?.type !== 'string') return true;
  if (field['ui:widget'] === 'json') return true;
  return false;
}

function buildRules(field: TemplateParamField, required: boolean): Rule[] {
  const rules: Rule[] = [];
  if (required) rules.push({ required: true, message: t('form.required') });
  if (field.type === 'string') {
    if (field.minLength) {
      rules.push({ min: field.minLength, message: t('form.minLength', { n: field.minLength }) });
    }
    if (field.maxLength) {
      rules.push({ max: field.maxLength, message: t('form.maxLength', { n: field.maxLength }) });
    }
    if (field.enum) {
      rules.push({ type: 'enum', enum: field.enum, message: t('form.invalidEnum') });
    }
    if (field.format === 'uri') {
      rules.push({
        validator: async (_rule, value: unknown) => {
          if (value === undefined || value === null || value === '') return;
          if (!URI_PATTERN.test(String(value))) throw new Error(t('form.invalidUrl'));
        },
      });
    }
  }
  if (field.type === 'number' || field.type === 'integer') {
    if (field.type === 'integer') {
      rules.push({ type: 'integer', message: t('form.integer') });
    }
    if (field.minimum !== undefined) {
      rules.push({ type: 'number', min: field.minimum, message: t('form.min', { min: field.minimum }) });
    }
    if (field.maximum !== undefined) {
      rules.push({ type: 'number', max: field.maximum, message: t('form.max', { max: field.maximum }) });
    }
    if (field.multipleOf !== undefined) {
      const multiple = field.multipleOf;
      rules.push({
        validator: async (_rule, value: unknown) => {
          if (typeof value !== 'number' || value % multiple === 0) return;
          throw new Error(t('form.multipleOf', { n: multiple }));
        },
      });
    }
  }
  if (field.type === 'array') {
    const maxItems = field['ui:options']?.maxItems;
    if (maxItems !== undefined) {
      rules.push({ type: 'array', max: maxItems, message: t('form.maxItems', { n: maxItems }) });
    }
    rules.push({
      validator: async (_rule, value: unknown) => {
        if (!Array.isArray(value) || value.length === 0) return;
        if (new Set(value).size !== value.length) throw new Error(t('form.noDuplicate'));
        if (field.items?.enum) {
          const allowed = new Set(field.items.enum);
          const invalid = value.some((item) => !allowed.has(String(item)));
          if (invalid) throw new Error(t('form.invalidEnum'));
        }
      },
    });
  }
  return rules;
}

interface ArrayTextFieldProps {
  id?: string;
  value?: string[];
  onChange?: (value: string[]) => void;
  disabled?: boolean;
  'aria-label'?: string;
}

function ArrayTextField({ id, value, onChange, disabled, 'aria-label': ariaLabel }: ArrayTextFieldProps) {
  const list = Array.isArray(value) ? value : [];
  return (
    <Input.TextArea
      id={id}
      aria-label={ariaLabel}
      disabled={disabled}
      value={list.join('\n')}
      autoSize={{ minRows: 2, maxRows: 6 }}
      onChange={(event) => {
        const next = event.target.value
          .split('\n')
          .map((line) => line.trim())
          .filter((line) => line.length > 0);
        onChange?.(Array.from(new Set(next)));
      }}
    />
  );
}

function controlElement(field: TemplateParamField, label: string, disabled: boolean) {
  if (isUnsupported(field)) {
    return <JsonFallbackField disabled={disabled} aria-label={t('form.json')} />;
  }
  if (field['ui:widget'] === 'file') {
    return (
      <FileField
        disabled={disabled}
        accept={field['ui:options']?.accept}
        maxSizeMB={field['ui:options']?.maxSizeMB}
        maxItems={field['ui:options']?.maxItems}
      />
    );
  }
  if (field.type === 'boolean') return <Switch disabled={disabled} />;
  if (field.type === 'number' || field.type === 'integer') {
    return (
      <InputNumber
        disabled={disabled}
        style={{ width: '100%' }}
        step={field.multipleOf ?? 1}
        precision={field.type === 'integer' ? 0 : undefined}
      />
    );
  }
  if (field.type === 'array') {
    return <ArrayTextField disabled={disabled} aria-label={label} />;
  }
  if (field.enum) {
    return (
      <Select
        disabled={disabled}
        allowClear
        options={field.enum.map((option) => ({ value: option, label: tEnum(option) }))}
      />
    );
  }
  if (field['ui:widget'] === 'textarea') {
    return <Input.TextArea disabled={disabled} autoSize={{ minRows: 3, maxRows: 10 }} />;
  }
  return <Input disabled={disabled} />;
}

export function ParamFormRenderer({
  schema,
  namePrefix = 'params',
  disabled = false,
  onSchemaError,
}: ParamFormRendererProps) {
  const callbackRef = useRef(onSchemaError);
  callbackRef.current = onSchemaError;

  const entries = useMemo(() => Object.entries(schema.properties), [schema]);
  const unsupportedKeys = useMemo(
    () => entries.filter(([, field]) => isUnsupported(field)).map(([key]) => key),
    [entries],
  );

  useEffect(() => {
    if (unsupportedKeys.length > 0) callbackRef.current?.(unsupportedKeys);
  }, [unsupportedKeys]);

  const renderItem = (key: string, field: TemplateParamField) => {
    const required = schema.required.includes(key);
    const label = field.title ?? key;
    const name: NamePath = [...namePrefix.split('.'), key];
    const unsupported = isUnsupported(field);
    return (
      <Form.Item
        key={key}
        name={name}
        label={label}
        required={required}
        rules={buildRules(field, required)}
        valuePropName={field.type === 'boolean' ? 'checked' : 'value'}
        extra={
          unsupported ? (
            <Typography.Text type="warning" style={{ fontSize: 12 }}>
              {t('form.unsupported')}
            </Typography.Text>
          ) : field.description ? (
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {field.description}
            </Typography.Text>
          ) : null
        }
      >
        {controlElement(field, label, disabled)}
      </Form.Item>
    );
  };

  const basic = entries.filter(([, field]) => field['ui:group'] !== 'advanced');
  const advanced = entries.filter(([, field]) => field['ui:group'] === 'advanced');

  return (
    <>
      {basic.map(([key, field]) => renderItem(key, field))}
      {advanced.length > 0 ? (
        <Collapse
          ghost
          items={[
            {
              key: 'advanced',
              label: t('wizard.advancedParams'),
              forceRender: true,
              children: (
                <div>
                  {advanced.map(([key, field]) => renderItem(key, field))}
                </div>
              ),
            },
          ]}
        />
      ) : null}
    </>
  );
}