import type { TaskFiltersValue } from '../components/tasks/TaskFilters';
import type { ReviewListQuery, ReviewSort } from './reviewTypes';
import type { TaskType } from './types';

export type ThroughputWindow = '1h' | '6h' | '24h';

/** 所有 key 从叶子到根可被 invalidateQueries 前缀匹配（05-console §6.2）。 */
export const queryKeys = {
  me: ['me'] as const,
  tasks: {
    all: ['tasks'] as const,
    list: (filters: TaskFiltersValue & { page: number; pageSize: number }) =>
      ['tasks', 'list', filters] as const,
    detail: (id: string) => ['tasks', 'detail', id] as const,
    events: (id: string) => ['tasks', 'events', id] as const,
    logs: (id: string, tail: number) => ['tasks', 'logs', id, tail] as const,
    artifacts: (id: string) => ['tasks', 'artifacts', id] as const,
    position: (id: string) => ['tasks', 'position', id] as const,
  },
  templates: { list: (taskType?: TaskType) => ['templates', taskType ?? 'all'] as const },
  tidal: {
    status: ['tidal', 'status'] as const,
    metrics: (window: ThroughputWindow) => ['tidal', 'metrics', window] as const,
    usageTop: (metric: string) => ['tidal', 'usage-top', metric] as const,
  },
  usage: {
    all: ['usage'] as const,
    daily: (from: string, to: string, tenantId?: string) =>
      ['usage', 'daily', from, to, tenantId ?? 'self'] as const,
  },
  admin: {
    tenants: (page: number) => ['admin', 'tenants', page] as const,
    audit: (page: number) => ['admin', 'audit', page] as const,
  },
  scheduling: {
    all: ['scheduling'] as const,
    policy: ['scheduling', 'policy'] as const,
    live: ['scheduling', 'live'] as const,
  },
  credentials: {
    all: ['credentials'] as const,
    list: () => ['credentials', 'list'] as const,
  },
  distributions: {
    all: ['distributions'] as const,
    byTask: (taskId: string) => ['distributions', 'task', taskId] as const,
    isolationAudit: (filters: Record<string, unknown>) =>
      ['distributions', 'isolation-audit', filters] as const,
  },
  notifications: {
    preferences: ['notifications', 'preferences'] as const,
  },
  settlements: {
    all: ['settlements'] as const,
    list: (period: string | undefined) => ['settlements', 'list', period ?? 'all'] as const,
    events: (id: string) => ['settlements', 'events', id] as const,
  },
  mcp: {
    all: ['mcp'] as const,
    catalog: ['mcp', 'catalog'] as const,
    myConnectors: ['mcp', 'my-connectors'] as const,
    tools: (configId: string) => ['mcp', 'my-connectors', configId, 'tools'] as const,
  },
  pats: {
    all: ['pats'] as const,
    list: ['pats', 'list'] as const,
  },
  apiDocs: {
    spec: ['api-docs', 'spec'] as const,
  },
  review: {
    all: ['review'] as const,
    queue: (query: ReviewListQuery, sort: ReviewSort) =>
      ['review', 'queue', query, sort] as const,
    detail: (taskId: string) => ['review', 'detail', taskId] as const,
  },
  feedback: {
    all: ['feedback'] as const,
    byTask: (taskId: string) => ['feedback', 'task', taskId] as const,
  },
  metrics: {
    all: ['metrics'] as const,
    adoption: (period?: string) => ['metrics', 'adoption', period ?? 'current'] as const,
    value: (period?: string) => ['metrics', 'value', period ?? 'current'] as const,
    showback: (period?: string) => ['metrics', 'showback', period ?? 'current'] as const,
    summary: (period?: string) => ['metrics', 'summary', period ?? 'current'] as const,
  },
} as const;