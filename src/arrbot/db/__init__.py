"""Async SQLite persistence for media requests, approvals, reports, and user quotas."""

from __future__ import annotations

from arrbot.db.approvals import ApprovalsMixin
from arrbot.db.models import (
    ACTIVE_REQUEST_STATUSES,
    DELETABLE_REQUEST_STATUSES,
    NON_QUOTA_STATUSES,
    VALID_MEDIA_TYPES,
    ApprovalActionType,
    ApprovalStatus,
    DatabaseError,
    MediaReport,
    MediaRequest,
    PendingApproval,
    ReportStatus,
    RequestStatus,
    UserQuotaUsage,
)
from arrbot.db.quotas import QuotaQueriesMixin
from arrbot.db.reports import ReportsMixin
from arrbot.db.requests import RequestsMixin


class Database(
    RequestsMixin,
    ApprovalsMixin,
    ReportsMixin,
    QuotaQueriesMixin,
):
    """Async SQLite repository managing requests, approvals, reports, and user quotas."""


__all__ = [
    "ACTIVE_REQUEST_STATUSES",
    "DELETABLE_REQUEST_STATUSES",
    "NON_QUOTA_STATUSES",
    "VALID_MEDIA_TYPES",
    "ApprovalActionType",
    "ApprovalStatus",
    "Database",
    "DatabaseError",
    "MediaReport",
    "MediaRequest",
    "PendingApproval",
    "ReportStatus",
    "RequestStatus",
    "UserQuotaUsage",
]
