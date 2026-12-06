import { Alert, Space, Tabs, Typography } from 'antd';
import { Link } from 'react-router-dom';
import { t, useLocale } from '../../i18n';
import { CopyButton } from '../common/CopyButton';

function curlExample(): string {
  return [
  'export TIDAL_API="https://tidal.example.com/api/v1"',
  t('apiDocs.sample.pat'),
  '',
  'curl -sS -X POST "$TIDAL_API/tasks" \\',
  '  -H "Authorization: Bearer $TIDAL_PAT" \\',
  '  -H "Content-Type: application/json" \\',
  '  -H "Idempotency-Key: $(uuidgen)" \\',
  "  -d '{",
  '    "task_type": "doc",',
  `    "title": "${t('apiDocs.sample.title')}",`,
  '    "params": {',
  '      "source_files": ["s3://team-docs/specs/prd.docx"],',
  `      "doc_template": "${t('apiDocs.sample.docTemplate')}"`,
  '    },',
  '    "priority": 50',
  "  }'",
  '',
  t('apiDocs.sample.poll'),
  'curl -sS "$TIDAL_API/tasks/$TASK_ID" -H "Authorization: Bearer $TIDAL_PAT"',
].join('\n');
}

function pythonExample(): string {
  return [
  'import os',
  'import time',
  'import requests',
  '',
  'API = os.environ["TIDAL_API"]',
  t('apiDocs.sample.noHardcode'),
  'headers = {"Authorization": f"Bearer {PAT}"}',
  '',
  'payload = {',
  '    "task_type": "doc",',
  `    "title": "${t('apiDocs.sample.title')}",`,
  '    "params": {',
  '        "source_files": ["s3://team-docs/specs/prd.docx"],',
  `        "doc_template": "${t('apiDocs.sample.docTemplate')}",`,
  '    },',
  '    "priority": 50,',
  '}',
  'task = requests.post(f"{API}/tasks", json=payload, headers=headers, timeout=30)',
  'task.raise_for_status()',
  'task_id = task.json()["data"]["id"]',
  '',
  'while True:',
  '    detail = requests.get(f"{API}/tasks/{task_id}", headers=headers, timeout=30).json()["data"]',
  '    if detail["state"] in {"SUCCEEDED", "FAILED", "CANCELLED", "EXPIRED"}:',
  '        break',
  '    time.sleep(5)',
  'print(detail["state"], detail["result_uri"])',
].join('\n');
}

const MCP_CONFIG_EXAMPLE = JSON.stringify(
  {
    mcpServers: {
      tidal: {
        type: 'http',
        url: 'https://tidal.example.com/mcp/tidal',
        headers: { Authorization: 'Bearer ${TIDAL_PAT}' },
      },
    },
  },
  null,
  2,
);

interface CodeSampleProps {
  code: string;
}

function CodeSample({ code }: CodeSampleProps) {
  return (
    <div>
      <Space style={{ marginBottom: 8 }}>
        <CopyButton text={code} label={t('apiDocs.copyCode')} />
      </Space>
      <pre
        style={{
          margin: 0,
          padding: 12,
          background: '#0f172a',
          color: '#e2e8f0',
          borderRadius: 8,
          overflow: 'auto',
          fontSize: 12,
          lineHeight: 1.6,
        }}
      >
        <code>{code}</code>
      </pre>
    </div>
  );
}

/** 「快速开始」：curl / Python / IDE MCP client 配置示例。 */
export function QuickStart() {
  useLocale();
  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <Alert
        type="info"
        showIcon
        message={t('apiDocs.patHint')}
        action={<Link to="/settings/api-keys">{t('apiDocs.patLink')}</Link>}
      />
      <Tabs
        items={[
          {
            key: 'curl',
            label: t('apiDocs.tabCurl'),
            children: <CodeSample code={curlExample()} />,
          },
          {
            key: 'python',
            label: t('apiDocs.tabPython'),
            children: <CodeSample code={pythonExample()} />,
          },
          {
            key: 'mcp',
            label: t('apiDocs.tabMcp'),
            children: (
              <Space direction="vertical" size={8} style={{ width: '100%' }}>
                <Typography.Text type="secondary">{t('apiDocs.mcpHint')}</Typography.Text>
                <CodeSample code={MCP_CONFIG_EXAMPLE} />
              </Space>
            ),
          },
        ]}
      />
    </Space>
  );
}