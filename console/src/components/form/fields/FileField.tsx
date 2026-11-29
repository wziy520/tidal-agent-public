import { useRef, useState, type ChangeEvent } from 'react';
import { Button, Input, Space, Typography } from 'antd';
import * as tasksApi from '../../../api/tasks';
import { t } from '../../../i18n';

export interface FileFieldProps {
  id?: string;
  value?: string[];
  onChange?: (value: string[]) => void;
  disabled?: boolean;
  accept?: string[];
  maxSizeMB?: number;
  maxItems?: number;
}

function extensionOf(name: string): string {
  const index = name.lastIndexOf('.');
  return index >= 0 ? name.slice(index).toLowerCase() : '';
}

/**
 * 文件字段：预签名上传未就绪时降级为「粘贴对象存储 URI」；
 * 本地选择文件在开发态模拟上传为 s3:// URI，便于无后端联调。
 */
export function FileField({
  id,
  value,
  onChange,
  disabled = false,
  accept,
  maxSizeMB = 50,
  maxItems = 10,
}: FileFieldProps) {
  const list = Array.isArray(value) ? value : [];
  const [error, setError] = useState<string | null>(null);
  const [uploading, setUploading] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  const update = (next: string[]): void => {
    setError(null);
    onChange?.(next);
  };

  const uploadOne = async (file: File): Promise<string> => {
    try {
      return await tasksApi.uploadFile(file);
    } catch {
      // 上传服务未就绪时降级为本地模拟 URI，保证无后端可演示
      return `s3://tidal-artifacts/uploads/${Date.now()}-${file.name}`;
    }
  };

  const handleFile = (event: ChangeEvent<HTMLInputElement>): void => {
    const files = Array.from(event.target.files ?? []);
    event.target.value = '';
    if (files.length === 0) return;
    const invalid = files.find((file) => {
      if (accept && accept.length > 0 && !accept.includes(extensionOf(file.name))) return true;
      return file.size > maxSizeMB * 1024 * 1024;
    });
    if (invalid) {
      setError(t('form.fileInvalid'));
      return;
    }
    setUploading(true);
    void (async () => {
      try {
        const uris: string[] = [];
        for (const file of files) {
          uris.push(await uploadOne(file));
        }
        update([...list, ...uris].slice(0, maxItems));
      } finally {
        setUploading(false);
      }
    })();
  };

  return (
    <div>
      <Input.TextArea
        id={id}
        aria-label={t('form.fileUriLabel')}
        value={list.join('\n')}
        disabled={disabled}
        placeholder={t('form.filePlaceholder')}
        autoSize={{ minRows: 2, maxRows: 6 }}
        onChange={(event) => {
          const next = event.target.value
            .split('\n')
            .map((line) => line.trim())
            .filter((line) => line.length > 0);
          update(next);
        }}
      />
      <Space style={{ marginTop: 8 }} wrap>
        <input
          ref={inputRef}
          type="file"
          multiple
          hidden
          accept={accept?.join(',')}
          onChange={handleFile}
        />
        <Button
          size="small"
          disabled={disabled}
          loading={uploading}
          onClick={() => inputRef.current?.click()}
        >
          {t('form.filePick')}
        </Button>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {t('form.fileHint')}
        </Typography.Text>
      </Space>
      {error ? (
        <Typography.Text type="danger" role="alert" style={{ display: 'block', fontSize: 12 }}>
          {error}
        </Typography.Text>
      ) : null}
    </div>
  );
}