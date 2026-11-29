import { describe, expect, it } from 'vitest';
import openapi from '../src/mocks/openapi.json';

/**
 * 前端调用清单 ↔ 后端 OpenAPI 快照（src/mocks/openapi.json 由
 * `create_app(APISettings()).openapi()` 生成，包含 101 条 /api/v1 路径）。
 *
 * 只要 console 调用的 method+path 在后端不存在，本测试立即失败。
 * 参数名差异（task_id / subscription_id）按占位符归一化比较。
 */

interface Endpoint {
  method: 'get' | 'post' | 'put' | 'patch' | 'delete';
  path: string;
  feature: string;
}

const CONSOLE_ENDPOINTS: Endpoint[] = [
  // 认证 / 会话 / PAT
  { method: 'post', path: '/auth/dev-login', feature: '登录' },
  { method: 'post', path: '/auth/refresh', feature: '会话刷新' },
  { method: 'get', path: '/auth/me', feature: '会话自检' },
  { method: 'post', path: '/auth/logout', feature: '登出' },
  { method: 'get', path: '/auth/pats', feature: 'PAT 列表' },
  { method: 'post', path: '/auth/pats', feature: 'PAT 签发' },
  { method: 'delete', path: '/auth/pats/{pat_id}', feature: 'PAT 吊销' },
  // 任务 / 事件 / 日志 / 产物 / 上传
  { method: 'get', path: '/tasks', feature: '任务列表' },
  { method: 'post', path: '/tasks', feature: '任务提交' },
  { method: 'get', path: '/tasks/{task_id}', feature: '任务详情' },
  { method: 'post', path: '/tasks/{task_id}/cancel', feature: '取消任务' },
  { method: 'get', path: '/tasks/{task_id}/events', feature: '状态时间线' },
  { method: 'get', path: '/tasks/{task_id}/logs', feature: '日志尾部' },
  { method: 'get', path: '/tasks/{task_id}/logs/download', feature: '日志下载' },
  { method: 'get', path: '/tasks/{task_id}/artifacts', feature: '产物清单' },
  { method: 'get', path: '/tasks/{task_id}/artifacts/sign', feature: '产物签名 URL' },
  { method: 'post', path: '/uploads', feature: '预签名上传' },
  { method: 'get', path: '/queue/position/{task_id}', feature: '队列位置' },
  // 模板 / 工作流
  { method: 'get', path: '/templates', feature: '模板列表' },
  { method: 'get', path: '/workflows', feature: '工作流目录' },
  { method: 'get', path: '/workflows/{workflow_id}', feature: '工作流详情' },
  // 审核工作台 / 反馈 / 度量
  { method: 'get', path: '/review/queue', feature: '待审队列' },
  { method: 'get', path: '/review/{task_id}', feature: '审核详情' },
  { method: 'post', path: '/review/{task_id}/adopt', feature: '采纳' },
  { method: 'post', path: '/review/{task_id}/reject', feature: '驳回' },
  { method: 'post', path: '/review/{task_id}/adopt-with-edits', feature: '修改后采纳' },
  { method: 'post', path: '/tasks/{task_id}/feedback', feature: '提交反馈' },
  { method: 'get', path: '/tasks/{task_id}/feedback', feature: '读取反馈' },
  { method: 'get', path: '/metrics/adoption', feature: '采纳率' },
  { method: 'get', path: '/metrics/value', feature: '节省人时' },
  { method: 'get', path: '/metrics/showback', feature: '价值看板' },
  // 审批门签署
  { method: 'get', path: '/tasks/{task_id}/approvals', feature: '审批门列表' },
  {
    method: 'post',
    path: '/tasks/{task_id}/approvals/{approval_id}/approve',
    feature: '审批签署',
  },
  {
    method: 'post',
    path: '/tasks/{task_id}/approvals/{approval_id}/reject',
    feature: '审批驳回',
  },
  // 周期订阅
  { method: 'get', path: '/subscriptions', feature: '订阅列表' },
  { method: 'post', path: '/subscriptions', feature: '创建订阅' },
  { method: 'get', path: '/subscriptions/presets', feature: '订阅预设' },
  { method: 'get', path: '/subscriptions/{subscription_id}', feature: '订阅详情' },
  { method: 'patch', path: '/subscriptions/{subscription_id}', feature: '更新订阅' },
  { method: 'delete', path: '/subscriptions/{subscription_id}', feature: '删除订阅' },
  { method: 'post', path: '/subscriptions/{subscription_id}/trigger', feature: '立即触发' },
  // 大盘 / 用量
  { method: 'get', path: '/tidal/status', feature: '潮汐状态' },
  { method: 'get', path: '/tidal/headroom', feature: 'headroom' },
  { method: 'get', path: '/tidal/metrics', feature: '吞吐历史' },
  { method: 'get', path: '/usage/top', feature: '租户用量 Top' },
  { method: 'get', path: '/usage/daily', feature: '每日用量' },
  // 租户 / 审计
  { method: 'get', path: '/tenants', feature: '租户列表' },
  { method: 'patch', path: '/tenants/{tenant_id}/quota', feature: '配额编辑' },
  { method: 'get', path: '/audit', feature: '审计日志' },
  // 结算
  { method: 'get', path: '/settlements', feature: '结算列表' },
  { method: 'post', path: '/settlements/generate', feature: '生成结算' },
  { method: 'post', path: '/settlements/chargeback', feature: '成本分摊' },
  { method: 'get', path: '/settlements/{settlement_id}/events', feature: '结算事件' },
  { method: 'post', path: '/settlements/{settlement_id}/{action}', feature: '结算流转' },
  // 凭据 / 分发 / 通知
  { method: 'get', path: '/credentials', feature: '凭据列表' },
  { method: 'post', path: '/credentials', feature: '注册凭据' },
  { method: 'delete', path: '/credentials/{credential_id}', feature: '吊销凭据' },
  { method: 'get', path: '/tasks/{task_id}/distributions', feature: '分发记录' },
  { method: 'post', path: '/distributions/{record_id}/retry', feature: '分发重试' },
  { method: 'get', path: '/distributions/isolation-audit', feature: '隔离审计' },
  { method: 'get', path: '/notifications/preferences', feature: '通知偏好' },
  { method: 'put', path: '/notifications/preferences', feature: '保存通知偏好' },
  // MCP 自助 / 调度
  { method: 'get', path: '/mcp/catalog', feature: 'MCP 目录' },
  { method: 'get', path: '/mcp/my-connectors', feature: '我的连接器' },
  { method: 'post', path: '/mcp/my-connectors', feature: '启用连接器' },
  { method: 'put', path: '/mcp/my-connectors/{config_id}', feature: '更新连接器' },
  { method: 'delete', path: '/mcp/my-connectors/{config_id}', feature: '删除连接器' },
  { method: 'get', path: '/mcp/my-connectors/{config_id}/tools', feature: '工具发现' },
  { method: 'get', path: '/admin/scheduling-policy', feature: '调度策略' },
  { method: 'put', path: '/admin/scheduling-policy', feature: '保存调度策略' },
  { method: 'get', path: '/scheduling/live', feature: '实时容量' },
  { method: 'post', path: '/admin/scheduling/pause', feature: '暂停调度' },
  { method: 'post', path: '/admin/scheduling/resume', feature: '恢复调度' },
];

