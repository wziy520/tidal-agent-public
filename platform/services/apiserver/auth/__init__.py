"""Authentication primitives (HMAC dev tokens and OIDC)."""

from services.apiserver.auth.deps import (
    get_current_user,
    get_mcp_user,
    require_roles,
    require_tenant_scope,
    resolve_read_tenant,
)
from services.apiserver.auth.jwt import Principal, decode_token, issue_token

__all__ = [
    "Principal",
    "decode_token",
    "get_current_user",
    "get_mcp_user",
    "issue_token",
    "require_roles",
    "require_tenant_scope",
    "resolve_read_tenant",
]