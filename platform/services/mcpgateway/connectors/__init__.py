"""Built-in MCP connector adapters (JSON-RPC over streamable HTTP)."""

from services.mcpgateway.connectors.base import (
    AuditSink,
    Connector,
    ConnectorContext,
    ConnectorError,
    CredentialProvider,
    NullAuditSink,
    RecordingAuditSink,
    StaticCredentialProvider,
    ToolSpec,
    create_connector_app,
)
from services.mcpgateway.connectors.catalog import (
    MANUFACTURING_SERVER_NAMES,
    P0_SERVER_NAMES,
    ConnectorConfig,
    build_connectors,
)
from services.mcpgateway.connectors.mes import build_mes_connector
from services.mcpgateway.connectors.plm import build_plm_connector
from services.mcpgateway.connectors.qms import build_qms_connector

__all__ = [
    "AuditSink",
    "Connector",
    "ConnectorConfig",
    "ConnectorContext",
    "ConnectorError",
    "CredentialProvider",
    "MANUFACTURING_SERVER_NAMES",
    "NullAuditSink",
    "P0_SERVER_NAMES",
    "RecordingAuditSink",
    "StaticCredentialProvider",
    "ToolSpec",
    "build_connectors",
    "build_mes_connector",
    "build_plm_connector",
    "build_qms_connector",
    "create_connector_app",
]