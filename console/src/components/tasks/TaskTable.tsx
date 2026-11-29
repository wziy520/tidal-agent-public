import { Button, Space, Table, type TableColumnsType } from 'antd';
import { CANCELABLE_STATES, TASK_TYPE_META, type PageMeta, type Task } from '../../api/types';
import { t } from '../../i18n';
import { RelativeTime } from '../common/RelativeTime';
import { StateTag } from '../common/StateTag';
import { TableSkeleton } from '../common/TableSkeleton';

export interface TaskTableProps {
  tasks: Task[];
  loading?: boolean;
  meta: PageMeta | null;
  page: number;
  pageSize: number;
  onPageChange: (page: number, pageSize: number) => void;
  onRowClick: (task: Task) => void;
  onCancel?: (task: Task) => void;
}

export function TaskTable({
  tasks,
  loading = false,
  meta,
  page,
  pageSize,
  onPageChange,
  onRowClick,
  onCancel,
}: TaskTableProps) {
  const columns: TableColumnsType<Task> = [
    {
      title: t('task.list.taskColumn'),
      dataIndex: 'title',
      key: 'title',
      render: (_value, task) => (
        <Button
          type="link"
          style={{ paddingInline: 0, textAlign: 'left', height: 'auto', whiteSpace: 'normal' }}
          onClick={(event) => {
            event.stopPropagation();
            onRowClick(task);
          }}
        >
          {task.title}
        </Button>
      ),
    },
    {
      title: t('task.detail.type'),
      dataIndex: 'task_type',
      key: 'task_type',
      width: 110,
      responsive: ['md'],
      render: (taskType: Task['task_type']) => TASK_TYPE_META[taskType].label,
    },
    {
      title: t('task.detail.state'),
      dataIndex: 'state',
      key: 'state',
      width: 120,
      render: (_value, task) => <StateTag state={task.state} showHint />,
    },
    {
      title: t('task.detail.priority'),
      dataIndex: 'priority',
      key: 'priority',
      width: 90,
      responsive: ['md'],
    },
    {
      title: t('task.detail.attempts'),
      dataIndex: 'attempts',
      key: 'attempts',
      width: 100,
      responsive: ['lg'],
      render: (_value, task) => `${task.attempts}/${task.max_attempts}`,
    },
    {
      title: t('task.detail.created'),
      dataIndex: 'created_at',
      key: 'created_at',
      width: 150,
      responsive: ['sm'],
      render: (value: string) => <RelativeTime value={value} />,
    },
    {
      title: t('common.actions'),
      key: 'actions',
      width: 140,
      render: (_value, task) => (
        <Space size="small">
          <Button
            size="small"
            type="link"
            onClick={(event) => {
              event.stopPropagation();
              onRowClick(task);
            }}
          >
            {t('task.list.detail')}
          </Button>
          {onCancel && CANCELABLE_STATES.has(task.state) ? (
            <Button
              size="small"
              type="link"
              danger
              onClick={(event) => {
                event.stopPropagation();
                onCancel(task);
              }}
            >
              {t('task.list.cancel')}
            </Button>
          ) : null}
        </Space>
      ),
    },
  ];

  if (loading && tasks.length === 0) {
    return <TableSkeleton rows={6} label={t('common.loading')} />;
  }

  return (
    <Table<Task>
      rowKey="id"
      columns={columns}
      dataSource={tasks}
      loading={loading}
      scroll={{ x: 720 }}
      onRow={(task) => ({
        onClick: () => onRowClick(task),
        style: { cursor: 'pointer' },
      })}
      pagination={{
        current: page,
        pageSize,
        total: meta?.total ?? tasks.length,
        showSizeChanger: true,
        showTotal: (total) => t('common.total', { total }),
        onChange: onPageChange,
      }}
      locale={{ emptyText: t('task.list.empty') }}
    />
  );
}