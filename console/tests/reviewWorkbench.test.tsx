import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { describe, expect, it } from 'vitest';
import { server } from '../src/mocks/server';
import { renderApp } from './renderWithProviders';
import { employeeSession } from './session';

const TITLES = {
  high: '支付回调幂等修复',
  medium: '接口文档一致性巡检报告',
  low: '夜间批量补全单元测试',
};

function riskBadges(): string[] {
  return screen
    .getAllByText(/^(高风险|中风险|低风险)$/)
    .map((node) => node.textContent ?? '');
}

async function openWorkbench() {
  const view = renderApp({ initialEntries: ['/review'], session: employeeSession });
  await screen.findByText(TITLES.high, undefined, { timeout: 20000 });
  return view;
}

function ok<T>(data: T) {
  return HttpResponse.json({ success: true, data, error: null, meta: null });
}

/**
 * 审核页测试涉及多轮卡片渲染与弹窗动画；在并行跑全量套件时按 CPU 争用
 * 留出充足预算，避免 120s 全局超时造成假失败（逻辑由断言保证）。
 */
const HEAVY_TIMEOUT_MS = 240_000;
function itSlow(name: string, fn: () => Promise<void>): void {
  it(name, fn, HEAVY_TIMEOUT_MS);
}

describe('自主审核工作台（Spec 15 §1/§2）', () => {
  itSlow('登录后默认首页为 /review 并渲染产物卡片流', async () => {
    const { router } = renderApp({ initialEntries: ['/'], session: employeeSession });

    expect(
      await screen.findByRole('heading', { name: '审核工作台' }, { timeout: 20000 }),
    ).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/review');
    expect(await screen.findByText(TITLES.high)).toBeInTheDocument();
    expect(await screen.findByText(/并发幂等风险/)).toBeInTheDocument();
    expect(await screen.findByText(/接口字段描述/)).toBeInTheDocument();
  });

  itSlow('默认按 high→medium→low 风险排序', async () => {
    await openWorkbench();
    expect(riskBadges()).toEqual(['高风险', '中风险', '低风险']);
  });

  itSlow('风险筛选只保留对应风险的卡片', async () => {
    const user = userEvent.setup({ delay: null });
    await openWorkbench();

    await user.click(within(screen.getByTestId('review-risk-filter')).getByRole('combobox'));
    await user.click(await screen.findByTitle('高风险'));

    await waitFor(() => {
      expect(screen.queryByText(TITLES.medium)).not.toBeInTheDocument();
      expect(screen.queryByText(TITLES.low)).not.toBeInTheDocument();
    });
    expect(screen.getByText(TITLES.high)).toBeInTheDocument();
  });

  itSlow('切换最新产出排序后卡片重排', async () => {
    const user = userEvent.setup({ delay: null });
    await openWorkbench();

    await user.click(within(screen.getByTestId('review-sort')).getByRole('combobox'));
    await user.click(await screen.findByTitle('最新产出'));

    await waitFor(() => {
      expect(riskBadges()).toEqual(['低风险', '中风险', '高风险']);
    });
  });

  itSlow('批量采纳所选产物并移除卡片', async () => {
    const user = userEvent.setup({ delay: null });
    await openWorkbench();

    await user.click(screen.getByRole('checkbox', { name: `选择 ${TITLES.high}` }));
    await user.click(screen.getByRole('checkbox', { name: `选择 ${TITLES.low}` }));
    await user.click(screen.getByRole('button', { name: '批量采纳' }));
    await user.click(await screen.findByRole('button', { name: '确认采纳' }));

    await waitFor(() => {
      expect(screen.queryByText(TITLES.high)).not.toBeInTheDocument();
      expect(screen.queryByText(TITLES.low)).not.toBeInTheDocument();
    });
    expect(screen.getByText(TITLES.medium)).toBeInTheDocument();
  });

  itSlow('驳回时反馈文本与 rerun 开关随请求提交', async () => {
    const user = userEvent.setup({ delay: null });
    let body: Record<string, unknown> | null = null;
    server.use(
      http.post('*/api/v1/review/:taskId/reject', async ({ request, params }) => {
        body = {
          task_id: String(params.taskId),
          ...((await request.json()) as Record<string, unknown>),
        };
        return ok({
          task_id: String(params.taskId),
          action: 'reject',
          review_state: 'rejected',
          adopted_at: null,
          rerun_task_id: 'a'.repeat(32),
        });
      }),
    );
    await openWorkbench();

    await user.click(screen.getAllByRole('button', { name: '驳回' })[0]);
    await user.type(await screen.findByLabelText('驳回反馈'), '幂等键顺序需修复');
    await user.click(screen.getByLabelText('附反馈重跑'));
    await user.click(screen.getByRole('button', { name: '确认驳回' }));

    await waitFor(() => expect(body).not.toBeNull());
    expect(body).toMatchObject({
      task_id: 'task-review-high',
      feedback: '幂等键顺序需修复',
      rerun: true,
    });
  });

  itSlow('修改后采纳提交 edited_artifact', async () => {
    const user = userEvent.setup({ delay: null });
    let body: Record<string, unknown> | null = null;
    server.use(
      http.post('*/api/v1/review/:taskId/adopt-with-edits', async ({ request, params }) => {
        body = {
          task_id: String(params.taskId),
          ...((await request.json()) as Record<string, unknown>),
        };
        return ok({
          task_id: String(params.taskId),
          action: 'adopt_with_edits',
          review_state: 'adopted_edited',
          adopted_at: new Date().toISOString(),
        });
      }),
      http.post('*/api/v1/tasks/:taskId/feedback', () =>
        ok({
          id: 'fb-1',
          owner_uid: 'u-employee',
          task_id: 'task-review-medium',
          time_saved_hours: 1,
          quality_rating: 4,
          usefulness: 4,
          suggestions: '',
          created_at: new Date().toISOString(),
        }),
      ),
    );
    await openWorkbench();

    await user.click(screen.getAllByRole('button', { name: '修改后采纳' })[1]);
    const editor = await screen.findByLabelText('修改后的产物');
    await user.clear(editor);
    await user.type(editor, '# 修订后的巡检报告');
    await user.click(screen.getByRole('button', { name: '保存并采纳' }));

    await waitFor(() => expect(body).not.toBeNull());
    expect(body).toMatchObject({
      task_id: 'task-review-medium',
      edited_artifact: '# 修订后的巡检报告',
    });
  });

  itSlow('采纳成功后弹出度量反馈表单并提交自评', async () => {
    const user = userEvent.setup({ delay: null });
    let body: Record<string, unknown> | null = null;
    server.use(
      http.post('*/api/v1/tasks/:taskId/feedback', async ({ request }) => {
        body = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json(
          {
            success: true,
            data: {
              id: 'fb-2',
              owner_uid: 'u-employee',
              task_id: 'task-review-high',
              ...body,
              created_at: new Date().toISOString(),
            },
            error: null,
            meta: null,
          },
          { status: 201 },
        );
      }),
    );
    await openWorkbench();

    await user.click(screen.getAllByRole('button', { name: '采纳' })[0]);
    expect(await screen.findByText('记录本次采纳的价值')).toBeInTheDocument();

    await user.type(screen.getByLabelText('节省人时（小时）'), '2.5');
    const quality = screen.getByLabelText('质量评分');
    await user.click(within(quality).getAllByRole('radio')[4]);
    const usefulness = screen.getByLabelText('有用性');
    await user.click(within(usefulness).getAllByRole('radio')[3]);
    await user.type(screen.getByLabelText('改进建议'), '建议补充边界用例');
    await user.click(screen.getByRole('button', { name: '提交反馈' }));

    await waitFor(() => expect(body).not.toBeNull());
    expect(body).toMatchObject({
      time_saved_hours: 2.5,
      quality_rating: 5,
      usefulness: 4,
      suggestions: '建议补充边界用例',
    });
    await waitFor(() =>
      expect(screen.queryByText('记录本次采纳的价值')).not.toBeInTheDocument(),
    );
  });

  itSlow('查看详情接入 review detail API 并展示任务上下文', async () => {
    const user = userEvent.setup({ delay: null });
    await openWorkbench();

    await user.click(screen.getAllByRole('button', { name: '查看详情' })[0]);

    expect(await screen.findByText('审核详情')).toBeInTheDocument();
    expect(await screen.findByText('任务信息')).toBeInTheDocument();
    expect(await screen.findByText('patch.diff')).toBeInTheDocument();
    expect(
      await screen.findByText('代码变更需人工合入决策'),
    ).toBeInTheDocument();
    expect((await screen.findAllByText('变更摘要')).length).toBeGreaterThan(0);
  });

  itSlow('已采纳历史回访展示分发回执且不再显示审核动作', async () => {
    const user = userEvent.setup({ delay: null });
    await openWorkbench();

    await user.click(
      within(screen.getByTestId('review-state-filter')).getByRole('combobox'),
    );
    await user.click(await screen.findByTitle('已采纳'));

    const adopted = await screen.findByText('已合入支付回调修复');
    const card = adopted.closest('[data-testid^="review-card-"]') as HTMLElement;
    expect(card).not.toBeNull();
    expect(within(card).getByText('已采纳')).toBeInTheDocument();
    const mrLink = within(card).getByRole('link', { name: '查看 MR' });
    expect(mrLink).toHaveAttribute('href', 'https://git.example.com/org/demo/-/merge_requests/7');
    expect(within(card).queryByRole('button', { name: '采纳' })).not.toBeInTheDocument();
    expect(within(card).queryByRole('button', { name: '驳回' })).not.toBeInTheDocument();

    const synced = await screen.findByText('昨日已采纳的文档整理');
    const syncedCard = synced.closest('[data-testid^="review-card-"]') as HTMLElement;
    expect(within(syncedCard).getByText(/memory:\/\/tenants/)).toBeInTheDocument();
  });

  itSlow('批量采纳后只弹一次合并反馈表单', async () => {
    const user = userEvent.setup({ delay: null });
    const bodies: Record<string, unknown>[] = [];
    server.use(
      http.post('*/api/v1/tasks/:taskId/feedback', async ({ request, params }) => {
        bodies.push({
          task_id: String(params.taskId),
          ...((await request.json()) as Record<string, unknown>),
        });
        return HttpResponse.json(
          {
            success: true,
            data: {
              id: `fb-${bodies.length}`,
              owner_uid: 'u-employee',
              task_id: String(params.taskId),
              created_at: new Date().toISOString(),
            },
            error: null,
            meta: null,
          },
          { status: 201 },
        );
      }),
    );
    await openWorkbench();

    await user.click(screen.getByRole('checkbox', { name: `选择 ${TITLES.high}` }));
    await user.click(screen.getByRole('checkbox', { name: `选择 ${TITLES.low}` }));
    await user.click(screen.getByRole('button', { name: '批量采纳' }));
    await user.click(await screen.findByRole('button', { name: '确认采纳' }));

    expect(
      await screen.findByText('记录本次采纳的价值（2 项）'),
    ).toBeInTheDocument();
    // Only one merged form is shown, with one time field per adopted artifact.
    expect(screen.getAllByText('记录本次采纳的价值（2 项）')).toHaveLength(1);
    const hours = screen.getAllByLabelText(/^节省人时（小时）/);
    expect(hours).toHaveLength(2);
    await user.type(hours[0], '1.5');
    await user.type(hours[1], '2.5');

    const quality = screen.getByLabelText('质量评分');
    await user.click(within(quality).getAllByRole('radio')[4]);
    const usefulness = screen.getByLabelText('有用性');
    await user.click(within(usefulness).getAllByRole('radio')[3]);
    await user.click(screen.getByRole('button', { name: '提交反馈' }));

    await waitFor(() => expect(bodies).toHaveLength(2));
    expect(bodies.map((body) => body.task_id).sort()).toEqual(
      ['task-review-high', 'task-review-low'].sort(),
    );
    expect(bodies).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ time_saved_hours: 1.5, quality_rating: 5, usefulness: 4 }),
        expect.objectContaining({ time_saved_hours: 2.5, quality_rating: 5, usefulness: 4 }),
      ]),
    );
  });

  itSlow('反馈表单校验必填并支持跳过', async () => {
    const user = userEvent.setup({ delay: null });
    let submitted = 0;
    server.use(
      http.post('*/api/v1/tasks/:taskId/feedback', () => {
        submitted += 1;
        return ok({});
      }),
    );
    await openWorkbench();

    await user.click(screen.getAllByRole('button', { name: '采纳' })[0]);
    await screen.findByText('记录本次采纳的价值');
    await user.click(screen.getByRole('button', { name: '提交反馈' }));

    expect(await screen.findByText('请填写节省人时')).toBeInTheDocument();
    expect(screen.getByText('请选择质量评分')).toBeInTheDocument();
    expect(screen.getByText('请选择有用性评分')).toBeInTheDocument();
    expect(submitted).toBe(0);

    await user.click(screen.getByRole('button', { name: '跳过' }));
    await waitFor(() =>
      expect(screen.queryByText('记录本次采纳的价值')).not.toBeInTheDocument(),
    );
    expect(submitted).toBe(0);
  });
});