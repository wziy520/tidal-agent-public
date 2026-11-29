import { useEffect, useRef, useState } from 'react';
import { Alert, Button, Empty, Skeleton, Space, Typography } from 'antd';
import { API_BASE } from '../../api/client';
import { useTaskLogs } from '../../hooks/useTask';
import { t } from '../../i18n';
import { renderAnsiLine } from '../../utils/ansi';

export interface TaskLogViewerProps {
  taskId: string;
  /** 任务非终态时为 true，驱动 3s 轮询。 */
  active: boolean;
  tail?: number;
  height?: number;
}

export function TaskLogViewer({ taskId, active, tail = 5000, height = 420 }: TaskLogViewerProps) {
  const query = useTaskLogs(taskId, active, tail);
  const lines = query.data?.lines ?? [];
  const [paused, setPaused] = useState(false);
  const [newCount, setNewCount] = useState(0);
  const previousCount = useRef(0);
  const scrollRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const node = scrollRef.current;
    const previous = previousCount.current;
    previousCount.current = lines.length;
    if (!node) return;
    if (!paused) {
      node.scrollTop = node.scrollHeight;
    } else if (lines.length > previous) {
      setNewCount((count) => count + (lines.length - previous));
    }
  }, [lines, paused]);

  const handleScroll = (): void => {
    const node = scrollRef.current;
    if (!node) return;
    const atBottom = node.scrollHeight - node.scrollTop - node.clientHeight < 40;
    if (atBottom) {
      setPaused(false);
      setNewCount(0);
    } else {
      setPaused(true);
    }
  };

  const resume = (): void => {
    setPaused(false);
    setNewCount(0);
    const node = scrollRef.current;
    if (node) node.scrollTop = node.scrollHeight;
  };

  if (query.isLoading) return <Skeleton active paragraph={{ rows: 6 }} />;
  if (query.isError) return <Alert type="error" showIcon message={t('logs.loadError')} />;

  return (
    <div>
      <Space wrap style={{ marginBottom: 12, justifyContent: 'space-between', width: '100%' }}>
        <Typography.Text type="secondary">
          {lines.length > 0 ? t('common.total', { total: lines.length }) : t('logs.empty')}
        </Typography.Text>
        <Space wrap>
          {paused ? (
            <Button size="small" onClick={resume}>
              {newCount > 0 ? t('logs.newLines', { n: newCount }) : t('logs.resume')}
            </Button>
          ) : null}
          <Button
            size="small"
            href={`${API_BASE}/tasks/${encodeURIComponent(taskId)}/logs/download`}
            target="_blank"
            rel="noreferrer"
          >
            {t('logs.download')}
          </Button>
        </Space>
      </Space>
      {query.data?.truncated ? (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 8 }}
          message={t('logs.truncated', { n: tail })}
        />
      ) : null}
      {lines.length === 0 ? (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description={active ? t('logs.waiting') : t('logs.empty')}
        />
      ) : (
        <div
          ref={scrollRef}
          onScroll={handleScroll}
          data-testid="task-log-lines"
          style={{
            height,
            overflow: 'auto',
            background: '#0f172a',
            color: '#e2e8f0',
            borderRadius: 6,
            padding: 12,
            fontFamily: 'Menlo, Consolas, monospace',
            fontSize: 12,
            lineHeight: 1.6,
          }}
        >
          {lines.map((line, index) => (
            <div key={`${index}-${line.slice(0, 12)}`}>{renderAnsiLine(line, `log-${index}`)}</div>
          ))}
        </div>
      )}
    </div>
  );
}