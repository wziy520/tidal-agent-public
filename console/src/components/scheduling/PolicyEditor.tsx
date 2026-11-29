import { useEffect, useMemo, useState } from 'react';
import { Alert, Button, Card, Col, Row, Space, Tag, Typography } from 'antd';
import { SaveOutlined } from '@ant-design/icons';
import type { SchedulingPolicy } from '../../api/types';
import { t } from '../../i18n';
import { formatDateTime } from '../../utils/datetime';
import { BuWeightEditor, TaskTypeDefaultEditor } from './PolicyMappings';
import { PriorityBandEditor } from './PriorityBandEditor';
import { VolumeControlPanel } from './VolumeControlPanel';
import {
  draftToPolicy,
  policyToDraft,
  uniqueIssueMessages,
  validateDraft,
  type PolicyDraft,
} from './policyDraft';

export interface PolicyEditorProps {
  policy: SchedulingPolicy;
  saving: boolean;
  savedVersion: number | null;
  onSave: (next: SchedulingPolicy) => void | Promise<void>;
}

function dirtySections(draft: PolicyDraft, baseline: PolicyDraft): number {
  const sections: (keyof PolicyDraft)[] = [
    'priority_bands',
    'task_type_defaults',
    'bu_weights',
    'volume',
  ];
  return sections.filter(
    (key) => JSON.stringify(draft[key]) !== JSON.stringify(baseline[key]),
  ).length;
}

export function PolicyEditor({ policy, saving, savedVersion, onSave }: PolicyEditorProps) {
  const [draft, setDraft] = useState<PolicyDraft>(() => policyToDraft(policy));
  const [baseline, setBaseline] = useState<PolicyDraft>(() => policyToDraft(policy));

  // 仅当服务端版本变化（保存/热加载）时重置编辑态，避免误丢本地未保存修改。
  useEffect(() => {
    const next = policyToDraft(policy);
    setDraft(next);
    setBaseline(next);
  }, [policy.version]);

  const issues = useMemo(() => validateDraft(draft), [draft]);
  const messages = uniqueIssueMessages(issues);
  const dirtyCount = useMemo(() => dirtySections(draft, baseline), [draft, baseline]);

  useEffect(() => {
    if (dirtyCount === 0) return;
    const warn = (event: BeforeUnloadEvent): void => {
      event.preventDefault();
      event.returnValue = '';
    };
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [dirtyCount]);

  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <Space direction="vertical" size={2}>
        <Space wrap size={8}>
          <Tag color="geekblue" data-testid="policy-version">
            {t('scheduling.version', { version: policy.version })}
          </Tag>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {t('scheduling.updatedBy', {
              user: policy.updated_by,
              time: formatDateTime(policy.updated_at),
            })}
          </Typography.Text>
        </Space>
        <Typography.Text type="secondary">{t('scheduling.auditHint')}</Typography.Text>
      </Space>

      {savedVersion !== null ? (
        <Alert
          type="success"
          showIcon
          data-testid="policy-saved"
          message={t('scheduling.saved', { version: savedVersion })}
        />
      ) : null}

      {messages.length > 0 ? (
        <Alert
          type="error"
          showIcon
          message={t('scheduling.saveFailed')}
          description={
            <ul style={{ margin: 0, paddingInlineStart: 18 }}>
              {messages.map((message) => (
                <li key={message}>{message}</li>
              ))}
            </ul>
          }
        />
      ) : null}

      <PriorityBandEditor
        bands={draft.priority_bands}
        onChange={(bands) => setDraft((current) => ({ ...current, priority_bands: bands }))}
      />

      <Row gutter={[12, 12]}>
        <Col xs={24} lg={12}>
          <TaskTypeDefaultEditor
            bands={draft.priority_bands}
            value={draft.task_type_defaults}
            onChange={(value) =>
              setDraft((current) => ({ ...current, task_type_defaults: value }))
            }
          />
        </Col>
        <Col xs={24} lg={12}>
          <BuWeightEditor
            rows={draft.bu_weights}
            onChange={(rows) => setDraft((current) => ({ ...current, bu_weights: rows }))}
          />
        </Col>
      </Row>

      <VolumeControlPanel
        value={draft.volume}
        onChange={(volume) => setDraft((current) => ({ ...current, volume }))}
      />

      <Card size="small">
        <Typography.Text type="secondary">
          {t('scheduling.bands.defaultBand')}: {draft.priority_bands[0]?.name ?? '—'}
        </Typography.Text>
      </Card>

      <div className="policy-save-bar" data-testid="policy-save-bar">
        <div className="policy-save-bar__meta">
          <span>{t('scheduling.saveScope')}</span>
          <span data-testid="policy-dirty">
            {dirtyCount > 0 ? t('scheduling.dirty', { n: dirtyCount }) : t('scheduling.clean')}
          </span>
        </div>
        <Button
          type="primary"
          icon={<SaveOutlined />}
          aria-label={t('scheduling.save')}
          loading={saving}
          disabled={saving || messages.length > 0}
          onClick={() => void onSave(draftToPolicy(draft, policy))}
        >
          {saving ? t('scheduling.saving') : t('scheduling.save')}
        </Button>
      </div>
    </Space>
  );
}