import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { HeadroomGauge } from '../src/components/dashboard/HeadroomGauge';
import { MarginBars } from '../src/components/dashboard/MarginBars';
import { QueueSummaryCards } from '../src/components/dashboard/QueueSummaryCards';
import { TenantUsageTop } from '../src/components/dashboard/TenantUsageTop';
import { ThroughputChart } from '../src/components/dashboard/ThroughputChart';
import { WindowStatusCard } from '../src/components/dashboard/WindowStatusCard';
import { CredentialTable } from '../src/components/credentials/CredentialTable';
import { CatalogTable } from '../src/components/mcp/CatalogTable';
import { SettlementTable } from '../src/components/settlements/SettlementTable';
import { ReviewCard } from '../src/components/review/ReviewCard';
import type { ReviewItem } from '../src/api/reviewTypes';
import { MetaTag } from '../src/components/common/MetaTag';
import { PageHeader } from '../src/components/common/PageHeader';
import { TableSkeleton } from '../src/components/common/TableSkeleton';
import type { ThroughputPoint } from '../src/api/types';
import { createCatalog } from '../src/mocks/mcpFixtures';
import {
  createHeadroom,
  createQueueSummary,
  createSettlements,
  createUsageTop,
  createWindowState,
} from '../src/mocks/fixtures';
import { appTheme } from '../src/styles/theme';
import { contrastRatio, MIN_AA_CONTRAST } from '../src/styles/contrast';
import { TONE_STYLES } from '../src/styles/tokens';
import { renderApp, renderWithProviders } from './renderWithProviders';
import { employeeSession, platformAdminSession, tenantAdminSession } from './session';

function tokenColor(key: string): string {
  const token = appTheme.token as Record<string, unknown> | undefined;
  const value = token?.[key];
  if (typeof value !== 'string') throw new Error(`主题 token ${key} 不是颜色`);
  return value;
}

const points: ThroughputPoint[] = [
  { ts: new Date(Date.now() - 120_000).toISOString(), queued: 40, running: 18, completed: 10 },
  { ts: new Date(Date.now() - 60_000).toISOString(), queued: 45, running: 17, completed: 12 },
  { ts: new Date().toISOString(), queued: 43, running: 16, completed: 15 },
];

describe('设计基线：对比度与页面头部', () => {
  it('主题文本/主色/语义色达到 WCAG AA 4.5:1', () => {
    expect(contrastRatio(tokenColor('colorPrimary'), '#ffffff')).toBeGreaterThanOrEqual(
      MIN_AA_CONTRAST,
    );
    expect(contrastRatio(tokenColor('colorTextSecondary'), '#ffffff')).toBeGreaterThanOrEqual(
      MIN_AA_CONTRAST,
    );
    expect(contrastRatio(tokenColor('colorTextTertiary'), '#ffffff')).toBeGreaterThanOrEqual(
      MIN_AA_CONTRAST,
    );
    expect(contrastRatio(tokenColor('colorError'), '#ffffff')).toBeGreaterThanOrEqual(
      MIN_AA_CONTRAST,
    );
    expect(contrastRatio(tokenColor('colorSuccess'), '#ffffff')).toBeGreaterThanOrEqual(
      MIN_AA_CONTRAST,
    );
  });

  it('所有状态徽标前景/背景对 ≥ 4.5:1', () => {
    for (const style of Object.values(TONE_STYLES)) {
      expect(
        contrastRatio(style.color, style.background),
        `${style.color} on ${style.background}`,
      ).toBeGreaterThanOrEqual(MIN_AA_CONTRAST);
    }
  });

  it('MetaTag 使用高对比语义色而不是 antd 浅色预设', () => {
    renderWithProviders(<MetaTag tone="warning">接近阈值</MetaTag>);
    const tag = screen.getByText('接近阈值');
    expect(tag).toHaveAttribute('data-tone', 'warning');
    const style = window.getComputedStyle(tag);
    expect(contrastRatio(style.color, style.backgroundColor)).toBeGreaterThanOrEqual(
      MIN_AA_CONTRAST,
    );
  });

  it('PageHeader 提供唯一 h1/h2 与操作区，ID 不含冒号', () => {
    renderWithProviders(
      <PageHeader title="任务列表" subtitle="按窗口执行" actions={<button type="button">新建</button>} />,
    );
    const heading = screen.getByRole('heading', { level: 1, name: '任务列表' });
    expect(screen.getByRole('banner')).toHaveClass('page-header');
    expect(screen.getByRole('banner')).toContainElement(screen.getByRole('button', { name: '新建' }));
    expect(heading.getAttribute('id')).not.toContain(':');
  });

  it('PageHeader 子页使用 h2，避免与父页 h1 权重冲突', () => {
    renderWithProviders(<PageHeader level={2} title="调度策略控制台" />);
    expect(screen.getByRole('heading', { level: 2, name: '调度策略控制台' })).toBeInTheDocument();
  });

  it('加载骨架暴露 status/aria-busy 语义', () => {
    renderWithProviders(<TableSkeleton rows={3} label="凭据列表加载中" />);
    expect(screen.getByRole('status')).toHaveAttribute('aria-busy', 'true');
    expect(screen.getByRole('status')).toHaveAccessibleName('凭据列表加载中');
  });
});

