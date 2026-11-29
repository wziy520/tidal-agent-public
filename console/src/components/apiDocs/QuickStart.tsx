import { Alert, Space, Tabs, Typography } from 'antd';
import { Link } from 'react-router-dom';
import { t } from '../../i18n';
import { CopyButton } from '../common/CopyButton';

const CURL_EXAMPLE = [
  'export TIDAL_API="https://tidal.example.com/api/v1"',
  'export TIDAL_PAT="pat_xxx"  # 在控制台 /settings/api-keys 创建',
  '',
  'curl -sS -X POST "$TIDAL_API/tasks" \\',
  '  -H "Authorization: Bearer $TIDAL_PAT" \\',
  '  -H "Content-Type: application/json" \\',
  '  -H "Idempotency-Key: $(uuidgen)" \\',
  "  -d '{",
  '    "task_type": "doc",',
  '    "title": "夜间文档结构化",',
  '    "params": {',
  '      "source_files": ["s3://team-docs/specs/prd.docx"],',
  '      "doc_template": "结构化摘要"',
  '    },',
  '    "priority": 50',
  "  }'",
  '',
  '# 轮询直到终态',
  'curl -sS "$TIDAL_API/tasks/$TASK_ID" -H "Authorization: Bearer $TIDAL_PAT"',
].join('\n');

const PYTHON_EXAMPLE = [
  'import os',
  'import time',
  'import requests',
  '',
  'API = os.environ["TIDAL_API"]',
  'PAT = os.environ["TIDAL_PAT"]  # 切勿硬编码或提交到仓库',
  'headers = {"Authorization": f"Bearer {PAT}"}',
  '',
  'payload = {',
  '    "task_type": "doc",',
  '    "title": "夜间文档结构化",',
  '    "params": {',
  '        "source_files": ["s3://team-docs/specs/prd.docx"],',
  '        "doc_template": "结构化摘要",',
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
            children: <CodeSample code={CURL_EXAMPLE} />,
          },
          {
            key: 'python',
            label: t('apiDocs.tabPython'),
            children: <CodeSample code={PYTHON_EXAMPLE} />,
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