"""Request-scoped accessors for injected settings, repos and services."""

from __future__ import annotations

from fastapi import Request

from services.apiserver.repository.protocols import RepoBundle
from services.apiserver.services.audit_service import AuditService
from services.apiserver.services.credential_service import CredentialService
from services.apiserver.services.distribution_service import DistributionService
from services.apiserver.services.feedback_service import FeedbackService
from services.apiserver.services.metrics_service import MetricsService
from services.apiserver.services.notification_service import NotificationService
from services.apiserver.services.quota_service import QuotaService
from services.apiserver.services.review_service import ReviewService
from services.apiserver.services.settlement_service import SettlementService
from services.apiserver.services.status_service import StatusService
from services.apiserver.services.task_service import TaskService
from services.apiserver.services.template_service import TemplateService
from services.apiserver.services.tenant_service import TenantService
from services.apiserver.services.usage_service import UsageService
from services.apiserver.settings import APISettings

__all__ = [
    "get_audit_service",
    "get_credential_service",
    "get_distribution_service",
    "get_feedback_service",
    "get_metrics_service",
    "get_notification_service",
    "get_quota_service",
    "get_repos",
    "get_review_service",
    "get_settings",
    "get_settlement_service",
    "get_status_service",
    "get_task_service",
    "get_template_service",
    "get_tenant_service",
    "get_usage_service",
]


def get_repos(request: Request) -> RepoBundle:
    return request.app.state.repos


def get_settings(request: Request) -> APISettings:
    return request.app.state.settings


def get_task_service(request: Request) -> TaskService:
    return request.app.state.task_service


def get_tenant_service(request: Request) -> TenantService:
    return request.app.state.tenant_service


def get_template_service(request: Request) -> TemplateService:
    return request.app.state.template_service


def get_audit_service(request: Request) -> AuditService:
    return request.app.state.audit_service


def get_usage_service(request: Request) -> UsageService:
    return request.app.state.usage_service


def get_status_service(request: Request) -> StatusService:
    return request.app.state.status_service


def get_quota_service(request: Request) -> QuotaService:
    return request.app.state.quota_service


def get_settlement_service(request: Request) -> SettlementService:
    return request.app.state.settlement_service


def get_credential_service(request: Request) -> CredentialService:
    return request.app.state.credential_service


def get_distribution_service(request: Request) -> DistributionService:
    return request.app.state.distribution_service


def get_notification_service(request: Request) -> NotificationService:
    return request.app.state.notification_service


def get_review_service(request: Request) -> ReviewService:
    return request.app.state.review_service


def get_feedback_service(request: Request) -> FeedbackService:
    return request.app.state.feedback_service


def get_metrics_service(request: Request) -> MetricsService:
    return request.app.state.metrics_service