describe('仪表盘信息密度与可访问性', () => {
  it('窗口卡补充阶段与准入事实，不再留下空白', () => {
    renderWithProviders(<WindowStatusCard window={createWindowState()} />);
    const stages = screen.getByTestId('window-stages');
    expect(within(stages).getAllByRole('listitem')).toHaveLength(3);
    expect(screen.getByText(/当前准入：接受新任务/)).toBeInTheDocument();
    expect(screen.getByText(/服务端时钟/)).toBeInTheDocument();
  });

  it('Headroom 只保留一个可见主数值，并提供图表文本等价', () => {
    renderWithProviders(<HeadroomGauge snapshot={createHeadroom()} />);
    expect(screen.getByTestId('headroom-value')).toHaveClass('visually-hidden');
    expect(screen.getByRole('img', { name: /Headroom 余量 28%/ })).toBeInTheDocument();
    expect(screen.getByText('接近阈值')).toBeInTheDocument();
  });

  it('队列 KPI 卡结构统一：有环比或“今日累计”副文本', () => {
    renderWithProviders(<QueueSummaryCards summary={createQueueSummary()} />);
    expect(screen.getByText('15 分钟变化 ↑ 6')).toBeInTheDocument();
    expect(screen.getAllByText('今日累计')).toHaveLength(2);
  });

  it('租户用量进度条均有可访问名称', () => {
    renderWithProviders(
      <TenantUsageTop rows={createUsageTop()} metric="cpu_hours" onMetricChange={() => undefined} />,
    );
    const bars = screen.getAllByRole('progressbar');
    expect(bars.length).toBeGreaterThan(0);
    for (const bar of bars) {
      expect(bar).toHaveAccessibleName(/用量占比 \d+%/);
    }
  });

  it('吞吐图提供单一图例与隐藏数据表文本等价', () => {
    renderWithProviders(
      <ThroughputChart data={points} window="1h" onWindowChange={() => undefined} />,
    );
    expect(screen.getByTestId('throughput-legend')).toHaveClass('chart-legend');
    expect(screen.getByRole('img', { name: /吞吐趋势/ })).toBeInTheDocument();
    const table = screen.getByTestId('throughput-data-table');
    expect(within(table).getAllByRole('row')).toHaveLength(points.length + 1);
  });

  it('信号裕量行可用键盘展开并暴露 aria-expanded', async () => {
    const user = userEvent.setup();
    renderWithProviders(
      <MarginBars margins={{ kv_cache: 0.28, cpu: 0.55 }} thresholds={{ default: 0.35 }} />,
    );
    const row = screen.getByTestId('margin-kv_cache');
    expect(row).toHaveAttribute('aria-expanded', 'false');
    row.focus();
    await user.keyboard('{Enter}');
    expect(row).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByText(/原始裕量 0.280/)).toBeInTheDocument();
  });
});

