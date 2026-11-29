import { Button, Skeleton, Table, Typography, type TableColumnsType } from 'antd';
import type { Artifact } from '../../api/types';
import { t } from '../../i18n';
import { formatBytes } from '../../utils/format';
import { EmptyState } from '../common/EmptyState';

export interface TaskArtifactListProps {
  taskId: string;
  artifacts: Artifact[];
  loading?: boolean;
  onDownload: (artifact: Artifact) => void;
}

export function TaskArtifactList({
  taskId,
  artifacts,
  loading = false,
  onDownload,
}: TaskArtifactListProps) {
  if (loading) return <Skeleton active paragraph={{ rows: 3 }} />;
  if (artifacts.length === 0) return <EmptyState title={t('artifacts.empty')} />;

  const columns: TableColumnsType<Artifact> = [
    {
      title: t('artifacts.file'),
      dataIndex: 'name',
      key: 'name',
      render: (name: string) => <Typography.Text strong>{name}</Typography.Text>,
    },
    {
      title: t('artifacts.size'),
      dataIndex: 'size',
      key: 'size',
      width: 120,
      render: (size: number) => formatBytes(size),
    },
    {
      title: t('artifacts.sha'),
      dataIndex: 'sha256',
      key: 'sha256',
      width: 220,
      render: (sha: string) => (
        <Typography.Text type="secondary" style={{ fontSize: 12 }} title={sha}>
          {sha.slice(0, 16)}…
        </Typography.Text>
      ),
    },
    {
      title: t('common.actions'),
      key: 'actions',
      width: 100,
      render: (_value, artifact) => (
        <Button size="small" type="link" onClick={() => onDownload(artifact)}>
          {t('common.download')}
        </Button>
      ),
    },
  ];

  return (
    <Table<Artifact>
      rowKey={(artifact) => `${taskId}-${artifact.path}`}
      size="small"
      columns={columns}
      dataSource={artifacts}
      pagination={false}
    />
  );
}