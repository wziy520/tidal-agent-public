import type {
  CatalogConnector,
  McpAuthModel,
  McpCategory,
  McpPriority,
  McpSensitivity,
  McpToolInfo,
  McpToolLevel,
  ToolPinnedStatus,
  UserConnectorConfig,
} from '../api/types';

/**
 * 企业 MCP 连接器目录（08-mcp-connector-catalog 的 41 个连接器）。
 * 字段为目录快照；tool_uid 在真实环境中由 (server, tool, schema_hash) SHA-256 钉住，
 * mock 使用确定性伪哈希，保证同一工具每次发现一致。
 */

interface CatalogSeed {
  id: string;
  name: string;
  category: McpCategory;
  auth: McpAuthModel;
  priority: McpPriority;
  sensitivity: McpSensitivity;
  roles: string[];
  tools: string[];
  protocol?: string;
}

const SEEDS: CatalogSeed[] = [
  { id: 'A01', name: '统一 GitLab（代码托管/MR/Pipeline）', category: 'code', auth: 'U1', priority: 'P0', sensitivity: 'internal', roles: ['BE', 'FE', 'ML', 'QA', 'SEC', 'ARCH', 'MOB', 'TL', 'DE'], tools: ['git.list_repos', 'git.get_file', 'git.search_code', 'git.create_mr'] },
  { id: 'A02', name: '部门自建 Git（Gitea/GitLab/裸 Git）', category: 'code', auth: 'U1', priority: 'P0', sensitivity: 'internal', roles: ['BE', 'FE', 'MOB', 'ARCH'], tools: ['git.list_repos', 'git.get_file', 'git.create_mr'] },
  { id: 'A03', name: '代码搜索（Sourcegraph/Zoekt）', category: 'code', auth: 'U2', priority: 'P1', sensitivity: 'internal', roles: ['BE', 'FE', 'ARCH', 'SEC', 'MOB'], tools: ['search.query_code', 'search.get_symbol'] },
  { id: 'A04', name: 'Jenkins', category: 'code', auth: 'U3', priority: 'P0', sensitivity: 'internal', roles: ['BE', 'FE', 'QA', 'TL', 'SRE'], tools: ['ci.list_jobs', 'ci.get_log_tail', 'ci.trigger_build'] },
  { id: 'A05', name: 'GitLab CI / Argo Workflows', category: 'code', auth: 'U1', priority: 'P0', sensitivity: 'internal', roles: ['BE', 'FE', 'QA', 'TL', 'SRE', 'QAL'], tools: ['pipeline.list', 'pipeline.get_job', 'pipeline.rerun'] },
  { id: 'A06', name: 'Harbor 镜像仓库', category: 'code', auth: 'U3', priority: 'P1', sensitivity: 'internal', roles: ['BE', 'ML', 'SEC', 'MOB', 'SRE'], tools: ['harbor.list_repositories', 'harbor.get_scan_report'] },
  { id: 'A07', name: 'Nexus / Artifactory 依赖库', category: 'code', auth: 'U3', priority: 'P1', sensitivity: 'internal', roles: ['BE', 'ML', 'SEC'], tools: ['artifact.list_dependencies', 'artifact.get_versions'] },
  { id: 'A08', name: 'SAST/SCA/密钥扫描平台', category: 'code', auth: 'U2', priority: 'P1', sensitivity: 'confidential', roles: ['SEC', 'BE'], tools: ['security.list_findings', 'security.get_finding'] },
  { id: 'A09', name: '测试平台（用例/执行/覆盖率）', category: 'code', auth: 'U1', priority: 'P1', sensitivity: 'internal', roles: ['QA', 'QAL'], tools: ['test.list_cases', 'test.get_report', 'test.create_case'] },
  { id: 'A10', name: '崩溃与 APM 平台（Sentry/Bugly）', category: 'code', auth: 'U3', priority: 'P1', sensitivity: 'internal', roles: ['MOB'], tools: ['apm.list_issues', 'apm.get_stacktrace'] },
  { id: 'A11', name: 'Figma', category: 'code', auth: 'U1', priority: 'P2', sensitivity: 'confidential', roles: ['FE', 'UIUX'], tools: ['figma.get_file', 'figma.export_assets'], protocol: 'streamable_http' },
  { id: 'A12', name: 'MasterGo', category: 'code', auth: 'U3', priority: 'P2', sensitivity: 'confidential', roles: ['UIUX', 'FE'], tools: ['design.get_file', 'design.export_assets'] },
  { id: 'A13', name: '翻译平台 / TMS', category: 'code', auth: 'U3', priority: 'P1', sensitivity: 'internal', roles: ['FE', 'DOC', 'MKT'], tools: ['tms.list_terms', 'tms.get_glossary', 'tms.update_term'] },
  { id: 'B01', name: 'Confluence', category: 'collaboration', auth: 'U1', priority: 'P1', sensitivity: 'internal', roles: ['PM', 'DOC', 'ARCH', 'HR', 'SRE', 'DE'], tools: ['wiki.search_pages', 'wiki.get_page', 'wiki.update_page'] },
  { id: 'B02', name: '自建 Wiki / 帮助中心', category: 'collaboration', auth: 'U2', priority: 'P0', sensitivity: 'internal', roles: ['全员'], tools: ['wiki.search_pages', 'wiki.get_page'] },
  { id: 'B03', name: 'Jira', category: 'collaboration', auth: 'U1', priority: 'P1', sensitivity: 'internal', roles: ['QA', 'SRE', 'TL', 'QAL', 'PM', 'PMO'], tools: ['jira.search_issues', 'jira.get_issue', 'jira.transition_issue'] },
  { id: 'B04', name: '自建 ITSM / 工单', category: 'collaboration', auth: 'U1', priority: 'P1', sensitivity: 'internal', roles: ['QA', 'SRE', 'TL', 'QAL', 'PMO', '内审'], tools: ['itsm.list_tickets', 'itsm.get_ticket', 'itsm.add_comment'] },
  { id: 'B05', name: 'OA 审批与流程', category: 'collaboration', auth: 'U1', priority: 'P2', sensitivity: 'confidential', roles: ['财务', 'HR', '法务', '行政', 'PMO', '内审'], tools: ['oa.list_approvals', 'oa.get_approval'] },
  { id: 'B06', name: '企业微信', category: 'collaboration', auth: 'U3', priority: 'P0', sensitivity: 'internal', roles: ['全员'], tools: ['wecom.send_message', 'wecom.get_user'] },
  { id: 'B07', name: '飞书', category: 'collaboration', auth: 'U3', priority: 'P0', sensitivity: 'internal', roles: ['全员'], tools: ['lark.send_message', 'lark.read_doc', 'lark.get_doc'] },
  { id: 'B08', name: '钉钉', category: 'collaboration', auth: 'U3', priority: 'P1', sensitivity: 'internal', roles: ['全员'], tools: ['dingtalk.send_message', 'dingtalk.get_org_user'] },
  { id: 'B09', name: '企业邮件（SMTP/IMAP/Graph）', category: 'collaboration', auth: 'U1', priority: 'P1', sensitivity: 'confidential', roles: ['全员'], tools: ['mail.send_email', 'mail.list_inbox', 'mail.get_message'] },
  { id: 'B10', name: '日历（Exchange/CalDAV）', category: 'collaboration', auth: 'U1', priority: 'P2', sensitivity: 'internal', roles: ['PMO', 'HR', '高管', 'TL'], tools: ['cal.list_busy', 'cal.create_event'] },
  { id: 'B11', name: '通讯录 / 组织架构', category: 'collaboration', auth: 'U2', priority: 'P1', sensitivity: 'internal', roles: ['HR', 'PMO', '高管', '行政', '全员'], tools: ['org.search_people', 'org.get_department'] },
  { id: 'B12', name: '文档转换（Office/PDF/OCR）', category: 'infrastructure', auth: 'U4', priority: 'P1', sensitivity: 'internal', roles: ['全员'], tools: ['doc.convert', 'doc.ocr'], protocol: 'mtls_http' },
  { id: 'B13', name: '租户级对象存储（S3/MinIO）', category: 'infrastructure', auth: 'U4', priority: 'P0', sensitivity: 'internal', roles: ['全员'], tools: ['s3.list_objects', 's3.get_signed_url', 's3.put_object'], protocol: 'mtls_http' },
  { id: 'B14', name: '租户级文件空间 / 个人网盘', category: 'infrastructure', auth: 'U1', priority: 'P0', sensitivity: 'internal', roles: ['全员'], tools: ['file.list', 'file.download', 'file.upload'] },
  { id: 'C01', name: '数据平台 SQL 网关', category: 'data', auth: 'U1', priority: 'P1', sensitivity: 'confidential', roles: ['DE', 'DBA', '数据分析'], tools: ['sql.list_datasets', 'sql.query'], protocol: 'mtls_http' },
  { id: 'C02', name: '数据目录 / 元数据 / 血缘', category: 'data', auth: 'U2', priority: 'P1', sensitivity: 'internal', roles: ['DE', 'DBA', 'ARCH', '数据分析'], tools: ['catalog.search_assets', 'catalog.get_lineage'] },
  { id: 'C03', name: 'BI / 指标平台', category: 'data', auth: 'U1', priority: 'P2', sensitivity: 'internal', roles: ['数据分析', '高管', '销售', '市场', '客服'], tools: ['bi.list_metrics', 'bi.query_metric'] },
  { id: 'C04', name: 'Prometheus / Alertmanager', category: 'data', auth: 'U2', priority: 'P1', sensitivity: 'internal', roles: ['SRE', 'BE', 'DBA'], tools: ['prom.query', 'prom.get_alerts'] },
  { id: 'C05', name: 'Grafana / Loki / Tempo', category: 'data', auth: 'U2', priority: 'P1', sensitivity: 'internal', roles: ['SRE', 'BE'], tools: ['logs.query', 'grafana.get_dashboard'] },
  { id: 'C06', name: 'CMDB / 服务注册', category: 'data', auth: 'U2', priority: 'P1', sensitivity: 'internal', roles: ['SRE', 'ARCH'], tools: ['cmdb.get_service', 'cmdb.list_topology'] },
  { id: 'C07', name: 'IAM / 审计日志', category: 'data', auth: 'U2', priority: 'P2', sensitivity: 'confidential', roles: ['SEC', '内审'], tools: ['iam.list_policies', 'audit.query_events'] },
  { id: 'D01', name: 'HR 系统（招聘/薪酬/组织）', category: 'business', auth: 'U1', priority: 'P2', sensitivity: 'confidential', roles: ['HR', '高管', '内审'], tools: ['hr.get_employee', 'hr.list_org_units'] },
  { id: 'D02', name: '财务 ERP（SAP/用友/金蝶）', category: 'business', auth: 'U2', priority: 'P2', sensitivity: 'confidential', roles: ['财务', '内审', '高管', '行政'], tools: ['erp.get_report', 'erp.list_vouchers'] },
  { id: 'D03', name: 'CRM（Salesforce/销售易）', category: 'business', auth: 'U1', priority: 'P1', sensitivity: 'confidential', roles: ['销售', '市场', '高管', '客服'], tools: ['crm.get_account', 'crm.list_opportunities'] },
  { id: 'D04', name: '客服工单（Zendesk/自建）', category: 'business', auth: 'U1', priority: 'P1', sensitivity: 'confidential', roles: ['客服'], tools: ['ticket.get_ticket', 'ticket.draft_reply'] },
  { id: 'D05', name: '采购 / 资产系统', category: 'business', auth: 'U1', priority: 'P2', sensitivity: 'confidential', roles: ['行政', '财务', '内审'], tools: ['procurement.list_orders', 'procurement.get_quote'] },
  { id: 'D06', name: '项目管理 / 里程碑（PMO）', category: 'business', auth: 'U1', priority: 'P1', sensitivity: 'internal', roles: ['PMO', 'TL', '高管'], tools: ['pmo.list_milestones', 'pmo.get_risk'] },
  { id: 'D07', name: '法务合同系统（CLM）', category: 'business', auth: 'U1', priority: 'P2', sensitivity: 'confidential', roles: ['法务', '财务', '销售'], tools: ['clm.list_contracts', 'clm.get_contract_fields'] },
];