describe('非审核页组件状态与响应式', () => {
  it('MCP 目录仅首个可启用项使用 primary，按钮带唯一可访问名', () => {
    const connectors = createCatalog();
    renderWithProviders(
      <CatalogTable connectors={connectors} configuredIds={new Set()} onEnable={() => undefined} />,
    );
    const buttons = screen.getAllByRole('button', { name: /^启用：/ });
    expect(buttons.length).toBeGreaterThan(1);
    expect(buttons[0]).toHaveClass('ant-btn-primary');
    expect(buttons[1]).not.toHaveClass('ant-btn-primary');
  });

  it('MCP 目录加载时显示骨架，空结果显示 EmptyState', () => {
    const { rerender } = renderWithProviders(
      <CatalogTable connectors={[]} configuredIds={new Set()} loading onEnable={() => undefined} />,
    );
    expect(screen.getByTestId('table-skeleton')).toBeInTheDocument();
    rerender(
      <CatalogTable connectors={[]} configuredIds={new Set()} onEnable={() => undefined} />,
    );
    expect(screen.getByText('没有匹配的连接器')).toBeInTheDocument();
  });

  it('凭据列表空态给出注册引导', () => {
    renderWithProviders(<CredentialTable credentials={[]} onRevoke={() => undefined} />);
    expect(screen.getByText('尚无凭据')).toBeInTheDocument();
    expect(screen.getByText('注册后才能在任务提交时选择结果分发目标。')).toBeInTheDocument();
  });

  it('结算表租户列固定 150px 并省略折行', () => {
    renderWithProviders(
      <SettlementTable
        settlements={createSettlements()}
        role="platform-admin"
        onConfirm={() => undefined}
        onSettle={() => undefined}
        onDispute={() => undefined}
      />,
    );
    const headers = screen.getAllByRole('columnheader');
    const index = headers.findIndex((cell) => cell.textContent === '租户');
    expect(index).toBeGreaterThan(-1);
    const cols = document.querySelectorAll('.ant-table colgroup col');
    expect((cols[index] as HTMLElement).style.width).toBe('150px');
  });

  it('结算空态不再像错误，展示说明文案', () => {
    renderWithProviders(
      <SettlementTable
        settlements={[]}
        role="platform-admin"
        onConfirm={() => undefined}
        onSettle={() => undefined}
        onDispute={() => undefined}
      />,
    );
    expect(screen.getByText('暂无结算记录')).toBeInTheDocument();
  });

  it('任务/大盘页面使用单一 h1，并渲染统一 PageHeader', async () => {
    renderApp({ initialEntries: ['/tasks'], session: employeeSession });
    expect(
      await screen.findByRole('heading', { level: 1, name: '任务列表' }, { timeout: 20000 }),
    ).toBeInTheDocument();
    expect(screen.getAllByRole('heading', { level: 1 })).toHaveLength(1);
  });
});

