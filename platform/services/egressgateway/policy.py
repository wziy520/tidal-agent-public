"""Egress policy decision engine (L3 chokepoint, default deny)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from services.egressgateway.audit import AuditSink, EgressAuditEvent
from services.egressgateway.config import EgressGatewaySettings
from services.egressgateway.dlp import scan_bytes
from services.egressgateway.fqdn import (
    DestinationError,
    DnsResolver,
    ParsedDestination,
    SystemResolver,
    is_doh_dot,
    is_ip_literal,
    is_metadata_ip,
    is_private_or_link_local,
    normalize_host,
    parse_destination,
    pattern_matches,
    resolve_twice,
)
from services.egressgateway.metrics import EgressMetrics

__all__ = ["EgressDecision", "EgressPolicyEngine", "EgressRequest"]

POLICY_VERSION = "egress-v1"


class EgressRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    uid: str
    tenant_id: str
    task_id: str | None = None
    method: str
    url: str
    sni: str | None = None
    body: bytes | None = None
    data_level: str = "L2"


class EgressDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    allowed: bool
    reason: str
    layer: str = "L3"
    resolved_ips: tuple[str, ...] = ()
    dlp_findings: tuple[str, ...] = ()
    policy_version: str = POLICY_VERSION
    audit_written: bool = False


class EgressPolicyEngine:
    def __init__(
        self,
        settings: EgressGatewaySettings,
        *,
        resolver: DnsResolver | None = None,
        audit_sink: AuditSink | None = None,
        metrics: EgressMetrics | None = None,
    ) -> None:
        self.settings = settings
        self.profile = settings.armed_profile()
        self.resolver = resolver or SystemResolver()
        self.audit_sink = settings.require_audit_sink(audit_sink)
        self.metrics = metrics or EgressMetrics()

    @property
    def audit_ready(self) -> bool:
        return self.audit_sink is not None

    async def deny(
        self,
        *,
        uid: str,
        tenant_id: str,
        method: str,
        url: str,
        reason: str,
        task_id: str | None = None,
        sni: str | None = None,
        body: bytes | None = None,
        data_level: str = "L2",
        layer: str = "L3",
    ) -> EgressDecision:
        """Audit and deny a request that never reached the policy chain."""

        try:
            parsed = parse_destination(url)
        except DestinationError:
            parsed = None
        request = EgressRequest(
            uid=uid,
            tenant_id=tenant_id,
            task_id=task_id,
            method=method,
            url=url,
            sni=sni,
            body=body,
            data_level=data_level,
        )
        return await self._finalize(
            request, self._deny(reason, layer=layer), parsed, (), ()
        )

    async def decide(self, request: EgressRequest) -> EgressDecision:
        parsed: ParsedDestination | None = None
        try:
            parsed = parse_destination(request.url)
        except DestinationError as exc:
            reason = (
                "scheme_not_allowed"
                if "scheme" in str(exc)
                else "invalid_destination"
            )
            return await self._finalize(request, self._deny(reason), None, (), ())

        host, port, path = parsed.host, parsed.port, parsed.path

        if request.method.upper() not in self.settings.allowed_methods():
            return await self._finalize(
                request, self._deny("method_not_allowed"), parsed, (), ()
            )
        if port not in self.settings.allowed_ports():
            return await self._finalize(
                request, self._deny("port_not_allowed"), parsed, (), ()
            )
        if self.settings.egress_deny_direct_ip and is_ip_literal(host):
            return await self._finalize(
                request, self._deny("direct_ip_denied"), parsed, (), ()
            )
        if self.settings.egress_deny_doh_dot and is_doh_dot(host, port, path):
            return await self._finalize(
                request, self._deny("doh_dot_denied"), parsed, (), ()
            )

        internal = self._is_internal(host)
        if self.profile.mode == "airgap_a" and not internal:
            return await self._finalize(
                request, self._deny("airgap_violation"), parsed, (), ()
            )
        if not any(
            pattern_matches(host, pattern)
            for pattern in self.settings.fqdn_patterns()
        ):
            return await self._finalize(
                request, self._deny("fqdn_not_allowlisted"), parsed, (), ()
            )

        if request.sni is not None:
            try:
                sni = normalize_host(request.sni)
            except DestinationError:
                return await self._finalize(
                    request, self._deny("sni_mismatch"), parsed, (), ()
                )
            if sni != host:
                return await self._finalize(
                    request, self._deny("sni_mismatch"), parsed, (), ()
                )
            if not any(
                pattern_matches(sni, pattern)
                for pattern in self.settings.sni_patterns()
            ):
                return await self._finalize(
                    request, self._deny("sni_not_allowlisted"), parsed, (), ()
                )

        if not self._path_allowed(path):
            return await self._finalize(
                request, self._deny("path_not_allowed"), parsed, (), ()
            )

        resolved, resolution_error = await resolve_twice(
            self.resolver, host, attempts=self.settings.egress_resolve_attempts
        )
        if resolved and not internal:
            self.metrics.dns_external_resolution.inc()
        if resolution_error is not None:
            return await self._finalize(
                request, self._deny(resolution_error), parsed, resolved, ()
            )
        if any(is_metadata_ip(item) for item in resolved):
            return await self._finalize(
                request, self._deny("metadata_denied"), parsed, resolved, ()
            )
        if (
            self.settings.egress_deny_private_targets
            and not internal
            and any(is_private_or_link_local(item) for item in resolved)
        ):
            return await self._finalize(
                request, self._deny("private_target_denied"), parsed, resolved, ()
            )

        body = request.body or b""
        if len(body) > self.settings.egress_max_request_bytes:
            return await self._finalize(
                request, self._deny("request_too_large"), parsed, resolved, ()
            )
        findings = ()
        if self.settings.egress_dlp_enabled:
            # Query parameters are part of the outbound request too; scan
            # them so secrets cannot ride along outside the body.
            scan_target = body
            if parsed.query:
                scan_target = body + b"?" + parsed.query.encode("utf-8", "replace")
            findings = scan_bytes(scan_target)
            if findings:
                kinds = tuple(finding.kind for finding in findings)
                return await self._finalize(
                    request, self._deny("dlp_blocked", findings=kinds), parsed, resolved, kinds
                )

        decision = EgressDecision(
            allowed=True,
            reason="allowed",
            resolved_ips=resolved,
        )
        return await self._finalize(request, decision, parsed, resolved, findings)

    def _is_internal(self, host: str) -> bool:
        return any(
            pattern_matches(host, suffix)
            for suffix in self.profile.endpoint_suffixes
        )

    def _path_allowed(self, path: str) -> bool:
        for prefix in self.settings.allowed_path_prefixes():
            normalized = prefix.rstrip("/")
            if not normalized:  # "/" allows everything
                return True
            # Segment boundary: "/api" must not match "/apix/secret".
            if path == normalized or path.startswith(normalized + "/"):
                return True
        return False

    def _deny(
        self, reason: str, *, findings: tuple[str, ...] = (), layer: str = "L3"
    ) -> EgressDecision:
        return EgressDecision(
            allowed=False,
            reason=reason,
            layer=layer,
            dlp_findings=findings,
        )

    async def _finalize(
        self,
        request: EgressRequest,
        decision: EgressDecision,
        parsed: ParsedDestination | None,
        resolved: tuple[str, ...],
        findings: tuple[str, ...],
    ) -> EgressDecision:
        event = EgressAuditEvent(
            uid=request.uid,
            tenant_id=request.tenant_id,
            task_id=request.task_id,
            method=request.method.upper(),
            url=request.url,
            host=parsed.host if parsed else "",
            port=parsed.port if parsed else 0,
            sni=request.sni,
            resolved_ips=resolved,
            request_bytes=len(request.body or b""),
            decision="allow" if decision.allowed else "deny",
            reason=decision.reason,
            layer=decision.layer,
            dlp_findings=findings,
            policy_version=decision.policy_version,
        )
        try:
            await self.audit_sink.append(event)
        except Exception:  # noqa: BLE001 - audit outage turns allow into deny
            decision = decision.model_copy(
                update={
                    "allowed": False,
                    "reason": "audit_unavailable",
                    "audit_written": False,
                }
            )
        else:
            decision = decision.model_copy(update={"audit_written": True})
        self.metrics.record(decision)
        return decision