const VERB_META: Record<string, { label: string; level: McpToolLevel }> = {
  list: { label: '只读列表', level: 'L1' },
  get: { label: '只读获取', level: 'L1' },
  search: { label: '只读检索', level: 'L1' },
  read: { label: '只读读取', level: 'L1' },
  query: { label: '只读查询', level: 'L1' },
  download: { label: '下载', level: 'L1' },
  export: { label: '导出', level: 'L1' },
  ocr: { label: 'OCR 识别', level: 'L1' },
  draft: { label: '生成草稿（不自动发送）', level: 'L1' },
  create: { label: '创建（需二次确认）', level: 'L2' },
  update: { label: '更新（需二次确认）', level: 'L2' },
  send: { label: '发送（需二次确认）', level: 'L2' },
  upload: { label: '上传（需二次确认）', level: 'L2' },
  put: { label: '写入（需二次确认）', level: 'L2' },
  add: { label: '追加（需二次确认）', level: 'L2' },
  transition: { label: '状态流转（需二次确认）', level: 'L2' },
  rerun: { label: '重跑（需二次确认）', level: 'L2' },
  convert: { label: '格式转换', level: 'L2' },
  trigger: { label: '触发（特权）', level: 'L3' },
  delete: { label: '删除（默认禁用）', level: 'L3' },
};

