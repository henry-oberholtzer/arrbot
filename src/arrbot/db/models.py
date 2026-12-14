"""Data models, status enums, and domain constants for SQLite persistence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

VALID_MEDIA_TYPES = frozenset({"movie", "tv"})
_UTC_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


class RequestStatus(StrEnum):
    """Lifecycle states for a tracked media request."""

    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    PENDING = "pending"
    DOWNLOADING = "downloading"
    COMPLETED = "completed"
    PENDING_DELETION = "pending_deletion"
    RETAINED = "retained"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    DELETED = "deleted"
    FAILED = "failed"


class ApprovalActionType(StrEnum):
    """Actions that can require admin approval."""

    REQUEST = "request"
    DELETE = "delete"


class ApprovalStatus(StrEnum):
    """Resolution states for a pending admin approval."""

    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    CANCELLED = "cancelled"


class ReportStatus(StrEnum):
    """Lifecycle states for a user-submitted media issue report."""

    OPEN = "open"
    RESOLVED = "resolved"


NON_QUOTA_STATUSES = (
    RequestStatus.REJECTED,
    RequestStatus.CANCELLED,
    RequestStatus.FAILED,
    RequestStatus.DELETED,
    RequestStatus.PENDING_DELETION,
    RequestStatus.RETAINED,
    RequestStatus.APPROVED,
    RequestStatus.PENDING_APPROVAL,
    RequestStatus.PENDING,
)
ACTIVE_REQUEST_STATUSES = (
    RequestStatus.PENDING_APPROVAL,
    RequestStatus.APPROVED,
    RequestStatus.PENDING,
    RequestStatus.DOWNLOADING,
    RequestStatus.COMPLETED,
)
DELETABLE_REQUEST_STATUSES = (
    RequestStatus.APPROVED,
    RequestStatus.PENDING,
    RequestStatus.DOWNLOADING,
    RequestStatus.COMPLETED,
    RequestStatus.PENDING_DELETION,
)


class DatabaseError(Exception):
    """Raised on invalid database state or operations."""


@dataclass(frozen=True, slots=True)
class MediaRequest:
    """Persisted user media request record."""

    id: int
    user_id: int
    username: str
    media_type: str
    title: str
    external_id: int
    arr_id: int | None
    size_gb: float
    status: RequestStatus
    created_at: datetime
    updated_at: datetime
    poster_url: str | None = None
    season_number: int | None = None
    season_mode: str | None = None
    first_episode_notified: bool = False
    baseline_season_number: int | None = None
    tracked_season_number: int | None = None
    deleted_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class PendingApproval:
    """Persisted admin approval prompt record."""

    id: int
    action_type: ApprovalActionType
    status: ApprovalStatus
    requester_id: int
    requester_name: str
    media_type: str
    title: str
    external_id: int
    arr_id: int | None
    size_gb: float
    request_id: int | None
    message_id: int | None
    channel_id: int | None
    decided_by: int | None
    decided_at: datetime | None
    created_at: datetime
    season_number: int | None = None
    season_mode: str | None = None


@dataclass(frozen=True, slots=True)
class UserQuotaUsage:
    """Aggregated request count and GB total for a user."""

    user_id: int
    request_count: int
    total_gb: float
    window_days: int | None


@dataclass(frozen=True, slots=True)
class MediaReport:
    """Persistent record of a user-submitted issue report for library media."""

    id: int
    reporter_id: int
    reporter_name: str
    media_type: str
    title: str
    external_id: int
    arr_id: int | None
    issue: str
    status: ReportStatus
    message_id: int | None
    channel_id: int | None
    resolved_by: int | None
    resolution_note: str | None
    resolved_at: datetime | None
    created_at: datetime
    season_number: int | None = None
    season_mode: str | None = None