describe('IA 降级与状态边界', () => {
  it('结算不再是一级导航，价值看板提供账单/成本导出入口', async () => {
    renderApp({ initialEntries: ['/showback'], session: tenantAdminSession });
    expect(
      await screen.findByRole('heading', { level: 1, name: '价值看板' }, { timeout: 20000 }),
    ).toBeInTheDocument();
    expect(screen.queryByRole('menuitem', { name: '结算' })).not.toBeInTheDocument();
    const billing = screen.getByTestId('showback-billing-link');
    expect(billing).toHaveAttribute('href', '/settlements');
    expect(billing).toHaveTextContent('账单 / 成本导出');
  });

  it('未知审核状态越界时降级为中性标签而不是崩溃', () => {
    const unknown = {
      id: 'rv-future',
      task_id: 'task-future',
      tenant_id: 't1',
      owner_uid: 'u1',
      title: '未来状态产物',
      task_type: 'review',
      artifact_uri: null,
      diff_summary: 'diff --git a/x b/x\n+ok\n',
      document_preview: null,
      ai_self_review: '边界检查',
      risk_level: 'low',
      review_state: 'quarantined',
      created_at: new Date().toISOString(),
      adopted_at: null,
      distribution: [],
      distribution_receipt: [],
    } as unknown as ReviewItem;
    renderWithProviders(
      <ReviewCard
        item={unknown}
        selected={false}
        onSelectChange={() => undefined}
        onAdopt={() => undefined}
        onReject={() => undefined}
        onAdoptWithEdits={() => undefined}
        onDetail={() => undefined}
      />,
    );
    expect(screen.getByText('未知状态：quarantined')).toBeInTheDocument();
  });

  it('渲染后的业务元素 ID 与 aria-describedby 不含 React 冒号', async () => {
    renderApp({ initialEntries: ['/tasks'], session: employeeSession });
    await screen.findByTestId('page-header', undefined, { timeout: 20000 });
    for (const element of Array.from(document.querySelectorAll('[id]'))) {
      expect(element.id).not.toContain(':');
    }
    for (const element of Array.from(document.querySelectorAll('[aria-describedby]'))) {
      expect(element.getAttribute('aria-describedby')).not.toContain(':');
    }
  });
});

describe('凭据注册抽屉与调度页层级', () => {
  it('凭据页先展示列表，注册表单收进抽屉且提示只出现一次', async () => {
    const user = userEvent.setup();
    renderApp({ initialEntries: ['/credentials'], session: employeeSession });
    expect(await screen.findByText('git.example.com', undefined, { timeout: 20000 })).toBeInTheDocument();
    const page = screen.getByTestId('page-header').parentElement;
    if (!page) throw new Error('找不到凭据页容器');
    expect(within(page).queryByLabelText('主机')).not.toBeInTheDocument();
    expect(within(page).queryByText(/仅支持白名单主机/)).not.toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: '打开注册凭据表单' }));
    const drawer = await screen.findByRole('dialog');
    expect(within(drawer).getByLabelText('主机')).toBeInTheDocument();
    expect(within(drawer).getAllByText(/仅支持白名单主机/)).toHaveLength(1);
  });

  it('调度页为 h2，保存栏固定在底部并显示脏状态', async () => {
    renderApp({ initialEntries: ['/admin/scheduling'], session: platformAdminSession });
    expect(
      await screen.findByRole('heading', { level: 1, name: '平台管理' }, { timeout: 60000 }),
    ).toBeInTheDocument();
    expect(
      await screen.findByRole('heading', { level: 2, name: '调度策略控制台' }, { timeout: 60000 }),
    ).toBeInTheDocument();
    const bar = await screen.findByTestId('policy-save-bar', undefined, { timeout: 60000 });
    expect(within(bar).getByRole('button', { name: '保存策略' })).toBeInTheDocument();
    expect(screen.getByTestId('policy-dirty')).toHaveTextContent('已是最新版本');

    const weight = await screen.findByLabelText('P0 权重', undefined, { timeout: 60000 });
    fireEvent.change(weight, { target: { value: '120' } });
    fireEvent.blur(weight);
    await waitFor(() => expect(screen.getByTestId('policy-dirty')).toHaveTextContent('有 1 处未保存修改'));
  });

  it('登录页使用纯色深底而非三色渐变', async () => {
    renderApp({ initialEntries: ['/login'] });
    const heading = await screen.findByRole('heading', { level: 1, name: '登录' });
    const background = heading.closest('.ant-card')?.parentElement;
    if (!background) throw new Error('找不到登录页背景容器');
    const style = window.getComputedStyle(background);
    expect(style.backgroundImage).not.toContain('gradient');
    expect(contrastRatio(style.backgroundColor, '#ffffff')).toBeGreaterThan(10);
  });
});