type OpenApiPaths = Record<string, Record<string, unknown>>;

function templateKey(path: string): string {
  return path.replace(/\{[^}]+\}/g, '{}');
}

const openapiPaths = (openapi as { paths: OpenApiPaths }).paths;
const backendIndex = new Map<string, Set<string>>();
for (const [path, operations] of Object.entries(openapiPaths)) {
  backendIndex.set(
    templateKey(path.replace(/^\/api\/v1/, '')),
    new Set(
      Object.keys(operations)
        .map((method) => method.toLowerCase())
        .filter((method) => ['get', 'post', 'put', 'patch', 'delete'].includes(method)),
    ),
  );
}

describe('Console ↔ 后端 OpenAPI 路径/方法对齐', () => {
  it.each(CONSOLE_ENDPOINTS)('$method $path（$feature）存在', ({ method, path }) => {
    const methods = backendIndex.get(templateKey(path));
    expect(methods, `后端缺失 ${method.toUpperCase()} ${path}`).toBeDefined();
    expect(
      methods?.has(method),
      `后端存在路径但缺少方法 ${method.toUpperCase()} ${path}`,
    ).toBe(true);
  });

  it('对齐清单无重复端点，覆盖全部业务域', () => {
    const keys = CONSOLE_ENDPOINTS.map((endpoint) => `${endpoint.method} ${endpoint.path}`);
    expect(new Set(keys).size).toBe(keys.length);
    expect(new Set(CONSOLE_ENDPOINTS.map((endpoint) => endpoint.feature)).size).toBeGreaterThan(40);
  });

  it('OpenAPI 快照包含工作流、订阅、审核详情与审批签署', () => {
    const paths = Object.keys(openapiPaths);
    for (const expected of [
      '/api/v1/workflows',
      '/api/v1/subscriptions',
      '/api/v1/review/{task_id}',
      '/api/v1/tasks/{task_id}/approvals',
    ]) {
      expect(paths).toContain(expected);
    }
  });
});