import { Card, Table, type TableColumnsType } from 'antd';
import { Bar, type BarConfig } from '@ant-design/plots';
import type { DepartmentShowback } from '../../api/reviewTypes';
import { t } from '../../i18n';
import { CHART_COLORS } from '../../styles/tokens';
import { EmptyState } from '../common/EmptyState';

export interface DepartmentRankingProps {
  departments: DepartmentShowback[];
  loading?: boolean;
}

function percent(rate: number): string {
  return `${Math.round(rate * 100)}%`;
}

function hours(value: number): string {
  return `${value.toFixed(1)} ${t('showback.kpi.unitHours')}`;
}

const columns = (): TableColumnsType<DepartmentShowback> => [
  {
    title: t('showback.departments.rank'),
    key: 'rank',
    width: 64,
    render: (_value, _record, index) => index + 1,
  },
  {
    title: t('showback.departments.name'),
    dataIndex: 'department',
    key: 'department',
  },
  {
    title: t('showback.departments.tasks'),
    dataIndex: 'task_count',
    key: 'task_count',
    align: 'right',
  },
  {
    title: t('showback.departments.adoptionRate'),
    dataIndex: 'adoption_rate',
    key: 'adoption_rate',
    align: 'right',
    render: (value: number) => percent(value),
  },
  {
    title: t('showback.departments.timeSaved'),
    dataIndex: 'time_saved_hours',
    key: 'time_saved_hours',
    align: 'right',
    render: (value: number) => hours(value),
  },
  {
    title: t('showback.departments.quality'),
    dataIndex: 'quality_avg',
    key: 'quality_avg',
    align: 'right',
    render: (value: number) => value.toFixed(1),
  },
];

/** 部门排行：按节省人时倒序（后端已排序，此处再保证一次）。 */
export function DepartmentRanking({ departments, loading = false }: DepartmentRankingProps) {
  const rows = [...departments].sort((a, b) => b.time_saved_hours - a.time_saved_hours);
  const barConfig: BarConfig = {
    data: rows.map((row) => ({ department: row.department, hours: row.time_saved_hours })),
    height: 220,
    xField: 'department',
    yField: 'hours',
    axis: { y: { title: t('showback.departments.timeSaved') } },
    style: { fill: CHART_COLORS.primary },
  };

  return (
    <Card size="small" loading={loading} title={t('showback.departments.title')}>
      {rows.length === 0 ? (
        <EmptyState title={t('showback.departments.empty')} />
      ) : (
        <>
          <div
            className="chart-shell"
            role="img"
            aria-label={`${t('showback.departments.title')}：${rows[0]?.department ?? ''}`}
          >
            <Bar {...barConfig} />
          </div>
          <Table<DepartmentShowback>
            rowKey="department"
            size="small"
            pagination={false}
            columns={columns()}
            dataSource={rows}
            scroll={{ x: 720 }}
          />
        </>
      )}
    </Card>
  );
}