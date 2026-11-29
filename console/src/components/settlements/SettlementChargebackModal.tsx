import { Alert, Modal, Table, Typography, type TableColumnsType } from 'antd';
import type {
  SettlementChargebackLine,
  SettlementChargebackResult,
} from '../../api/settlements';
import { t } from '../../i18n';
import { formatCurrency, formatNumber } from '../../utils/format';

export interface SettlementChargebackModalProps {
  open: boolean;
  period: string;
  result: SettlementChargebackResult | undefined;
  loading: boolean;
  failed: boolean;
  onRetry: () => void;
  onClose: () => void;
}

/** BU 分摊视图（AUD-30）：后端 /settlements/chargeback 的只读汇总。 */
export function SettlementChargebackModal({
  open,
  period,
  result,
  loading,
  failed,
  onRetry,
  onClose,
}: SettlementChargebackModalProps) {
  const columns: TableColumnsType<SettlementChargebackLine> = [
    { title: t('settlements.chargeback.bu'), dataIndex: 'bu', key: 'bu' },
    {
      title: t('settlements.chargeback.tenants'),
      dataIndex: 'tenant_count',
      key: 'tenant_count',
      width: 100,
    },
    {
      title: t('settlements.chargeback.cpu'),
      dataIndex: 'cpu_hours',
      key: 'cpu_hours',
      render: (value: number) => formatNumber(value),
    },
    {
      title: t('settlements.chargeback.tokens'),
      dataIndex: 'tokens',
      key: 'tokens',
      render: (value: number) => formatNumber(value),
    },
    {
      title: t('settlements.chargeback.amount'),
      key: 'amount',
      render: (_value, line) => formatCurrency(line.amount, line.currency),
    },
  ];

  return (
    <Modal
      open={open}
      title={t('settlements.chargeback.title', { period })}
      onCancel={onClose}
      footer={null}
      width={760}
    >
      <Typography.Paragraph type="secondary">
        {t('settlements.chargeback.description')}
      </Typography.Paragraph>
      {failed ? (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 12 }}
          message={t('settlements.chargeback.error')}
          action={
            <Typography.Link onClick={onRetry}>
              {t('common.retry')}
            </Typography.Link>
          }
        />
      ) : null}
      <Table<SettlementChargebackLine>
        rowKey="bu"
        size="small"
        loading={loading}
        columns={columns}
        dataSource={result?.lines ?? []}
        pagination={false}
      />
      {result ? (
        <Typography.Paragraph style={{ marginTop: 12, marginBottom: 0, textAlign: 'right' }}>
          {t('settlements.chargeback.total')}：
          <Typography.Text strong>
            {formatCurrency(result.total_amount, result.currency)}
          </Typography.Text>
        </Typography.Paragraph>
      ) : null}
    </Modal>
  );
}