const PINNED_OVERRIDES: Record<string, ToolPinnedStatus> = {
  'git.create_mr': 'CHANGED',
  'ci.trigger_build': 'PENDING',
  'wiki.update_page': 'PENDING',
  'jira.transition_issue': 'PENDING',
};

const CATEGORY_LABEL: Record<McpCategory, string> = {
  code: '代码与交付',
  collaboration: '协同与知识',
  data: '数据与观测',
  business: '业务系统',
  infrastructure: '平台基础',
};

function pseudoHash(seed: string): string {
  let h1 = 0x811c9dc5;
  let h2 = 0x01000193;
  for (let index = 0; index < seed.length; index += 1) {
    const code = seed.charCodeAt(index);
    h1 = Math.imul(h1 ^ code, 0x01000193);
    h2 = Math.imul(h2 ^ code, 0x85ebca6b);
  }
  const part = (value: number): string => (value >>> 0).toString(16).padStart(8, '0');
  return `${part(h1)}${part(h2)}`.repeat(4);
}

function verbOf(tool: string): string {
  const name = tool.includes('.') ? tool.slice(tool.indexOf('.') + 1) : tool;
  return name.split('_')[0] ?? name;
}

function buildTool(connectorId: string, tool: string): McpToolInfo {
  const meta = VERB_META[verbOf(tool)] ?? { label: '工具调用', level: 'L1' as McpToolLevel };
  return {
    name: tool,
    description: `${meta.label}：${tool}（结果经网关裁剪消毒，调用全量审计）`,
    level: meta.level,
    tool_uid: pseudoHash(`${connectorId}\u0000${tool}\u0000schema-v1`),
    pinned_status: PINNED_OVERRIDES[tool] ?? 'ACTIVE',
  };
}

