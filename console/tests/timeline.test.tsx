import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import type { TaskEvent } from '../src/api/types';
import { TaskStateTimeline } from '../src/components/tasks/TaskStateTimeline';
import { createTaskEvents } from '../src/mocks/fixtures';

const loopEvents = createTaskEvents().filter((event) => event.task_id === 'task-loop');

describe('任务状态时间线（TC-06）', () => {
  it('抢占-恢复链路渲染为回路并标注尝试次数', () => {
    render(
      <TaskStateTimeline events={loopEvents} currentState="RUNNING" attempts={2} maxAttempts={3} />,
    );
    expect(screen.getByText('第 2 次尝试')).toBeInTheDocument();
    expect(screen.getAllByText('运行中')).toHaveLength(2);
    expect(screen.getAllByText(/系统调度/).length).toBeGreaterThan(0);
    expect(screen.getByText('重新排队')).toBeInTheDocument();
    expect(screen.getByText('当前')).toBeInTheDocument();
  });

  it('事件按 ts 升序渲染，与输入顺序无关', () => {
    const reversed = [...loopEvents].reverse();
    const { container } = render(
      <TaskStateTimeline events={reversed} currentState="RUNNING" attempts={2} maxAttempts={3} />,
    );
    const text = container.textContent ?? '';
    expect(text.indexOf('草稿')).toBeLessThan(text.indexOf('被抢占'));
    expect(text.indexOf('被抢占')).toBeLessThan(text.indexOf('第 2 次尝试'));
  });

  it('空事件展示已提交提示而非空白', () => {
    render(<TaskStateTimeline events={[]} currentState="QUEUED" attempts={0} maxAttempts={3} />);
    expect(screen.getByText('已提交，等待进入队列')).toBeInTheDocument();
  });

  it('actor 为用户 uid 时原样展示，system 前缀显示为中文', () => {
    const events: TaskEvent[] = [
      {
        task_id: 't1',
        from_state: 'DRAFT',
        to_state: 'QUEUED',
        ts: new Date().toISOString(),
        reason: '提交任务',
        actor: 'u-abc',
      },
      {
        task_id: 't1',
        from_state: 'QUEUED',
        to_state: 'ADMITTED',
        ts: new Date(Date.now() + 1000).toISOString(),
        reason: '',
        actor: 'system:scheduler',
      },
    ];
    render(<TaskStateTimeline events={events} currentState="ADMITTED" attempts={0} maxAttempts={3} />);
    expect(screen.getByText(/u-abc/)).toBeInTheDocument();
    expect(screen.getByText(/系统调度/)).toBeInTheDocument();
  });
});