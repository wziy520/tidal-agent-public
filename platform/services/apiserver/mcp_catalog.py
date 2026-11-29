"""Static MCP connector catalog (Spec 08, 41 connectors).

The catalog is the discovery contract users browse before configuring a
private connection.  Runtime trust still comes only from the mcp-gateway
registry plus ``tool_uid`` pinning; this module publishes the metadata that
lets a user pick a connector, see its auth model and allowed tools.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

# Console category vocabulary (enum) mapped from the Spec 08 Chinese labels.
CATEGORY_KEYS: dict[str, str] = {
    "代码": "code",
    "CI": "code",
    "制品": "code",
    "安全": "code",
    "质量": "code",
    "设计": "code",
    "内容": "code",
    "知识": "collaboration",
    "工单": "collaboration",
    "办公": "collaboration",
    "IM": "collaboration",
    "通信": "collaboration",
    "身份": "collaboration",
    "基础": "infrastructure",
    "数据": "data",
    "观测": "data",
    "治理": "data",
    "业务": "business",
}
CATEGORY_LABELS: dict[str, str] = {
    "code": "代码与交付",
    "collaboration": "协同与知识",
    "data": "数据与观测",
    "business": "业务系统",
    "infrastructure": "平台基础",
}
CONFIDENTIAL_IDS = frozenset(
    {
        "A08",
        "A11",
        "A12",
        "B05",
        "B09",
        "C01",
        "C07",
        "D01",
        "D02",
        "D03",
        "D04",
        "D05",
        "D07",
    }
)
_TOOL_LEVEL_BY_VERB: dict[str, str] = {
    "list": "L1",
    "get": "L1",
    "search": "L1",
    "read": "L1",
    "query": "L1",
    "download": "L1",
    "export": "L1",
    "ocr": "L1",
    "draft": "L1",
    "create": "L2",
    "update": "L2",
    "send": "L2",
    "upload": "L2",
    "put": "L2",
    "add": "L2",
    "transition": "L2",
    "rerun": "L2",
    "convert": "L2",
    "trigger": "L3",
    "delete": "L3",
}


def tool_level(tool: str) -> str:
    verb = tool.split("_")[0]
    return _TOOL_LEVEL_BY_VERB.get(verb, "L1")


def _tool_uid(server_name: str, tool: str) -> str:
    material = f"{server_name}\x00{tool}\x00catalog-v1".encode()
    return hashlib.sha256(material).hexdigest()


def _tool_view(connector: CatalogConnector, tool: str) -> dict[str, object]:
    level = tool_level(tool)
    return {
        "name": tool,
        "description": f"{tool}（{level}，结果经网关裁剪消毒，调用全量审计）",
        "level": level,
        "tool_uid": _tool_uid(connector.server_name, tool),
        "pinned_status": "ACTIVE",
    }


@dataclass(frozen=True)
class CatalogConnector:
    id: str
    name: str
    category: str
    priority: str
    auth_model: str
    identity_mode: str
    data_level: str
    roles: tuple[str, ...]
    tools: tuple[str, ...]
    server_name: str
    protocol: str = "mcp.streamable_http"

    @property
    def category_key(self) -> str:
        return CATEGORY_KEYS.get(self.category, "business")

    @property
    def sensitivity(self) -> str:
        return "confidential" if self.id in CONFIDENTIAL_IDS else "internal"

    @property
    def primary_auth_model(self) -> str:
        return self.auth_model.split("+", 1)[0]

    def view(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "category": self.category_key,
            "category_label": self.category,
            "category_group_label": CATEGORY_LABELS[self.category_key],
            "priority": self.priority,
            "protocol": self.protocol,
            "auth_model": self.primary_auth_model,
            "auth_models": self.auth_model.split("+"),
            "identity_mode": self.identity_mode,
            "data_level": self.data_level,
            "roles": list(self.roles),
            "mapped_roles": list(self.roles),
            "sensitivity": self.sensitivity,
            "description": (
                f"{self.name}（{CATEGORY_LABELS[self.category_key]}）连接器："
                "读写分离、凭据服务端注入、审计 fail-closed。"
            ),
            "tools": [_tool_view(self, tool) for tool in self.tools],
            "tool_names": list(self.tools),
            "server_name": self.server_name,
        }


CATALOG_CONNECTORS: tuple[CatalogConnector, ...] = (
    CatalogConnector(
        "A01", "统一 GitLab", "代码", "P0", "U1", "user", "L3",
        ("BE", "FE", "ML", "QA", "SEC", "ARCH", "MOB", "TL", "DE"),
        ("list_repos", "get_file", "search_code", "get_pipeline"), "gitlab",
    ),
    CatalogConnector(
        "A02", "部门自建 Git", "代码", "P0", "U1", "user", "L3",
        ("BE", "FE", "MOB", "ARCH"),
        ("list_repos", "get_file", "search_code"), "dept-git",
    ),
    CatalogConnector(
        "A03", "代码搜索", "代码", "P1", "U2", "service", "L3",
        ("BE", "FE", "ARCH", "SEC", "MOB"),
        ("search_code", "get_index_status"), "code-search",
    ),
    CatalogConnector(
        "A04", "Jenkins", "CI", "P0", "U3", "service", "L2",
        ("BE", "FE", "QA", "TL", "SRE"),
        ("list_jobs", "get_build", "get_log_tail"), "jenkins",
    ),
    CatalogConnector(
        "A05", "GitLab CI / Argo Workflows", "CI", "P0", "U1+U2", "mixed", "L2",
        ("BE", "FE", "QA", "TL", "SRE", "QAL"),
        ("list_pipelines", "get_pipeline", "get_job_log"), "argo",
    ),
    CatalogConnector(
        "A06", "Harbor 镜像仓库", "制品", "P1", "U3", "service", "L2",
        ("BE", "ML", "SEC", "MOB", "SRE"),
        ("list_projects", "list_artifacts", "get_scan_report", "check_admission"), "harbor",
    ),
    CatalogConnector(
        "A07", "Nexus / Artifactory", "制品", "P1", "U3", "service", "L2",
        ("BE", "ML", "SEC"),
        ("list_artifacts", "resolve_version"), "nexus",
    ),
    CatalogConnector(
        "A08", "SAST / SCA / 密钥扫描", "安全", "P1", "U2", "service", "L3",
        ("SEC", "BE"),
        ("list_findings", "get_scan_report"), "sast",
    ),
    CatalogConnector(
        "A09", "测试平台", "质量", "P1", "U1+U3", "mixed", "L2",
        ("QA", "QAL"),
        ("list_cases", "get_run_result", "get_coverage"), "test-platform",
    ),
    CatalogConnector(
        "A10", "崩溃与 APM 平台", "质量", "P1", "U3", "service", "L2",
        ("MOB",),
        ("list_issues", "get_issue", "get_stacktrace"), "apm",
    ),
    CatalogConnector(
        "A11", "Figma", "设计", "P2", "U1", "user", "L2",
        ("FE", "UIUX"),
        ("get_file", "export_image"), "figma",
    ),
    CatalogConnector(
        "A12", "MasterGo", "设计", "P2", "U3", "service", "L2",
        ("UIUX", "FE"),
        ("get_file", "export_image"), "mastergo",
    ),
    CatalogConnector(
        "A13", "翻译平台 / TMS", "内容", "P1", "U3", "service", "L2",
        ("FE", "DOC", "MKT"),
        ("list_terms", "get_translation"), "tms",
    ),
    CatalogConnector(
        "B01", "Confluence", "知识", "P1", "U1", "user", "L2",
        ("PM", "DOC", "ARCH", "HR", "SRE", "DE"),
        ("search_pages", "get_page"), "confluence",
    ),
    CatalogConnector(
        "B02", "自建 Wiki / 帮助中心", "知识", "P0", "U1+U2", "mixed", "L2",
        ("全员",),
        ("search_pages", "get_page"), "wiki",
    ),
    CatalogConnector(
        "B03", "Jira", "工单", "P1", "U1", "user", "L2",
        ("QA", "SRE", "TL", "QAL", "PM", "PMO"),
        ("search_issues", "get_issue"), "jira",
    ),
    CatalogConnector(
        "B04", "自建 ITSM / 工单", "工单", "P1", "U1", "user", "L2",
        ("QA", "SRE", "TL", "QAL", "PMO", "内审"),
        ("search_tickets", "get_ticket"), "itsm",
    ),
    CatalogConnector(
        "B05", "OA 审批与流程", "办公", "P2", "U1+U4", "mixed", "L3",
        ("财务", "HR", "法务", "行政", "PMO", "内审"),
        ("get_approval_log",), "oa",
    ),
    CatalogConnector(
        "B06", "企业微信", "IM", "P0", "U3", "service", "L2",
        ("全员",),
        ("send_message", "get_contact"), "wecom",
    ),
    CatalogConnector(
        "B07", "飞书", "IM", "P0", "U3+U1", "mixed", "L2",
        ("全员",),
        ("send_message", "search_docs"), "feishu",
    ),
    CatalogConnector(
        "B08", "钉钉", "IM", "P1", "U3", "service", "L2",
        ("全员",),
        ("send_message", "get_contact"), "dingtalk",
    ),
    CatalogConnector(
        "B09", "企业邮件", "通信", "P1", "U1+U3", "mixed", "L3",
        ("全员",),
        ("list_messages", "get_message"), "email",
    ),
    CatalogConnector(
        "B10", "日历", "通信", "P2", "U1", "user", "L2",
        ("PMO", "HR", "高管", "TL"),
        ("get_freebusy", "list_events"), "calendar",
    ),
    CatalogConnector(
        "B11", "通讯录 / 组织架构", "身份", "P1", "U2", "service", "L2",
        ("HR", "PMO", "高管", "行政", "全员"),
        ("search_contacts", "get_org"), "directory",
    ),
    CatalogConnector(
        "B12", "文档转换", "基础", "P1", "U4", "service", "L2",
        ("全员",),
        ("convert_document", "ocr_document"), "doc-convert",
    ),
    CatalogConnector(
        "B13", "租户级对象存储", "基础", "P0", "U4", "service", "L2",
        ("全员",),
        ("list_objects", "get_object", "put_object"), "object-store",
    ),
    CatalogConnector(
        "B14", "租户级文件空间", "基础", "P0", "U4+U1", "mixed", "L2",
        ("全员",),
        ("list_files", "get_file", "put_file"), "file-space",
    ),
    CatalogConnector(
        "C01", "数据平台 SQL 网关", "数据", "P1", "U1+U4", "mixed", "L3",
        ("DE", "DBA", "数据分析"),
        ("query_readonly", "list_tables"), "sqlgw",
    ),
    CatalogConnector(
        "C02", "数据目录 / 元数据", "数据", "P1", "U2", "service", "L2",
        ("DE", "DBA", "ARCH", "数据分析"),
        ("search_datasets", "get_lineage"), "datahub",
    ),
    CatalogConnector(
        "C03", "BI / 指标平台", "数据", "P2", "U1", "user", "L3",
        ("数据分析", "高管", "销售", "市场", "客服"),
        ("get_metric", "list_dashboards"), "bi",
    ),
    CatalogConnector(
        "C04", "Prometheus / Alertmanager", "观测", "P1", "U2", "service", "L2",
        ("SRE", "BE", "DBA"),
        ("query_range", "list_alerts"), "prometheus",
    ),
    CatalogConnector(
        "C05", "Grafana / Loki / Tempo", "观测", "P1", "U2", "service", "L2",
        ("SRE", "BE"),
        ("query_logs", "list_dashboards"), "grafana",
    ),
    CatalogConnector(
        "C06", "CMDB / 服务注册", "观测", "P1", "U2", "service", "L2",
        ("SRE", "ARCH"),
        ("get_service", "get_topology"), "cmdb",
    ),
    CatalogConnector(
        "C07", "IAM / 审计日志", "治理", "P2", "U2+U4", "service", "L3",
        ("SEC", "内审"),
        ("list_policies", "search_audit"), "iam-audit",
    ),
    CatalogConnector(
        "D01", "HR 系统", "业务", "P2", "U1+U4", "user", "L4",
        ("HR", "高管", "内审"),
        ("get_employee_masked", "list_positions"), "hr",
    ),
    CatalogConnector(
        "D02", "财务 ERP", "业务", "P2", "U2+U4", "service", "L4",
        ("财务", "内审", "高管", "行政"),
        ("get_report", "list_periods"), "erp",
    ),
    CatalogConnector(
        "D03", "CRM", "业务", "P1", "U1", "user", "L3",
        ("销售", "市场", "高管", "客服"),
        ("search_accounts", "get_opportunity"), "crm",
    ),
    CatalogConnector(
        "D04", "客服工单", "业务", "P1", "U1+U3", "mixed", "L3",
        ("客服",),
        ("search_tickets", "get_ticket"), "zendesk",
    ),
    CatalogConnector(
        "D05", "采购 / 资产系统", "业务", "P2", "U1", "user", "L3",
        ("行政", "财务", "内审"),
        ("list_suppliers", "get_quote"), "procurement",
    ),
    CatalogConnector(
        "D06", "项目管理 / 里程碑", "业务", "P1", "U1", "user", "L2",
        ("PMO", "TL", "高管"),
        ("list_milestones", "get_risk"), "pmo",
    ),
    CatalogConnector(
        "D07", "法务合同系统", "业务", "P2", "U1+U4", "user", "L4",
        ("法务", "财务", "销售"),
        ("get_contract_fields", "list_templates"), "clm",
    ),
)

CATALOG_BY_ID: dict[str, CatalogConnector] = {
    connector.id: connector for connector in CATALOG_CONNECTORS
}


def get_connector(connector_id: str) -> CatalogConnector | None:
    return CATALOG_BY_ID.get(connector_id)


def catalog_view(
    *,
    category: str | None = None,
    priority: str | None = None,
    registered: set[str] | None = None,
) -> list[dict[str, object]]:
    registered = registered or set()
    rows: list[dict[str, object]] = []
    for connector in CATALOG_CONNECTORS:
        if category is not None and category not in {
            connector.category,
            connector.category_key,
        }:
            continue
        if priority is not None and connector.priority != priority:
            continue
        row = connector.view()
        row["registered"] = connector.server_name in registered
        rows.append(row)
    return rows


__all__ = [
    "CATALOG_BY_ID",
    "CATALOG_CONNECTORS",
    "CATEGORY_KEYS",
    "CATEGORY_LABELS",
    "CatalogConnector",
    "catalog_view",
    "get_connector",
    "tool_level",
]