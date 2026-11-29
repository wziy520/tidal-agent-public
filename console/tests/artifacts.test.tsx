import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import type { Artifact } from '../src/api/types';
import { TaskArtifactList } from '../src/components/tasks/TaskArtifactList';
import { employeeSession } from './session';
import { renderApp, renderWithProviders } from './renderWithProviders';

const artifacts: Artifact[] = [
  {
    name: 'structured.md',
    path: 'task-succeeded/structured.md',
    kind: 'file',
    size: 12_480,
    sha256: '9f2c8f4e7d1a6b3c5e8f0a2d4c6b8e1f3a5c7d9e0b2f4a6c8d1e3f5a7b9c0d2e',
  },
  {
    name: 'summary.json',
    path: 'task-succeeded/summary.json',
    kind: 'file',
    size: 2_048,
    sha256: '1a3c5e7f9b0d2f4a6c8e1b3d5f7a9c0e2b4d6f8a1c3e5b7d9f0a2c4e6b8d1f3a',
  },
];

describe('产物清单与下载（TC-13）', () => {
  it('展示名称/大小/sha256 并触发下载回调', async () => {
    const user = userEvent.setup();
    const onDownload = vi.fn();
    renderWithProviders(
      <TaskArtifactList taskId="task-succeeded" artifacts={artifacts} onDownload={onDownload} />,
    );
    expect(screen.getByText('structured.md')).toBeInTheDocument();
    expect(screen.getByText('summary.json')).toBeInTheDocument();
    expect(screen.getByText('12 KB')).toBeInTheDocument();
    expect(screen.getByText('9f2c8f4e7d1a6b3c…')).toBeInTheDocument();
    await user.click(screen.getAllByRole('button', { name: '下载' })[0]);
    expect(onDownload).toHaveBeenCalledWith(artifacts[0]);
  });

  it('空产物展示占位而非伪造文件', () => {
    renderWithProviders(<TaskArtifactList taskId="task-x" artifacts={[]} onDownload={vi.fn()} />);
    expect(screen.getByText('暂无产物')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '下载' })).not.toBeInTheDocument();
  });

  it('加载态展示骨架', () => {
    const { container } = renderWithProviders(
      <TaskArtifactList taskId="task-x" artifacts={[]} loading onDownload={vi.fn()} />,
    );
    expect(container.querySelector('.ant-skeleton')).not.toBeNull();
  });

  it('任务详情页渲染摘要、时间线、日志与产物降级', async () => {
    renderApp({ initialEntries: ['/tasks/task-loop'], session: employeeSession });
    expect(await screen.findByText('夜间批量补全单元测试（演示抢占恢复）', undefined, { timeout: 20000 })).toBeInTheDocument();
    expect(await screen.findByText('第 2 次尝试', undefined, { timeout: 20000 })).toBeInTheDocument();
    expect(await screen.findByText('下载完整日志', undefined, { timeout: 20000 })).toBeInTheDocument();
    expect(await screen.findByText('暂无产物', undefined, { timeout: 20000 })).toBeInTheDocument();
  });

  it('任务不存在时展示明确空态与返回列表', async () => {
    renderApp({ initialEntries: ['/tasks/not-exists'], session: employeeSession });
    expect(await screen.findByText('任务不存在或无权访问', undefined, { timeout: 20000 })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '返回' })).toBeInTheDocument();
  });
});