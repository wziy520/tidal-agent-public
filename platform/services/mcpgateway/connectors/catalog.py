"""Build the built-in connector adapters from deployment configuration.

Five P0 categories (Spec 08 Wave 0), the P2 Harbor scanner, and the P1
manufacturing systems (大型科技制造企业 chain: PLM, MES, QMS):

* Git   — ``gitlab`` (A01) and ``dept-git`` (A02)
* CI    — ``jenkins`` (A04) and ``argo`` (A05, GitLab CI compatible)
* Wiki  — ``wiki`` (B02)
* Store — ``object-store`` (B13) and ``file-space`` (B14)
* IM    — ``wecom`` (B06) and ``feishu`` (B07)
* Scan  — ``harbor`` (A06, P2)
* Mfg   — ``plm``, ``mes`` and ``qms`` (P1, read-only domain adapters)

Each connector is one stateless MCP endpoint; credentials are resolved by the
shared :class:`~services.mcpgateway.connectors.base.CredentialProvider` at call
time, never stored in the connector configuration.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from services.mcpgateway.connectors.base import (
    AuditSink,
    Connector,
    CredentialProvider,
)
from services.mcpgateway.connectors.ci import (
    build_gitlab_ci_connector,
    build_jenkins_connector,
)
from services.mcpgateway.connectors.git import build_git_connector
from services.mcpgateway.connectors.harbor import build_harbor_connector
from services.mcpgateway.connectors.im import build_im_connector
from services.mcpgateway.connectors.knowledge import build_knowledge_connector
from services.mcpgateway.connectors.mes import build_mes_connector
from services.mcpgateway.connectors.plm import build_plm_connector
from services.mcpgateway.connectors.qms import build_qms_connector
from services.mcpgateway.connectors.storage import build_storage_connector

MANUFACTURING_SERVER_NAMES = ("plm", "mes", "qms")

P0_SERVER_NAMES = (
    "gitlab",
    "dept-git",
    "jenkins",
    "argo",
    "wiki",
    "object-store",
    "file-space",
    "wecom",
    "feishu",
)


@dataclass(frozen=True)
class ConnectorConfig:
    server_name: str
    base_url: str
    kind: str
    options: Mapping[str, Any] = field(default_factory=dict)


def build_connectors(
    configs: Mapping[str, ConnectorConfig],
    *,
    credentials: CredentialProvider,
    audit: AuditSink | None = None,
    gateway_token: str = "",
    transport: Any | None = None,
    pinned_uids: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[str, Connector]:
    """Build every configured connector, keyed by server name."""

    built: dict[str, Connector] = {}
    for name, config in configs.items():
        if name != config.server_name:
            raise ValueError(f"connector key {name!r} does not match server_name")
        options = dict(config.options)
        pins = dict((pinned_uids or {}).get(name, {})) or None
        common = {
            "server_name": name,
            "base_url": config.base_url,
            "credentials": credentials,
            "transport": transport,
            "audit": audit,
            "gateway_token": gateway_token,
            "pinned_uids": pins,
        }
        if config.kind == "git":
            connector = build_git_connector(**common, **options)
        elif config.kind == "jenkins":
            connector = build_jenkins_connector(**common, **options)
        elif config.kind == "gitlab-ci":
            connector = build_gitlab_ci_connector(**common, **options)
        elif config.kind == "wiki":
            connector = build_knowledge_connector(**common, **options)
        elif config.kind == "storage":
            connector = build_storage_connector(**common, **options)
        elif config.kind == "wecom":
            connector = build_im_connector(provider="wecom", **common, **options)
        elif config.kind == "feishu":
            connector = build_im_connector(provider="feishu", **common, **options)
        elif config.kind == "harbor":
            connector = build_harbor_connector(**common, **options)
        elif config.kind == "plm":
            connector = build_plm_connector(**common, **options)
        elif config.kind == "mes":
            connector = build_mes_connector(**common, **options)
        elif config.kind == "qms":
            connector = build_qms_connector(**common, **options)
        else:
            raise ValueError(f"unknown connector kind {config.kind!r}")
        built[name] = connector
    return built


__all__ = [
    "ConnectorConfig",
    "MANUFACTURING_SERVER_NAMES",
    "P0_SERVER_NAMES",
    "build_connectors",
]