const CATEGORY_RAW_LABEL: Record<McpCategory, string> = {
  code: '代码',
  collaboration: '知识',
  data: '数据',
  business: '业务',
  infrastructure: '基础',
};

export function createCatalog(): CatalogConnector[] {
  return SEEDS.map((seed) => ({
    id: seed.id,
    name: seed.name,
    category: seed.category,
    category_label: CATEGORY_RAW_LABEL[seed.category],
    protocol: seed.protocol ?? 'streamable_http',
    auth_model: seed.auth,
    auth_models: [seed.auth],
    mapped_roles: [...seed.roles],
    roles: [...seed.roles],
    sensitivity: seed.sensitivity,
    priority: seed.priority,
    identity_mode: seed.auth === 'U1' ? 'user' : 'service',
    data_level: seed.sensitivity === 'confidential' ? 'L3' : 'L2',
    server_name: seed.id.toLowerCase(),
    registered: false,
    description: `${seed.name}（${CATEGORY_LABEL[seed.category]}）连接器：读写分离、凭据服务端注入、审计 fail-closed。`,
    tools: seed.tools.map((tool) => buildTool(seed.id, tool)),
    tool_names: [...seed.tools],
  }));
}

const MINUTE = 60_000;

function minutesAgo(minutes: number): string {
  return new Date(Date.now() - minutes * MINUTE).toISOString();
}

export function createUserConnectorConfigs(): UserConnectorConfig[] {
  return [
    {
      id: 'ucfg-wiki',
      owner_uid: 'u-employee',
      connector_id: 'B02',
      credential_id: 'cred-mcp',
      allowed_tools: ['wiki.search_pages', 'wiki.get_page'],
      defaults: { space: 'team-wiki' },
      created_at: minutesAgo(60 * 24 * 3),
      updated_at: null,
    },
    {
      id: 'ucfg-jenkins',
      owner_uid: 'u-employee',
      connector_id: 'A04',
      credential_id: 'cred-mcp',
      allowed_tools: ['ci.list_jobs', 'ci.get_log_tail'],
      defaults: {},
      created_at: minutesAgo(60 * 24),
      updated_at: null,
    },
  ];
}